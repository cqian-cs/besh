# SPDX-FileCopyrightText: 2026-present cqian-cs <cqian.cs@qq.com>
#
# SPDX-License-Identifier: MIT
"""工人：tmux 命令拼装、命令分发、rclone 备份。"""

import re
import subprocess
import threading
import time

import pytest

from besh import worker as worker_mod
from besh.client import Beacon
from besh.worker import SESSION_WORKER, Worker


@pytest.fixture()
def recorded(monkeypatch):
    calls = []

    def fake_tmux_ok(*args, timeout=30):
        calls.append(args)
        return True, ""

    monkeypatch.setattr(worker_mod, "tmux_ok", fake_tmux_ok)
    monkeypatch.setattr(worker_mod, "session_exists", lambda name: True)
    monkeypatch.setattr(worker_mod, "window_exists", lambda *a, **k: True)
    return calls


def test_target_of():
    assert worker_mod.target_of("main") == f"={SESSION_WORKER}:main"
    assert worker_mod.target_of("") == f"={SESSION_WORKER}"


def test_worker_limits_read_env(monkeypatch):
    """工人侧上限可覆盖；非法值和非正数退回默认。"""
    monkeypatch.setenv("besh_pane_lines", "40")
    assert worker_mod._env_limit("besh_pane_lines", 120) == 40
    monkeypatch.setenv("besh_pane_lines", "0")
    assert worker_mod._env_limit("besh_pane_lines", 120) == 120
    monkeypatch.setenv("besh_pane_lines", "abc")
    assert worker_mod._env_limit("besh_pane_lines", 120) == 120


def test_send_keys_normal(recorded):
    worker_mod.send_keys("main", ["ls -l", "Enter"])
    assert recorded[-1] == ("send-keys", "-t", "=besh_worker:main", "ls -l", "Enter")


def test_send_keys_literal(recorded):
    worker_mod.send_keys("main", ['echo "Hello $USER"'], literal=True)
    assert recorded[-1] == (
        "send-keys",
        "-l",
        "-t",
        "=besh_worker:main",
        'echo "Hello $USER"',
    )


def test_send_keys_literal_first(recorded):
    """type_text：文本按字面发，最后一个参数当按键。"""
    worker_mod.send_keys("main", ["Enter", "Enter"], literal_first=True)
    assert recorded[-2][:2] == ("send-keys", "-l")
    assert recorded[-2][-1] == "Enter"
    assert recorded[-1] == ("send-keys", "-t", "=besh_worker:main", "Enter")


def test_send_keys_creates_missing_window(monkeypatch, recorded):
    created = []
    monkeypatch.setattr(worker_mod, "window_exists", lambda *a, **k: False)
    monkeypatch.setattr(worker_mod, "ensure_window", lambda name, wd, s=None: created.append(name))
    worker_mod.send_keys("gpu", ["ls"], workdir="/work")
    assert created == ["gpu"]
    assert recorded[-1] == ("send-keys", "-t", "=besh_worker:gpu", "ls")


def test_capture_strips_trailing_blank_lines(monkeypatch):
    monkeypatch.setattr(worker_mod, "tmux_ok", lambda *a, **k: (True, "$ ls\nfile1\n\n\n"))
    assert worker_mod.capture("main") == "$ ls\nfile1"


def test_capture_returns_empty_on_failure(monkeypatch):
    monkeypatch.setattr(worker_mod, "tmux_ok", lambda *a, **k: (False, "no server"))
    assert worker_mod.capture("main") == ""


def test_list_windows_parses(monkeypatch):
    line = "0\tmain\t1\t/work\tbash\t80x24\t1700000000"
    monkeypatch.setattr(worker_mod, "tmux_ok", lambda *a, **k: (True, line))
    rows = worker_mod.list_windows()
    assert rows[0]["name"] == "main"
    assert rows[0]["active"] is True
    assert rows[0]["size"] == "80x24"


def test_list_windows_empty_when_session_missing(monkeypatch):
    monkeypatch.setattr(worker_mod, "tmux_ok", lambda *a, **k: (False, "can't find session"))
    assert worker_mod.list_windows() == []


@pytest.fixture()
def fake_worker():
    return Worker("w1", Beacon("http://127.0.0.1:1", "s"), "/tmp/besh-w1")


def test_handle_unknown_kind(fake_worker):
    out, code, status = fake_worker.handle("nope", {})
    assert status == "error"
    assert code == 1


def test_handle_capture(fake_worker, monkeypatch):
    monkeypatch.setattr(worker_mod, "capture", lambda *a, **k: "$ hi")
    out, code, status = fake_worker.handle("capture", {"window": "main", "lines": 20})
    assert (out, code, status) == ("$ hi", 0, "done")


def test_handle_keys_error_reported(fake_worker, monkeypatch):
    monkeypatch.setattr(worker_mod, "send_keys", lambda *a, **k: "boom")
    out, code, status = fake_worker.handle("keys", {"window": "main", "keys": ["ls"]})
    assert (out, code, status) == ("boom", 1, "error")


def test_handle_windows_json(fake_worker, monkeypatch):
    monkeypatch.setattr(worker_mod, "list_windows", lambda: [{"name": "main"}])
    out, code, status = fake_worker.handle("windows", {})
    assert '"main"' in out
    assert code == 0


def test_handle_exit(fake_worker):
    out, code, status = fake_worker.handle("exit", {})
    assert fake_worker.stop is True


def test_meta_contains_windows(fake_worker, monkeypatch):
    monkeypatch.setattr(worker_mod, "list_windows", lambda: [{"name": "main", "active": True}])
    meta = fake_worker._meta()
    assert meta["active"] == "main"
    assert meta["windows"]


def test_meta_reports_busy_windows(fake_worker, monkeypatch):
    """忙碌窗口要按窗口名上报，信标才能点亮对应标签。"""
    monkeypatch.setattr(
        worker_mod, "list_windows", lambda session=SESSION_WORKER: [{"name": "main", "active": True}]
    )
    fake_worker._active["c1"] = "main"
    fake_worker._active["c2"] = ""  # 不占窗口的命令（按键、读屏）
    meta = fake_worker._meta()
    assert meta["busy"] == ["main"]
    assert set(meta["running"]) == {"c1", "c2"}


def test_sync_once_builds_rclone(monkeypatch, tmp_path):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "Transferred: 1 / 1", "")

    monkeypatch.setattr(worker_mod.shutil, "which", lambda name: "/usr/bin/rclone")
    monkeypatch.setattr(worker_mod.subprocess, "run", fake_run)
    code, out = worker_mod.sync_once(str(tmp_path), "w1", "2026-01-02")
    assert code == 0
    assert "rclone" in calls[0][0]
    assert "copy" in calls[0]
    assert calls[0][3] == "cf:besh/2026-01-02/w1"


def test_sync_once_without_rclone(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_mod.shutil, "which", lambda name: None)
    code, out = worker_mod.sync_once(str(tmp_path), "w1")
    assert code == 127
    assert "rclone" in out


def test_restore_once_builds_rclone(monkeypatch, tmp_path):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(worker_mod.shutil, "which", lambda name: "/usr/bin/rclone")
    monkeypatch.setattr(worker_mod.subprocess, "run", fake_run)
    code, _ = worker_mod.restore_once(str(tmp_path), "w1", "2026-01-02", "out/a.txt")
    assert code == 0
    assert calls[0][2] == "cf:besh/2026-01-02/w1/out/a.txt"
    assert calls[0][3] == str(tmp_path)


def test_exec_dedup(fake_worker, monkeypatch):
    handled = []
    monkeypatch.setattr(fake_worker, "handle", lambda kind, args: (handled.append(kind) or ("", 0, "done")))
    reported = []
    monkeypatch.setattr(
        fake_worker.beacon, "call", lambda *a, **k: reported.append(k) or {"suc": True}
    )
    fake_worker._exec({"id": "c1", "kind": "capture", "args": {}})
    fake_worker._exec({"id": "c1", "kind": "capture", "args": {}})
    assert handled == ["capture"]
    assert reported[0]["cmd_id"] == "c1"


def test_resolve_window_prefers_active(monkeypatch):
    monkeypatch.setattr(
        worker_mod,
        "list_windows",
        lambda session=SESSION_WORKER: [
            {"name": "gpu", "active": False},
            {"name": "main", "active": True},
        ],
    )
    assert worker_mod.resolve_window("") == "main"
    assert worker_mod.resolve_window("gpu") == "gpu"


def test_resolve_window_fallbacks(monkeypatch):
    monkeypatch.setattr(
        worker_mod, "list_windows", lambda session=SESSION_WORKER: [{"name": "only"}]
    )
    assert worker_mod.resolve_window("") == "only"  # 没有 active 标记时取第一个
    monkeypatch.setattr(worker_mod, "list_windows", lambda session=SESSION_WORKER: [])
    assert worker_mod.resolve_window("") == ""  # 没有窗口时保持空


def test_send_keys_empty_window_targets_active(recorded, monkeypatch):
    """不带 :window 时，按键必须发到 SESSION:WINDOW，而不是裸会话。"""
    monkeypatch.setattr(
        worker_mod,
        "list_windows",
        lambda session=SESSION_WORKER: [{"name": "main", "active": True}],
    )
    worker_mod.send_keys("", ["ls -l", "Enter"])
    assert recorded[-1] == ("send-keys", "-t", "=besh_worker:main", "ls -l", "Enter")


def test_capture_empty_window_targets_active(monkeypatch):
    calls = []

    def fake_tmux_ok(*args, **kwargs):
        calls.append(args)
        return True, "$ "

    monkeypatch.setattr(worker_mod, "tmux_ok", fake_tmux_ok)
    monkeypatch.setattr(
        worker_mod,
        "list_windows",
        lambda session=SESSION_WORKER: [{"name": "main", "active": True}],
    )
    assert worker_mod.capture("") == "$ "
    assert calls[-1][3] == "=besh_worker:main"  # capture-pane ... -t TARGET


def test_pace_idle_after_long_poll_is_immediate(fake_worker, monkeypatch):
    """长轮询确实阻塞过（elapsed 接近 wait）→ 空闲不睡，立刻续上，命令零延迟。"""
    slept = []
    monkeypatch.setattr(worker_mod.time, "sleep", lambda s: slept.append(s))
    fake_worker._pace(0, elapsed=19.8)
    assert slept == []


def test_pace_idle_on_fast_empty_backs_off(fake_worker, monkeypatch):
    """服务端秒回空 → 退避（含随机抖动），避免工人空转打满信标。"""
    slept = []
    monkeypatch.setattr(worker_mod.time, "sleep", lambda s: slept.append(s))
    fake_worker._pace(0, elapsed=0.05)
    assert len(slept) == 1
    assert worker_mod.IDLE_BACKOFF <= slept[0] <= worker_mod.IDLE_BACKOFF * 2


def test_pace_after_executing_throttles(fake_worker, monkeypatch):
    """执行过命令 → 按 interval 节流。"""
    slept = []
    monkeypatch.setattr(worker_mod.time, "sleep", lambda s: slept.append(s))
    fake_worker._pace(2, elapsed=0.1)
    assert slept == [fake_worker.interval]


def test_run_executes_locally(fake_worker, monkeypatch):
    """run 在工人本地完成：打命令 + 等哨兵 + 取输出。"""
    sent = {}

    def fake_send(window, keys, **kwargs):
        sent["line"] = keys[0]
        return ""

    def fake_capture(window, lines=50, escapes=True, **kwargs):
        marker = re.search(r"__BESH_[0-9a-f]+__", sent["line"]).group(0)
        return f"$ {sent['line']}\nran: echo hi\n{marker}0\n$ "

    monkeypatch.setattr(worker_mod, "send_keys", fake_send)
    monkeypatch.setattr(worker_mod, "capture", fake_capture)

    out, code, status = fake_worker._run("echo hi", window="main", timeout=5)
    assert (status, code) == ("done", 0)
    assert "ran: echo hi" in out
    assert "__BESH_" not in out


def test_push_panes_skips_unchanged(fake_worker, monkeypatch):
    """屏幕没变化就不发请求——空闲工人不产生任何写入。"""
    calls = []
    monkeypatch.setattr(worker_mod, "list_windows", lambda session=SESSION_WORKER: [{"name": "main"}])
    monkeypatch.setattr(worker_mod, "capture", lambda *a, **k: "$ idle")
    monkeypatch.setattr(fake_worker.beacon, "call", lambda *a, **k: calls.append(k) or {"suc": True})

    last = {}
    assert fake_worker._push_panes(last) is True   # 第一次有内容 → 上报
    assert fake_worker._push_panes(last) is False  # 内容相同 → 不上报
    assert len(calls) == 1
    assert calls[0]["panes_json"].startswith("z:")  # 压缩负载，减少日志/写盘


def test_push_panes_reports_changes(fake_worker, monkeypatch):
    """屏幕内容变化（比如命令输出）→ 立即上报。"""
    calls = []
    state = {"screen": "$ a"}
    monkeypatch.setattr(worker_mod, "list_windows", lambda session=SESSION_WORKER: [{"name": "main"}])
    monkeypatch.setattr(worker_mod, "capture", lambda *a, **k: state["screen"])
    monkeypatch.setattr(fake_worker.beacon, "call", lambda *a, **k: calls.append(k) or {"suc": True})

    last = {}
    fake_worker._push_panes(last)
    state["screen"] = "$ b"
    assert fake_worker._push_panes(last) is True
    assert len(calls) == 2


def test_push_panes_drops_closed_window(fake_worker, monkeypatch):
    """窗口关掉后，本地摘要也跟着清掉，避免信标里残留旧屏幕。"""
    calls = []
    screens = {"main": "$ a", "gpu": "$ b"}
    monkeypatch.setattr(
        worker_mod,
        "list_windows",
        lambda session=SESSION_WORKER: [{"name": n} for n in screens],
    )
    monkeypatch.setattr(worker_mod, "capture", lambda name, *a, **k: screens.get(name, ""))
    monkeypatch.setattr(fake_worker.beacon, "call", lambda *a, **k: calls.append(k) or {"suc": True})

    last = {}
    fake_worker._push_panes(last)
    assert set(last) == {"main", "gpu"}
    screens.pop("gpu")
    fake_worker._push_panes(last)
    assert set(last) == {"main"}


# ---------------------------------------------------------------- 可靠性：回执与推送


def _quiet_worker(fake_worker, monkeypatch):
    """关掉周期全量推送，让测试只看到变化推送。"""
    monkeypatch.setattr(
        worker_mod, "list_windows", lambda session=SESSION_WORKER: [{"name": "main", "active": True}]
    )
    fake_worker._last_full_push = time.monotonic()


def test_failed_report_is_resent_on_redelivery(fake_worker, monkeypatch):
    """上报失败后，重投的命令只补发回执，不重复执行。"""
    handled, reports, state = [], [], {"down": True}
    monkeypatch.setattr(
        fake_worker, "handle", lambda kind, args: (handled.append(kind) or ("out", 0, "done"))
    )

    def fake_call(func, **kwargs):
        if func == "report":
            reports.append(kwargs)
            if state["down"]:
                raise worker_mod.BeshError("连接不上信标")
        return {"suc": True}

    monkeypatch.setattr(fake_worker.beacon, "call", fake_call)
    cmd = {"id": "c1", "kind": "capture", "args": {}}

    fake_worker._exec(cmd)
    assert handled == ["capture"]
    assert "c1" in fake_worker._unreported

    state["down"] = False
    fake_worker._exec(cmd)  # 信标重投同一条命令
    assert handled == ["capture"]  # 没有重复执行
    assert len(reports) == 2  # 回执补发了
    assert reports[-1]["output"] == "out"
    assert "c1" not in fake_worker._unreported


def test_retry_reports_sweeps_unreported(fake_worker, monkeypatch):
    """信标恢复后，后台线程能把积压的回执一次补发完。"""
    sent = []
    monkeypatch.setattr(
        fake_worker, "handle", lambda kind, args: ("out", 0, "done")
    )
    state = {"down": True}

    def fake_call(func, **kwargs):
        if func == "report":
            if state["down"]:
                raise worker_mod.BeshError("连接不上信标")
            sent.append(kwargs["cmd_id"])
        return {"suc": True}

    monkeypatch.setattr(fake_worker.beacon, "call", fake_call)
    for cid in ("c1", "c2"):
        fake_worker._exec({"id": cid, "kind": "capture", "args": {}})
    assert set(fake_worker._unreported) == {"c1", "c2"}

    state["down"] = False
    fake_worker._retry_reports()
    assert sorted(sent) == ["c1", "c2"]
    assert fake_worker._unreported == set()


def test_push_panes_retries_after_failure(fake_worker, monkeypatch):
    """屏幕推送失败时不能更新摘要，否则同一屏幕永远不再发送。"""
    calls = []
    state = {"down": True}
    _quiet_worker(fake_worker, monkeypatch)
    monkeypatch.setattr(worker_mod, "capture", lambda *a, **k: "$ idle")

    def fake_call(func, **kwargs):
        calls.append(func)
        if state["down"]:
            raise worker_mod.BeshError("连接不上信标")
        return {"suc": True}

    monkeypatch.setattr(fake_worker.beacon, "call", fake_call)
    last = {}

    with pytest.raises(worker_mod.BeshError):
        fake_worker._push_panes(last)
    assert last == {}

    state["down"] = False
    assert fake_worker._push_panes(last) is True  # 同一屏幕仍要重发
    assert len(calls) == 2
    assert set(last) == {"main"}


def test_push_panes_resyncs_unchanged_screen(fake_worker, monkeypatch):
    """工人重启后本地摘要为空，静止窗口也要全量补推一次。"""
    calls = []
    _quiet_worker(fake_worker, monkeypatch)
    monkeypatch.setattr(worker_mod, "capture", lambda *a, **k: "$ idle")
    monkeypatch.setattr(
        fake_worker.beacon, "call", lambda func, **kw: calls.append(func) or {"suc": True}
    )
    fake_worker._last_full_push = 0.0  # 相当于刚重启，从未推送过

    last = {"main": "stale-digest"}  # 摘要与当前屏幕不一致的情况也不影响全量推送
    assert fake_worker._push_panes(last) is True
    assert len(calls) == 1
    assert fake_worker._last_full_push > 0


# ---------------------------------------------------------------- 并发：长命令不阻塞控制通道


def test_keys_not_blocked_by_long_run(fake_worker, monkeypatch):
    """长命令执行期间，按键仍能被领取并执行（远程 C-c 可达）。"""
    _quiet_worker(fake_worker, monkeypatch)
    monkeypatch.setattr(fake_worker.beacon, "call", lambda *a, **k: {"suc": True})
    started, release, order = threading.Event(), threading.Event(), []

    def fake_handle(kind, args):
        if kind == "run":
            started.set()
            release.wait(5)
            order.append("run")
            return "ok", 0, "done"
        order.append(kind)
        return "", 0, "done"

    monkeypatch.setattr(fake_worker, "handle", fake_handle)
    try:
        fake_worker._dispatch(
            {"id": "r1", "kind": "run", "args": {"window": "", "command": "sleep 60", "timeout": 60}}
        )
        assert started.wait(5)
        fake_worker._dispatch({"id": "k1", "kind": "keys", "args": {"window": "", "keys": ["C-c"]}})
        deadline = time.monotonic() + 5
        while "keys" not in order and time.monotonic() < deadline:
            time.sleep(0.02)
        assert order == ["keys"]
    finally:
        release.set()
        fake_worker._executor.shutdown(wait=True)
        fake_worker._control_executor.shutdown(wait=True)
    assert order == ["keys", "run"]


def test_runs_on_same_window_are_serial(fake_worker, monkeypatch):
    """同一窗口的命令串行执行，不并发。"""
    _quiet_worker(fake_worker, monkeypatch)
    monkeypatch.setattr(fake_worker.beacon, "call", lambda *a, **k: {"suc": True})
    lock = threading.Lock()
    order, active, peak = [], {"now": 0}, {"max": 0}

    def fake_handle(kind, args):
        with lock:
            active["now"] += 1
            peak["max"] = max(peak["max"], active["now"])
        order.append(args.get("command"))
        time.sleep(0.05)
        with lock:
            active["now"] -= 1
        return "", 0, "done"

    monkeypatch.setattr(fake_worker, "handle", fake_handle)
    try:
        for i in range(3):
            fake_worker._dispatch(
                {"id": f"r{i}", "kind": "run", "args": {"window": "main", "command": f"c{i}"}}
            )
        deadline = time.monotonic() + 5
        while len(order) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        fake_worker._executor.shutdown(wait=True)
        fake_worker._control_executor.shutdown(wait=True)
    assert order == ["c0", "c1", "c2"]
    assert peak["max"] == 1
