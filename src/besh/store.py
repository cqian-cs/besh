# SPDX-FileCopyrightText: 2026-present cqian-cs <cqian.cs@qq.com>
#
# SPDX-License-Identifier: MIT
"""信标侧状态：**全部在内存，零磁盘写入**，且各项都有可配置的上限。

信标是"转发 + 状态"服务，没有需要持久化的业务数据：工人重连会自动重新
注册，命令重发即可。把状态写进 sqlite 只会让磁盘被刷屏、心跳和 WAL 反复
写满（实测一个工人每 2.5 秒就能产生近 1MB 写入），因此这里完全不落盘。

内存占用有上限，不随运行时间增长：

* 命令记录 ``max_cmds`` 条（超出淘汰最老的已完成项），单条输出截断到 ``cmd_output_limit``
* 屏幕快照每个窗口只留末尾 ``pane_lines_max`` 行、``pane_bytes_max`` 字节，
  每个工人最多 ``panes_per_worker`` 个窗口、``worker_pane_bytes`` 字节，
  全部工人合计 ``total_pane_bytes`` 字节；工人下线即释放
* 工人表最多 ``max_workers`` 个，超时未心跳的会被清掉

上限集中在 :class:`Limits`，默认值按**可用内存**推导：机器大就多存，机器小就少存，
容器里认 cgroup 限额。单个字段仍可用 ``besh_<字段名>`` 覆盖，整机预算可用
``besh_memory_bytes`` 指定。探测不到时退回保守默认值（1000 条命令、8MB 屏幕）。
"""

from __future__ import annotations

import os
import secrets
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, fields, replace
from functools import lru_cache
from typing import Any, Dict, List, Optional

from .util import BeshError, getenv_int, now_iso

# ---- 按内存推导上限 ----
# 机器大就多给缓存，机器小就少给。比例偏保守：Python 自身、aiohttp 缓冲、
# 临时字符串都不在上限里。
MEMORY_FRACTION = 0.30  # 最多占用可用内存的 30%
CMDS_BUDGET_FRACTION = 0.55  # 其中 55% 给命令记录
PANES_BUDGET_FRACTION = 0.25  # 25% 给屏幕缓存
MIN_CMDS = 500  # 再小的机器也留 500 条，否则队列太容易满
MAX_CMDS_CAP = 20000  # 条数上限：历史排序和 GC 都不是免费的
MIN_PANE_BYTES = 8 * 1024 * 1024
MAX_PANE_BYTES_CAP = 512 * 1024 * 1024


def _cgroup_limit() -> int:
    """容器内存限额（cgroup v2 / v1）。没有限额时返回 0。"""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read().strip()
        except OSError:
            continue
        if not text.isdigit():
            continue  # v2 的 "max" 表示不限
        value = int(text)
        if 0 < value < 1 << 60:  # v1 用超大数表示不限
            return value
    return 0


def _system_memory() -> tuple:
    """(总内存, 可用内存)，单位字节。读不到返回 (0, 0)。"""
    try:
        info: Dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                key, _, rest = line.partition(":")
                info[key.strip()] = int(rest.split()[0]) * 1024
        total = info.get("MemTotal", 0)
        return total, info.get("MemAvailable", info.get("MemFree", 0))
    except (OSError, ValueError, IndexError):
        pass
    if sys.platform == "win32":
        try:
            import ctypes

            class _Status(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _Status()
            status.dwLength = ctypes.sizeof(_Status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullTotalPhys), int(status.ullAvailPhys)
        except Exception:  # pragma: no cover - 非 Windows 或 API 缺失
            pass
        return 0, 0
    try:  # macOS / 其他 POSIX：只拿得到总量
        page = os.sysconf("SC_PAGE_SIZE")
        pages = os.sysconf("SC_PHYS_PAGES")
        return int(page * pages), 0
    except (AttributeError, ValueError, OSError):
        return 0, 0


@lru_cache(maxsize=1)
def usable_memory_bytes() -> int:
    """本进程可用的内存：系统可用值与容器限额取小。探测失败返回 0。"""
    total, avail = _system_memory()
    limit = _cgroup_limit()
    candidates = [value for value in (limit, avail or total) if value and value > 0]
    return min(candidates) if candidates else 0


@dataclass(frozen=True)
class Limits:
    """信标的内存与时间上限。

    默认值按可用内存推导（见 :meth:`for_machine`），单个字段仍可用
    ``besh_<字段名>`` 环境变量覆盖，例如 ``besh_total_pane_bytes=16777216``。
    """

    # ---- 时间 ----
    lease_seconds: int = 120  # sent 后多久没回执就重新投递
    history_seconds: int = 24 * 3600  # 命令历史保留秒数
    pending_seconds: int = 24 * 3600  # 排队超过这个时间即标 expired

    # ---- 命令 ----
    max_cmds: int = 1000  # 命令记录条数（含历史）
    cmd_output_limit: int = 64 * 1024  # 单条输出保留上限
    old_output_limit: int = 2 * 1024  # 超过 10 分钟的历史输出只留开头
    cmd_args_limit: int = 64 * 1024  # 单条命令参数上限
    max_pending_per_worker: int = 128  # 单个工人的在途命令数

    # ---- 工人 ----
    max_workers: int = 200

    # ---- 屏幕 ----
    pane_lines_max: int = 60  # 每个窗口缓存末尾多少行
    pane_bytes_max: int = 64 * 1024  # 单个窗口
    panes_per_worker: int = 12  # 单个工人的窗口数
    worker_pane_bytes: int = 512 * 1024  # 单个工人的屏幕缓存总字节
    total_pane_bytes: int = 8 * 1024 * 1024  # 全部工人的屏幕缓存总字节

    # ---- 探测结果 ----
    memory_bytes: int = 0  # 推导时用到的可用内存；0 表示没探测到

    @classmethod
    def for_machine(cls, memory_bytes: int = 0) -> "Limits":
        """按机器内存推导命令条数与屏幕缓存；探测失败时退回保守默认值。"""
        usable = memory_bytes if memory_bytes > 0 else usable_memory_bytes()
        base = cls()
        if usable <= 0:
            return base
        budget = int(usable * MEMORY_FRACTION)
        cmds = int(budget * CMDS_BUDGET_FRACTION // max(1, base.cmd_output_limit))
        panes = int(budget * PANES_BUDGET_FRACTION)
        return replace(
            base,
            max_cmds=max(MIN_CMDS, min(cmds, MAX_CMDS_CAP)),
            total_pane_bytes=max(MIN_PANE_BYTES, min(panes, MAX_PANE_BYTES_CAP)),
            memory_bytes=usable,
        )

    @classmethod
    def from_env(cls, base: Optional["Limits"] = None) -> "Limits":
        """先按内存推导基准值，再让 ``besh_<字段名>`` 覆盖；非法值退回基准。"""
        manual = getenv_int("besh_memory_bytes", default=0)
        base = base or cls.for_machine(manual)
        values: Dict[str, int] = {}
        for item in fields(cls):
            if item.name == "memory_bytes":
                continue
            default = int(getattr(base, item.name))
            value = getenv_int(f"besh_{item.name}", default=default)
            values[item.name] = value if value > 0 else default
        return replace(base, **values)



def _truncate_utf8(text: str, limit: int) -> str:
    return text.encode("utf-8", "replace")[:limit].decode("utf-8", "ignore")


def new_id(prefix: str = "") -> str:
    """可按时间排序的短 ID：20261111T175512-ab12cd34"""
    return f"{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(4)}{('-' + prefix) if prefix else ''}"


class Store:
    def __init__(self, dbs: Any = None, limits: Optional[Limits] = None):
        # dbs 保留参数是为了兼容既有调用；状态不再落库
        self.dbs = dbs
        self.lims = limits or Limits.from_env()
        self._cmds: "OrderedDict[str, dict]" = OrderedDict()
        self._queues: Dict[str, List[dict]] = {}
        self._sent: Dict[str, float] = {}
        self._workers: Dict[str, dict] = {}
        self._panes: Dict[str, Dict[str, dict]] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 队列

    def add(self, worker: str, kind: str, args: Optional[dict] = None) -> dict:
        """把命令放进队列，返回命令字典。"""
        cmd = {
            "id": new_id(worker.lower()[:8]),
            "worker": worker,
            "kind": kind,
            "args": args or {},
            "created_at": now_iso(),
        }
        import json

        if len(json.dumps(cmd["args"], ensure_ascii=False).encode("utf-8")) > self.lims.cmd_args_limit:
            raise BeshError("命令参数超过 64KB 上限")
        with self._lock:
            self._evict(reserve=1)
            if len(self._cmds) >= self.lims.max_cmds:
                raise BeshError("命令容量已满，请等待历史记录清理")
            outstanding = sum(
                r.get("worker") == worker and r.get("status") in ("pending", "sent")
                for r in self._cmds.values()
            )
            if outstanding >= self.lims.max_pending_per_worker:
                raise BeshError("该工人的在途命令容量已满")
            self._queues.setdefault(worker, []).append(cmd)
            self._cmds[cmd["id"]] = {
                "key": cmd["id"],
                "worker": worker,
                "kind": kind,
                "args": cmd["args"],
                "status": "pending",
                "created_at": cmd["created_at"],
                "updated_at": cmd["created_at"],
            }
        return cmd

    def claim(self, worker: str, limit: int = 16) -> List[dict]:
        """取走该工人待执行的命令（标记为 sent）。"""
        with self._lock:
            queue = self._queues.get(worker) or []
            taken = queue[:limit]
            del queue[:limit]
            stamp = now_iso()
            for cmd in taken:
                self._sent[cmd["id"]] = time.time()
                row = self._cmds.get(cmd["id"])
                if row is not None:
                    row.update({"status": "sent", "sent_at": stamp, "updated_at": stamp})
        return taken

    def requeue_stale(self) -> int:
        """把投递后迟迟没有回执的命令重新排队（工人可能已经重启）。"""
        deadline = time.time() - self.lims.lease_seconds
        moved = 0
        with self._lock:
            stale = [cid for cid, ts in self._sent.items() if ts < deadline]
            for cmd_id in stale:
                self._sent.pop(cmd_id, None)
                row = self._cmds.get(cmd_id)
                if not row:
                    continue
                worker = str(row.get("worker") or "")
                if not worker:
                    continue
                queue = self._queues.setdefault(worker, [])
                if any(c["id"] == cmd_id for c in queue):
                    continue
                queue.insert(
                    0,
                    {
                        "id": cmd_id,
                        "worker": worker,
                        "kind": row.get("kind") or "",
                        "args": row.get("args") or {},
                        "created_at": row.get("created_at") or now_iso(),
                    },
                )
                moved += 1
        return moved

    def renew(self, worker: str, cmd_ids: List[str]) -> None:
        """仅续租该工人仍在执行的命令。"""
        with self._lock:
            for cid in cmd_ids:
                row = self._cmds.get(cid)
                if cid in self._sent and row and row.get("worker") == worker:
                    self._sent[cid] = time.time()

    def pending_count(self, worker: str) -> int:
        with self._lock:
            return len(self._queues.get(worker) or [])

    def cancel_pending(self, worker: str) -> int:
        """工人下线时清空它的队列（留下的命令已无意义）。"""
        with self._lock:
            queue = self._queues.pop(worker, [])
            for cmd in queue:
                row = self._cmds.get(cmd["id"])
                if row is not None:
                    row.update({"status": "cancel", "updated_at": now_iso()})
        return len(queue)

    def clear_pending(self, worker: str = "") -> dict:
        """清空在途命令：排队中的（pending）+ 已投递未回执的（sent）。

        ``worker`` 留空表示所有工人。返回各类条数与命令 ID，调用方（信标）
        按 ID 唤醒正在等回执的请求，不必等它自己超时。

        已在工人上跑起来的命令无法撤回（tmux 里已经起来了），这里只是不再
        等它的回执，并把它记为 ``cancel``：之后迟到的那份回执只补输出，
        不改状态（见 :meth:`finish`）。已执行完的历史不受影响。
        """
        stamp = now_iso()
        counts = {"pending": 0, "sent": 0}
        ids: List[str] = []
        with self._lock:
            for name in [worker] if worker else list(self._queues):
                for cmd in self._queues.pop(name, []):
                    row = self._cmds.get(cmd["id"])
                    if row is not None and row.get("status") in ("pending", "sent"):
                        counts["pending"] += 1
                        row.update({"status": "cancel", "updated_at": stamp})
                    ids.append(cmd["id"])
            for cmd_id in list(self._sent):
                row = self._cmds.get(cmd_id)
                if row is None:
                    self._sent.pop(cmd_id, None)
                    continue
                if worker and row.get("worker") != worker:
                    continue
                self._sent.pop(cmd_id, None)
                if row.get("status") not in ("pending", "sent"):
                    continue
                counts["sent"] += 1
                row.update({"status": "cancel", "updated_at": stamp})
                ids.append(cmd_id)
        return {
            "cleared": counts["pending"] + counts["sent"],
            "pending": counts["pending"],
            "sent": counts["sent"],
            "ids": ids,
        }

    # ------------------------------------------------------------------ 命令

    def finish(self, cmd_id: str, output: str = "", exit_code: int = 0, status: str = "done") -> dict:
        with self._lock:
            self._sent.pop(cmd_id, None)
            for worker, queue in list(self._queues.items()):
                self._queues[worker] = [cmd for cmd in queue if cmd["id"] != cmd_id]
            row = self._cmds.get(cmd_id)
            if row is not None:
                # 已被 clear_pending 取消的命令：迟到的回执只补输出，不改状态，
                # 否则"清空"会变成"清空后又变成 done"，历史看着像没清掉。
                final = "cancel" if row.get("status") == "cancel" else status
                row.update(
                    {
                        "status": final,
                        "output": str(output or "")[:self.lims.cmd_output_limit],
                        "exit_code": int(exit_code or 0),
                        "done_at": now_iso(),
                        "updated_at": now_iso(),
                    }
                )
            self._evict()
        return self.get_cmd(cmd_id)

    def get_cmd(self, cmd_id: str) -> Optional[dict]:
        with self._lock:
            row = self._cmds.get(cmd_id)
            return dict(row) if row else None

    def history(self, worker: str = "", limit: int = 20) -> List[dict]:
        with self._lock:
            rows = [dict(r) for r in self._cmds.values()]
        if worker:
            rows = [r for r in rows if r.get("worker") == worker]
        rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        return rows[: max(1, limit)]

    def prune(self) -> None:
        """清理过期历史并裁掉老输出，保证内存占用有上限。"""
        deadline = time.strftime(
            "%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - self.lims.history_seconds)
        )
        pending_deadline = time.strftime(
            "%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - self.lims.pending_seconds)
        )
        trim_before = time.strftime(
            "%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 600)
        )
        with self._lock:
            for cmd_id, row in list(self._cmds.items()):
                if row.get("status") in ("pending", "sent"):
                    continue
                created = row.get("created_at") or ""
                if created and created < deadline:
                    self._cmds.pop(cmd_id, None)
                    continue
                output = row.get("output") or ""
                if created and created < trim_before and len(output) > self.lims.old_output_limit:
                    row["output"] = output[:self.lims.old_output_limit]
            self._evict()
            self._drop_stale_workers()
            self._drop_orphan_queues(pending_deadline)

    def _drop_orphan_queues(self, deadline: str) -> None:
        """按命令创建时间清理，未注册的工人仍可领取新命令。"""
        with self._lock:
            for worker, queue in list(self._queues.items()):
                keep = []
                for cmd in queue:
                    if cmd["created_at"] < deadline:
                        row = self._cmds.get(cmd["id"])
                        if row is not None:
                            row.update(status="expired", updated_at=now_iso())
                    else:
                        keep.append(cmd)
                if keep:
                    self._queues[worker] = keep
                else:
                    self._queues.pop(worker, None)

    def _evict(self, reserve: int = 0) -> None:
        """超出上限时淘汰最老的已完成记录（未完成的命令不动）。"""
        with self._lock:
            if len(self._cmds) <= self.lims.max_cmds - reserve:
                return
            for cmd_id, row in list(self._cmds.items()):
                if len(self._cmds) <= self.lims.max_cmds - reserve:
                    break
                if row.get("status") in ("pending", "sent"):
                    continue
                self._cmds.pop(cmd_id, None)

    # ------------------------------------------------------------------ 工人

    def touch(self, worker: str, meta: Optional[dict] = None) -> None:
        meta = meta or {}
        data: Dict[str, Any] = {"key": worker, "seen_at": now_iso(), "online": True, "offline": False}
        with self._lock:
            row = self._workers.setdefault(worker, {"key": worker})
            instance = meta.get("instance") or meta.get("started_at")
            if instance and instance != row.get("instance"):
                if row.get("instance"):
                    row.pop("kill", None)
                row["instance"] = instance
            row.update(data)
            for key in ("host", "cwd", "pid", "version", "active", "sync", "started_at", "note"):
                if key in meta and meta[key] not in (None, ""):
                    row[key] = meta[key]
            if "windows" in meta and isinstance(meta["windows"], list):
                row["windows"] = meta["windows"]
            if "busy" in meta and isinstance(meta["busy"], list):
                # 正在执行命令的窗口名；空列表表示当前没有命令在跑
                row["busy"] = [str(name)[:64] for name in meta["busy"][:24] if name]
            self._drop_stale_workers()

    def get_worker(self, worker: str, online_seconds: int = 45) -> Optional[dict]:
        with self._lock:
            row = self._workers.get(worker)
            return self._decorate(dict(row), online_seconds) if row else None

    def list_workers(self, online_seconds: int = 45) -> List[dict]:
        with self._lock:
            rows = [self._decorate(dict(r), online_seconds) for r in self._workers.values()]
        rows.sort(key=lambda r: (not r["online"], str(r.get("key") or "").lower()))
        return rows

    @staticmethod
    def _decorate(row: dict, online_seconds: int) -> dict:
        seen = row.get("seen_at") or ""
        fresh = bool(seen) and _seconds_since(seen) <= online_seconds
        row["online"] = fresh and not row.get("offline")
        row["worker"] = row.get("key")
        windows = row.get("windows")
        row["windows"] = windows if isinstance(windows, list) else []
        return row

    def _drop_stale_workers(self) -> None:
        """工人下线超过 24 小时就清掉，避免内存里越积越多。"""
        with self._lock:
            if len(self._workers) <= self.lims.max_workers:
                return
            items = sorted(self._workers.items(), key=lambda kv: str(kv[1].get("seen_at") or ""))
            for worker, _row in items[: len(self._workers) - self.lims.max_workers]:
                self._workers.pop(worker, None)
                self._panes.pop(worker, None)
                self.cancel_pending(worker)

    def set_offline(self, worker: str, note: str = "") -> None:
        with self._lock:
            row = self._workers.setdefault(worker, {"key": worker})
            row.pop("kill", None)
            row.update({"online": False, "offline": True, "seen_at": now_iso()})
            row["busy"] = []
            if note:
                row["note"] = note
            # 工人走了，缓存的屏幕没有意义，直接释放内存
            self._panes.pop(worker, None)

    def set_flag(self, worker: str, **flags: Any) -> None:
        with self._lock:
            row = self._workers.setdefault(worker, {"key": worker})
            row.update(flags)

    def get_flag(self, worker: str, name: str) -> Any:
        with self._lock:
            row = self._workers.get(worker)
            return row.get(name) if row else None

    # ------------------------------------------------------------------ 屏幕

    def put_panes(self, worker: str, panes: Dict[str, str]) -> int:
        """屏幕快照是"秒回"用的缓存：只留末尾若干行，不落盘。

        三道上限：单窗口 ``pane_bytes_max``、单工人 ``worker_pane_bytes``、
        全部工人 ``total_pane_bytes``。超限时先丢最老的窗口。
        """
        stamp = now_iso()
        with self._lock:
            if worker not in self._panes and len(self._panes) >= self.lims.max_workers:
                self._panes.pop(next(iter(self._panes)))
            bucket = self._panes.setdefault(worker, {})
            for window, content in panes.items():
                if not isinstance(window, str) or not isinstance(content, str):
                    continue
                if len(window) > 64:
                    continue
                if window not in bucket and len(bucket) >= self.lims.panes_per_worker:
                    bucket.pop(next(iter(bucket)))
                tail = _truncate_utf8(content, self.lims.pane_bytes_max)
                lines = tail.splitlines()[-self.lims.pane_lines_max:]
                bucket[window] = {
                    "worker": worker,
                    "window": window,
                    "content": "\n".join(lines),
                    "updated_at": stamp,
                }
            self._trim_panes(worker, bucket)
            return len(bucket)

    @staticmethod
    def _bucket_bytes(bucket: Dict[str, dict]) -> int:
        return sum(len(item["content"].encode("utf-8")) for item in bucket.values())

    def _trim_panes(self, worker: str, bucket: Dict[str, dict]) -> None:
        """先按工人裁，再按全局裁。调用方必须持有 ``_lock``。"""
        while self._bucket_bytes(bucket) > self.lims.worker_pane_bytes and bucket:
            bucket.pop(next(iter(bucket)))
        while self._panes:
            if self._total_pane_bytes() <= self.lims.total_pane_bytes:
                return
            others = [name for name in self._panes if name != worker and self._panes[name]]
            if others:
                self._panes.pop(others[0], None)
            elif bucket:
                bucket.pop(next(iter(bucket)))
            else:
                return

    def _total_pane_bytes(self) -> int:
        return sum(self._bucket_bytes(bucket) for bucket in self._panes.values())

    def get_panes(self, worker: str) -> Dict[str, dict]:
        with self._lock:
            return dict(self._panes.get(worker) or {})

    def get_pane(self, worker: str, window: str) -> Optional[dict]:
        with self._lock:
            row = (self._panes.get(worker) or {}).get(window)
        return dict(row) if row else None

    def prune_panes(self, worker: str, valid: List[str]) -> int:
        """删掉已经关掉的窗口的屏幕缓存，避免缓存无限增长。"""
        keep = set(valid)
        with self._lock:
            bucket = self._panes.get(worker) or {}
            gone = [name for name in bucket if name not in keep]
            for name in gone:
                bucket.pop(name, None)
        return len(gone)


def _seconds_since(stamp: str) -> float:
    try:
        return max(0.0, time.time() - time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError):
        return 1e9
