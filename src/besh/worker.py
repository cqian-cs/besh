# SPDX-FileCopyrightText: 2026-present cqian-cs <cqian.cs@qq.com>
#
# SPDX-License-Identifier: MIT
"""工人：向信标轮询命令，转交给本机的 tmux 执行。

工人不提供安全隔离（它本来就跑在容器/虚拟机里），只用两个 tmux 会话：

* ``besh_worker`` —— 所有窗口都在这里，命令在此执行
* ``besh_sync``   —— 定时把工作目录同步到对象存储（rclone）
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import zlib
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from .client import Beacon
from .util import (
    BeshError,
    extract_marker,
    DEFAULT_SYNC_INTERVAL,
    getenv,
    getenv_int,
    safe_id,
    safe_window,
    today,
    shorten,
)

SESSION_WORKER = "besh_worker"
SESSION_SYNC = "besh_sync"


def _env_limit(name: str, default: int) -> int:
    """读 ``besh_*`` 覆盖值；非法值和非正数退回默认。"""
    value = getenv_int(name, default=default)
    return value if value > 0 else default


# 推送给信标的屏幕快照行数（WebShell 够看，live capture 仍可要更多）
PANE_LINES = _env_limit("besh_pane_lines", 120)
# 每隔多久无视摘要全量推一次屏幕（信标丢弃缓存或重启后靠它自愈）
FULL_PUSH_SECONDS = _env_limit("besh_full_push_seconds", 30)
# 本机保留多少条已执行结果（用于补发回执）
RESULT_CACHE_LIMIT = _env_limit("besh_result_cache", 512)
# 单条结果回报给信标的输出上限
RESULT_OUTPUT_LIMIT = _env_limit("besh_result_output_limit", 64 * 1024)

# 空闲时若长轮询“秒回空”（小于该秒数），说明没起到阻塞作用，需要退避防空转
IDLE_FAST_RETURN = 1.0
# 退避基数（实际会加 0~100% 随机抖动，避免多工人同时重连形成尖峰）
IDLE_BACKOFF = 0.5


# --------------------------------------------------------------------- tmux 基础


def tmux_bin() -> str:
    return getenv("besh_tmux", default="tmux") or "tmux"


def require_tmux() -> str:
    path = shutil.which(tmux_bin())
    if not path:
        raise BeshError(
            "没有找到 tmux。工人需要 tmux 来托管窗口，请先安装：\n"
            "  Debian/Ubuntu: sudo apt install -y tmux\n"
            "  Termux:        pkg install -y tmux\n"
            "  Alpine:        apk add tmux"
        )
    return path


def tmux(*args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        [tmux_bin(), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        errors="replace",
    )


def tmux_ok(*args: str, timeout: int = 30) -> Tuple[bool, str]:
    try:
        ret = tmux(*args, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        return False, str(exc)
    out = (ret.stdout or "") + (ret.stderr or "")
    return ret.returncode == 0, out.strip()


def session_exists(name: str) -> bool:
    return tmux_ok("has-session", "-t", f"={name}")[0]


def target_of(window: str = "", session: str = SESSION_WORKER) -> str:
    """构造 tmux 目标；= 前缀表示会话名精确匹配。"""
    window = safe_window(window)
    return f"={session}:{window}" if window else f"={session}"


def resolve_window(window: str = "", session: str = SESSION_WORKER) -> str:
    """把空窗口解析成会话当前的活动窗口名。

    send-keys / capture-pane 都是 pane 类命令，裸会话目标（``=besh_worker``）
    在部分 tmux 版本上解析不到 pane，导致"不带 :window 就超时"。
    统一解析成 ``SESSION:WINDOW`` 形式最稳。
    """
    name = safe_window(window)
    if name:
        return name
    windows = list_windows(session)
    for win in windows:
        if win.get("active"):
            return str(win.get("name") or "")
    return str(windows[0].get("name") or "") if windows else ""


def list_windows(session: str = SESSION_WORKER) -> List[dict]:
    fmt = "\t".join(
        [
            "#{window_index}",
            "#{window_name}",
            "#{window_active}",
            "#{pane_current_path}",
            "#{pane_current_command}",
            "#{window_width}x#{window_height}",
            "#{window_activity}",
        ]
    )
    ok, out = tmux_ok("list-windows", "-t", f"={session}", "-F", fmt)
    if not ok:
        return []
    windows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        windows.append(
            {
                "index": parts[0],
                "name": parts[1],
                "active": parts[2] == "1",
                "path": parts[3],
                "command": parts[4],
                "size": parts[5],
                "activity": parts[6],
            }
        )
    return windows


def window_exists(name: str, session: str = SESSION_WORKER) -> bool:
    return any(w["name"] == name for w in list_windows(session))


def ensure_window(name: str, workdir: str, session: str = SESSION_WORKER) -> None:
    """窗口不存在就创建（README：发送按键时窗口不存在则自动创建）。"""
    name = safe_window(name)
    if not name or window_exists(name, session):
        return
    tmux(
        "new-window",
        "-d",
        "-t",
        f"={session}",
        "-n",
        name,
        "-c",
        workdir,
    )


def capture(window: str, lines: int = 50, escapes: bool = True, session: str = SESSION_WORKER) -> str:
    window = resolve_window(window, session)
    args = ["capture-pane", "-p", "-t", target_of(window, session), "-S", f"-{max(1, lines)}"]
    if escapes:
        args.append("-e")
    ok, out = tmux_ok(*args)
    if not ok:
        return ""
    # 去掉屏幕底部的空行，命令行里看着舒服些
    lines_out = out.split("\n")
    while len(lines_out) > 1 and not lines_out[-1].strip():
        lines_out.pop()
    return "\n".join(lines_out)


def send_keys(window: str, keys: List[str], literal: bool = False, literal_first: bool = False,
              session: str = SESSION_WORKER, workdir: str = ".") -> str:
    """发送按键。

    与 tmux 一致：普通模式下参数会被当作按键名解析，不认识的按字面发送；
    literal=True 时全部按字面发送；literal_first=True 时只把前面的文本当字面，
    最后一个参数当按键（``type_text`` 用这个模式，避免文本恰好是 ``Enter``）。
    """
    if not keys:
        return ""
    # 空窗口 = 会话当前窗口：解析成窗口名，避免裸会话目标在 pane 类命令里失效
    window = resolve_window(window, session)
    if window:
        ensure_window(window, workdir, session)
    target = target_of(window, session)
    if literal:
        text = " ".join(keys)
        ok, out = tmux_ok("send-keys", "-l", "-t", target, text)
        return "" if ok else out
    if literal_first and len(keys) > 1:
        text = " ".join(keys[:-1])
        ok, out = tmux_ok("send-keys", "-l", "-t", target, text)
        if not ok:
            return out
        ok, out = tmux_ok("send-keys", "-t", target, keys[-1])
        return "" if ok else out
    ok, out = tmux_ok("send-keys", "-t", target, *keys)
    return "" if ok else out


def new_window(name: str, workdir: str, command: str = "", session: str = SESSION_WORKER) -> str:
    name = safe_window(name)
    args = ["new-window", "-d", "-t", f"={session}", "-n", name, "-c", workdir]
    if command:
        args.append(command)
    ok, out = tmux_ok(*args)
    return "" if ok else out


def kill_window(name: str, session: str = SESSION_WORKER) -> str:
    if not name:
        return "需要窗口名"
    ok, out = tmux_ok("kill-window", "-t", target_of(name, session))
    return "" if ok else out


def kill_sessions() -> None:
    for name in (SESSION_WORKER, SESSION_SYNC):
        if session_exists(name):
            tmux_ok("kill-session", "-t", f"={name}")


def ensure_worker_session(workdir: str, first_window: str = "main") -> None:
    """确保 besh_worker 会话存在，并且至少有一个窗口。"""
    if not session_exists(SESSION_WORKER):
        ok, out = tmux_ok(
            "new-session",
            "-d",
            "-s",
            SESSION_WORKER,
            "-n",
            first_window,
            "-c",
            workdir,
        )
        if not ok:
            raise BeshError(f"创建 tmux 会话失败：{out}")
    if not list_windows():
        ensure_window(first_window or "main", workdir)


# --------------------------------------------------------------------- 对象存储


def rclone_bin() -> str:
    return getenv("besh_rclone", default="rclone") or "rclone"


def remote_base() -> str:
    from .storage import remote_base as _remote_base

    return _remote_base()


def sync_once(workdir: str, worker: str, date: str = "") -> Tuple[int, str]:
    """把工作目录同步到 ``cf:besh/YYYY-MM-DD/WORKER_ID/``。"""
    if not shutil.which(rclone_bin()):
        return 127, "未安装 rclone，跳过同步（参考 README 安装并配置 RCLONE_CONFIG_CF_*）"
    date = date or today()
    dest = f"{remote_base()}/{date}/{worker}"
    args = [
        rclone_bin(),
        "copy",
        workdir,
        dest,
        "--transfers",
        "8",
        "--checkers",
        "8",
        "--stats-one-line",
        "--stats",
        "30s",
        "--log-level",
        "INFO",
    ]
    exclude = getenv("besh_exclude")
    if exclude:
        for pattern in exclude.split(","):
            pattern = pattern.strip()
            if pattern:
                args += ["--exclude", pattern]
    try:
        ret = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=3600)
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        return 1, f"rclone 执行失败：{exc}"
    out = ((ret.stdout or "") + (ret.stderr or "")).strip()
    return ret.returncode, out[-4000:]


def restore_once(workdir: str, worker: str, date: str = "", path: str = "") -> Tuple[int, str]:
    if not shutil.which(rclone_bin()):
        return 127, "未安装 rclone，无法恢复"
    from .storage import remote_path, safe_rel_path

    src = remote_path(worker, safe_rel_path(path), date)
    args = [rclone_bin(), "copy", src, workdir, "--transfers", "8", "--stats-one-line"]
    try:
        ret = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=3600)
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        return 1, f"rclone 执行失败：{exc}"
    out = ((ret.stdout or "") + (ret.stderr or "")).strip()
    return ret.returncode, out[-4000:]


def sync_loop(workdir: str, worker: str, interval: int = DEFAULT_SYNC_INTERVAL) -> None:
    """在 besh_sync 会话里跑的循环：定期备份，日期跨天自动换目录。"""
    interval = max(10, int(interval or DEFAULT_SYNC_INTERVAL))
    print(f"[besh_sync] worker={worker} dir={workdir} remote={remote_base()} interval={interval}s", flush=True)
    last_date = ""
    while True:
        date = today()
        if date != last_date:
            print(f"[besh_sync] {time.strftime('%H:%M:%S')} 备份到 {remote_base()}/{date}/{worker}", flush=True)
            last_date = date
        code, out = sync_once(workdir, worker, date)
        stamp = time.strftime("%H:%M:%S")
        if code == 0:
            print(f"[besh_sync] {stamp} ok {shorten(out or 'synced', 120)}", flush=True)
            last_date = date
        else:
            print(f"[besh_sync] {stamp} failed({code}) {shorten(out, 300)}", flush=True)
            last_date = ""  # 失败后下一轮重试
        time.sleep(interval)


# --------------------------------------------------------------------- 工人主循环


class Worker:
    def __init__(
        self,
        worker_id: str,
        beacon: Beacon,
        workdir: str,
        sync: bool = True,
        interval: float = 2.0,
        pane_interval: float = 2.5,
        first_window: str = "main",
        poll_wait: int = 20,
    ):
        self.id = safe_id(worker_id, "工人ID")
        self.beacon = beacon
        self.workdir = os.path.abspath(workdir)
        self.sync_enabled = sync
        self.interval = max(0.0, float(interval))
        self.pane_interval = max(1.0, float(pane_interval))
        self.first_window = safe_window(first_window) or "main"
        self.poll_wait = max(0, min(int(poll_wait), 55))
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.stop = False
        self._done: "OrderedDict[str, dict]" = OrderedDict()
        self.instance = os.urandom(16).hex()
        self._state_lock = threading.RLock()
        self._active: Dict[str, str] = {}  # 命令ID -> 窗口名（空表示不占窗口）
        self._unreported: set[str] = set()
        self._lanes: Dict[str, deque] = {}
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="besh-exec")
        self._control_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="besh-control")
        self._last_full_push = 0.0
        self._control_tail = None
        self._sync_note = "off"
        self._threads: List[threading.Thread] = []

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> None:
        require_tmux()
        os.makedirs(self.workdir, exist_ok=True)
        os.chdir(self.workdir)
        ensure_worker_session(self.workdir, self.first_window)
        if self.sync_enabled:
            self._start_sync_session()
        print(f"besh worker {self.id}")
        print(f"  beacon : {self.beacon}")
        print(f"  workdir: {self.workdir}")
        print(f"  tmux   : {SESSION_WORKER} / {SESSION_SYNC if self.sync_enabled else '(sync off)'}")
        print("  提示   : Ctrl-C 只停轮询，tmux 窗口里的任务会继续跑")
        self._spawn(self._pane_loop, "besh-panes")
        try:
            self._loop()
        except KeyboardInterrupt:
            print("\n收到 Ctrl-C，工人退出（tmux 窗口保留）")
        finally:
            self.stop = True
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._control_executor.shutdown(wait=False, cancel_futures=True)
            try:
                self.beacon.call("offline", worker=self.id, note="worker stopped", _timeout=10)
            except Exception:
                pass

    def _spawn(self, fn, name: str) -> None:
        thread = threading.Thread(target=fn, name=name, daemon=True)
        thread.start()
        self._threads.append(thread)

    def _start_sync_session(self) -> None:
        if not shutil.which(rclone_bin()):
            self._sync_note = "rclone missing"
            print("! 未安装 rclone：本次不启动 besh_sync（工作目录不会备份到对象存储）")
            return
        if session_exists(SESSION_SYNC):
            print(f"  {SESSION_SYNC} 会话已存在，复用")
            self._sync_note = "on"
            return
        interval = getenv_int("besh_sync_interval", default=DEFAULT_SYNC_INTERVAL)
        cmd = (
            f"{_quote(sys.executable)} -m besh sync-loop "
            f"--worker {_quote(self.id)} --dir {_quote(self.workdir)} --interval {interval}"
        )
        ok, out = tmux_ok(
            "new-session", "-d", "-s", SESSION_SYNC, "-c", self.workdir, cmd
        )
        if ok:
            self._sync_note = "on"
        else:
            self._sync_note = f"error: {shorten(out, 80)}"
            print(f"! 启动 {SESSION_SYNC} 失败：{out}")

    def _mark_done(self, cmd_id: str, result: dict) -> None:
        with self._state_lock:
            self._done[cmd_id] = result
            self._unreported.add(cmd_id)
            while len(self._done) > RESULT_CACHE_LIMIT:
                removable = next((cid for cid in self._done if cid not in self._unreported), None)
                if removable is None:
                    break
                self._done.pop(removable)

    def _report_result(self, cmd_id: str) -> None:
        with self._state_lock:
            result = self._done.get(cmd_id)
        if result is None:
            return
        try:
            ret = self.beacon.call("report", cmd_id=cmd_id, **result, _timeout=10)
            if not isinstance(ret, dict) or not ret.get("suc"):
                raise BeshError("信标未确认回执")
        except Exception as exc:
            print(f"! 上报结果失败：{shorten(str(exc), 160)}")
        else:
            with self._state_lock:
                self._unreported.discard(cmd_id)

    def _retry_reports(self) -> None:
        with self._state_lock:
            pending = list(self._unreported)
        for cid in pending:
            self._report_result(cid)

    def _dispatch(self, cmd: dict) -> None:
        cid = str(cmd.get("id") or "")
        with self._state_lock:
            if not cid or cid in self._active:
                return
            self._active[cid] = ""
            duplicate = cid in self._done
        args = dict(cmd.get("args") or {})
        cmd = dict(cmd, args=args)
        kind = cmd.get("kind")
        # 控制按键不排在长 run 后面，保证 Ctrl-C 可达。
        if duplicate or kind in ("keys", "capture", "windows", "newwin", "killwin", "exit"):
            self._control_tail = self._control_executor.submit(self._execute_active, cmd)
            return
        window = resolve_window(str(args.get("window") or ""))
        args["window"] = window
        cmd["_control_before"] = self._control_tail
        with self._state_lock:
            self._active[cid] = window
        lane = window if kind in ("run", "newwin") else "__storage__"
        with self._state_lock:
            queue = self._lanes.setdefault(lane, deque())
            queue.append(cmd)
            if len(queue) == 1:
                self._executor.submit(self._drain_lane, lane)

    def _execute_active(self, cmd: dict) -> None:
        try:
            before = cmd.get("_control_before")
            if before is not None:
                try:
                    before.result()
                except Exception:  # 前一条控制命令失败不影响本条
                    pass
            if not self.stop:
                self._exec(cmd)
        finally:
            with self._state_lock:
                self._active.pop(cmd["id"], None)

    def _drain_lane(self, lane: str) -> None:
        while True:
            with self._state_lock:
                queue = self._lanes.get(lane)
                if not queue:
                    self._lanes.pop(lane, None)
                    return
                cmd = queue[0]
            self._execute_active(cmd)
            with self._state_lock:
                self._lanes[lane].popleft()
                if not self._lanes[lane]:
                    self._lanes.pop(lane)
                    return

    # ---------------------------------------------------------------- 状态采集

    def _meta(self) -> dict:
        windows = list_windows()
        active = next((w["name"] for w in windows if w.get("active")), "")
        with self._state_lock:
            running = list(self._active)
            busy = sorted({name for name in self._active.values() if name})
        return {
            "instance": self.instance,
            "running": running,
            "busy": busy,
            "host": socket.gethostname(),
            "cwd": self.workdir,
            "pid": os.getpid(),
            "version": _version(),
            "started_at": self.started_at,
            "windows": windows,
            "active": active,
            "sync": self._sync_note,
        }

    def _pane_loop(self) -> None:
        """定期把所有窗口的屏幕推给信标：Web 界面/遥控器 capture 才能秒回。"""
        last: Dict[str, str] = {}
        while not self.stop:
            try:
                self._retry_reports()
                self._push_panes(last)
            except Exception:
                pass
            for _ in range(int(self.pane_interval * 10)):
                if self.stop:
                    return
                time.sleep(0.1)

    def _push_panes(self, last: Dict[str, str]) -> bool:
        """只上报内容有变化的窗口；全部没变就不发请求（空闲时不产生任何写入）。

        ``last`` 保存每个窗口上次内容的摘要，用于去重。窗口被关掉时同步清理，
        避免信标里残留旧屏幕。

        负载用 zlib 压缩后 base64 传输：sqless 会把请求体整个打印到 stdout，
        未压缩时一次全屏推送就是上百 KB 日志——这是磁盘 IO 飙升的主因。
        """
        windows = list_windows()
        names = {str(w.get("name") or "") for w in windows}
        for gone in [k for k in last if k not in names]:
            last.pop(gone, None)
        changed: Dict[str, str] = {}
        digests: Dict[str, str] = {}
        full = time.monotonic() - self._last_full_push >= FULL_PUSH_SECONDS
        for win in windows[:12]:
            name = str(win.get("name") or "")
            content = capture(name, lines=PANE_LINES, escapes=True)
            digest = hashlib.md5(content.encode("utf-8", "replace")).hexdigest()
            if full or last.get(name) != digest:
                changed[name] = content
                digests[name] = digest
        if not changed:
            return False
        blob = zlib.compress(json.dumps(changed, ensure_ascii=False).encode("utf-8"), 6)
        payload = "z:" + base64.b64encode(blob).decode("ascii")
        ret = self.beacon.call("panes", worker=self.id, panes_json=payload, _timeout=15)
        if not isinstance(ret, dict) or not ret.get("suc"):
            raise BeshError("信标未确认屏幕快照")
        last.update(digests)
        if full:
            self._last_full_push = time.monotonic()
        return True

    # ---------------------------------------------------------------- 命令执行

    def _loop(self) -> None:
        errors = 0
        while not self.stop:
            started = time.monotonic()
            try:
                with self._state_lock:
                    capacity = min(16, max(0, 64 - len(self._active) - len(self._unreported)))
                ret = self.beacon.poll(self.id, self._meta(), wait=self.poll_wait, capacity=capacity)
                errors = 0
            except Exception as exc:
                errors += 1
                print(f"! 轮询失败（{shorten(str(exc), 160)}），{min(errors * 2, 20)}s 后重试")
                for _ in range(min(errors * 2, 20) * 10):
                    if self.stop:
                        return
                    time.sleep(0.1)
                continue
            if ret.get("kill"):
                print("信标要求退出，正在关闭 tmux 会话…")
                kill_sessions()
                self.stop = True
                break
            executed = 0
            for cmd in ret.get("data") or []:
                self._dispatch(cmd)
                executed += 1
            self._pace(executed, time.monotonic() - started)

    def _pace(self, executed: int, elapsed: float) -> None:
        """控制请求节奏，兼顾实时性与信标压力。

        * 执行过命令：节流 interval 秒（避免连续命令挤爆工人和信标）
        * 空闲且长轮询确实挂起过（elapsed 接近 poll_wait）：立刻续上，命令零延迟
        * 空闲但服务端秒回空（超时配置过小 / 代理断流 / 重启瞬间）：
          小幅退避，避免工人空转把信标打满
        """
        if executed:
            if self.interval:
                time.sleep(self.interval)
        elif elapsed < IDLE_FAST_RETURN:
            time.sleep(IDLE_BACKOFF + random.uniform(0, IDLE_BACKOFF))

    def _exec(self, cmd: dict) -> None:
        cmd_id = str(cmd.get("id") or "")
        if not cmd_id:
            return
        with self._state_lock:
            done = cmd_id in self._done
        if done:
            self._report_result(cmd_id)
            return
        kind = cmd.get("kind") or ""
        args = cmd.get("args") or {}
        output, code, status = "", 0, "done"
        try:
            output, code, status = self.handle(kind, args)
        except Exception as exc:  # 单条命令失败不影响工人
            output, code, status = f"{type(exc).__name__}: {exc}", 1, "error"
        self._mark_done(cmd_id, {
            "output": str(output or "")[:RESULT_OUTPUT_LIMIT],
            "exit_code": int(code),
            "status": status,
        })
        self._report_result(cmd_id)

    def handle(self, kind: str, args: dict) -> Tuple[str, int, str]:
        if kind == "keys":
            err = send_keys(
                str(args.get("window") or ""),
                [str(k) for k in (args.get("keys") or [])],
                literal=bool(args.get("literal")),
                literal_first=bool(args.get("text_literal_first")),
                workdir=self.workdir,
            )
            return err, (1 if err else 0), ("error" if err else "done")
        if kind == "capture":
            content = capture(
                str(args.get("window") or ""),
                lines=int(args.get("lines") or 50),
                escapes=bool(args.get("escapes", True)),
            )
            return content, 0, "done"
        if kind == "windows":
            return json.dumps(list_windows(), ensure_ascii=False), 0, "done"
        if kind == "newwin":
            err = new_window(
                str(args.get("window") or ""), self.workdir, str(args.get("command") or "")
            )
            return err, (1 if err else 0), ("error" if err else "done")
        if kind == "killwin":
            err = kill_window(str(args.get("window") or ""))
            return err, (1 if err else 0), ("error" if err else "done")
        if kind == "sync":
            code, out = sync_once(self.workdir, self.id, str(args.get("date") or ""))
            return out, code, ("done" if code == 0 else "error")
        if kind == "restore":
            code, out = restore_once(
                self.workdir, self.id, str(args.get("date") or ""), str(args.get("path") or "")
            )
            return out, code, ("done" if code == 0 else "error")
        if kind == "shell":
            return self._shell(str(args.get("command") or ""))
        if kind == "run":
            return self._run(
                str(args.get("command") or ""),
                str(args.get("window") or ""),
                int(args.get("timeout") or 30),
            )
        if kind == "exit":
            self.stop = True
            return "bye", 0, "done"
        return f"未知命令类型: {kind}", 1, "error"

    def _run(self, command: str, window: str = "", timeout: int = 30) -> Tuple[str, int, str]:
        """在本地 tmux 里执行一条命令并取回输出（哨兵法，全在工人侧完成）。

        放在工人侧做，免去"信标反复抓屏"的网络往返：信标只发一条命令、
        等一次回执，交互延迟从多次往返降到一次。
        """
        command = command.strip()
        if not command:
            return "命令为空", 1, "error"
        window = resolve_window(window, SESSION_WORKER)
        marker = f"__BESH_{os.urandom(4).hex()}__"
        line = f'{command}; echo "{marker}$?"'
        err = send_keys(window, [line, "Enter"], workdir=self.workdir)
        if err:
            return err, 1, "error"
        deadline = time.monotonic() + max(1, min(timeout, 600))
        content = ""
        while not self.stop and time.monotonic() < deadline:
            content = capture(window, lines=400, escapes=False)
            code, body = extract_marker(content, marker)
            if code is not None:
                return body, code, "done"
            time.sleep(0.1)
        return (
            f"命令在 {timeout}s 内没有结束（可能进入了交互式程序）\n{content[-1500:]}",
            124,
            "error",
        )

    def _shell(self, command: str) -> Tuple[str, int, str]:
        if not command:
            return "命令为空", 1, "error"
        ret = subprocess.run(
            command,
            shell=True,
            cwd=self.workdir,
            capture_output=True,
            text=True,
            errors="replace",
        )
        out = ((ret.stdout or "") + (ret.stderr or "")).strip()
        return out[-8000:], ret.returncode, ("done" if ret.returncode == 0 else "error")


def _quote(text: str) -> str:
    return shlex.quote(str(text))


def _version() -> str:
    from .__about__ import __version__

    return __version__


def run_worker(
    worker_id: str,
    beacon: Beacon,
    workdir: Optional[str] = None,
    sync: bool = True,
    interval: float = 2.0,
    pane_interval: float = 2.5,
    first_window: str = "main",
    poll_wait: int = 20,
) -> int:
    """``besh worker WORKER_ID`` 的入口。

    工作目录默认是 ``./WORKER_ID``（README 约定），不存在则创建。
    """
    worker_id = safe_id(worker_id, "工人ID")
    path = os.path.abspath(workdir or worker_id)
    worker = Worker(
        worker_id,
        beacon,
        path,
        sync=sync,
        interval=interval,
        pane_interval=pane_interval,
        first_window=first_window,
        poll_wait=poll_wait,
    )
    worker.start()
    return 0
