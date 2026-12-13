# SPDX-FileCopyrightText: 2026-present cqian-cs <cqian.cs@qq.com>
#
# SPDX-License-Identifier: MIT
"""信标侧状态存储：命令队列、线程安全的领取、屏幕缓存。"""

import time

import pytest

from besh import store as store_mod
from besh.store import Store


@pytest.fixture()
def st(tmp_path):
    # 状态全在内存，dbs 不再使用（传 None 也能工作）
    return Store(None)


def test_queue_roundtrip(st):
    cmd = st.add("w1", "capture", {"window": "main"})
    assert st.pending_count("w1") == 1
    taken = st.claim("w1")
    assert [c["id"] for c in taken] == [cmd["id"]]
    assert st.pending_count("w1") == 0
    # 落库状态
    assert st.get_cmd(cmd["id"])["status"] == "sent"
    st.finish(cmd["id"], "hello", 0)
    row = st.get_cmd(cmd["id"])
    assert row["status"] == "done"
    assert row["output"] == "hello"


def test_claim_is_fifo_and_limited(st):
    ids = [st.add("w1", "capture", {"i": i})["id"] for i in range(5)]
    taken = st.claim("w1", limit=3)
    assert [c["id"] for c in taken] == ids[:3]
    assert st.pending_count("w1") == 2


def test_queues_are_per_worker(st):
    st.add("w1", "capture", {})
    st.add("w2", "capture", {})
    assert len(st.claim("w1")) == 1
    assert st.pending_count("w2") == 1


def test_requeue_stale(st):
    cmd = st.add("w1", "keys", {"keys": ["ls"]})
    st.claim("w1")
    # 伪造"很久以前投递"
    st._sent[cmd["id"]] = time.time() - st.lims.lease_seconds - 1
    assert st.requeue_stale() == 1
    again = st.claim("w1")
    assert [c["id"] for c in again] == [cmd["id"]]


def test_requeue_ignores_fresh(st):
    st.add("w1", "keys", {})
    st.claim("w1")
    assert st.requeue_stale() == 0


def test_state_is_memory_only(tmp_path):
    """信标状态零落盘：跑一堆操作后目录里不该有任何文件。"""
    st = Store(None)
    for i in range(50):
        cmd = st.add("w1", "run", {"command": f"echo {i}"})
        st.claim("w1")
        st.finish(cmd["id"], "x" * 1000, 0)
        st.put_panes("w1", {"main": "screen"})
    st.touch("w1", {"host": "h", "windows": [{"name": "main", "active": True}]})
    st.prune()

    # 内存里有数据，但磁盘上一片空白
    assert st.get_cmd(cmd["id"])["status"] == "done"
    assert list(tmp_path.iterdir()) == []


def test_cmd_count_is_capped():
    """命令记录有上限，超出淘汰最老的已完成项，内存不会越滚越大。"""
    st = Store(None, store_mod.Limits(max_cmds=200))
    for i in range(st.lims.max_cmds + 50):
        cmd = st.add("w1", "run", {"command": f"echo {i}"})
        st.claim("w1")
        st.finish(cmd["id"], "ok", 0)
    assert len(st._cmds) <= st.lims.max_cmds


def test_cmd_output_is_truncated():
    st = Store(None)
    cmd = st.add("w1", "run", {})
    st.claim("w1")
    st.finish(cmd["id"], "x" * (st.lims.cmd_output_limit * 4), 0)
    assert len(st.get_cmd(cmd["id"])["output"]) == st.lims.cmd_output_limit


def test_panes_keep_only_tail():
    """屏幕缓存只留末尾若干行，避免长输出撑爆内存。"""
    st = Store(None)
    screen = "\n".join(f"line {i}" for i in range(500))
    st.put_panes("w1", {"main": screen})
    content = st.get_pane("w1", "main")["content"]
    assert len(content.splitlines()) == st.lims.pane_lines_max
    assert content.splitlines()[-1] == "line 499"


def test_cancel_pending(st):
    st.add("w1", "capture", {})
    st.add("w1", "capture", {})
    assert st.cancel_pending("w1") == 2
    assert st.pending_count("w1") == 0


def test_clear_pending_covers_queue_and_sent(st):
    """清空在途：排队中的与已投递未回执的都算，且不会再被重新投递。"""
    queued = st.add("w1", "keys", {})
    sent = st.add("w1", "run", {"command": "ls"})
    st.add("w2", "keys", {})
    st.claim("w1")  # w1 的两条变成 sent
    assert st.pending_count("w1") == 0

    ret = st.clear_pending("w1")
    assert ret["cleared"] == 2
    assert ret["sent"] == 2
    assert ret["pending"] == 0
    assert st.get_cmd(queued["id"])["status"] == "cancel"
    assert st.get_cmd(sent["id"])["status"] == "cancel"
    # 已从 _sent 里摘掉，不会再被当成"超时未回执"重排队
    assert sent["id"] not in st._sent
    assert st.requeue_stale() == 0
    assert st.pending_count("w1") == 0
    # 别的工人不受影响
    assert st.pending_count("w2") == 1


def test_clear_pending_all_workers(st):
    st.add("w1", "keys", {})
    st.add("w2", "keys", {})
    ret = st.clear_pending()
    assert ret["cleared"] == 2
    assert ret["pending"] == 2
    assert st.pending_count("w1") == 0
    assert st.pending_count("w2") == 0


def test_clear_pending_keeps_history_and_late_report(st):
    """清空不动已完成的历史；被取消的命令收到迟到回执也只补输出。"""
    done = st.add("w1", "run", {"command": "echo hi"})
    st.claim("w1")
    st.finish(done["id"], "hi", 0)
    live = st.add("w1", "run", {"command": "sleep 99"})
    st.claim("w1")

    st.clear_pending("w1")
    assert st.get_cmd(done["id"])["status"] == "done"

    st.finish(live["id"], "woke up", 0)
    row = st.get_cmd(live["id"])
    assert row["status"] == "cancel"
    assert row["output"] == "woke up"


def test_worker_touch_and_online(st):
    st.touch("w1", {"host": "h", "cwd": "/w", "windows": [{"name": "main"}]})
    row = st.get_worker("w1")
    assert row["online"] is True
    assert row["host"] == "h"
    assert row["windows"] == [{"name": "main"}]
    st.set_offline("w1")
    assert st.get_worker("w1")["online"] is False


def test_touch_stores_busy_windows(st):
    """工人上报的忙碌窗口要入库，Web 才能显示哪个窗口在跑命令。"""
    st.touch("w1", {"windows": [{"name": "main"}], "busy": ["main", "gpu"]})
    assert st.get_worker("w1")["busy"] == ["main", "gpu"]
    st.touch("w1", {"busy": []})
    assert st.get_worker("w1")["busy"] == []


def test_list_workers_sorted_online_first(st):
    st.touch("b", {"host": "hb"})
    st.touch("a", {"host": "ha"})
    st.set_offline("a")
    rows = st.list_workers()
    assert rows[0]["worker"] == "b"
    assert rows[1]["online"] is False


def test_flag(st):
    st.set_flag("w1", kill=True)
    assert st.get_flag("w1", "kill") == 1
    assert st.get_flag("w2", "kill") is None


def test_panes_cache(st):
    assert st.put_panes("w1", {"main": "$ ls", "gpu": "$ "}) == 2
    pane = st.get_pane("w1", "main")
    assert pane["content"] == "$ ls"
    assert set(st.get_panes("w1")) == {"main", "gpu"}
    assert st.get_panes("w2") == {}


def test_history_filter_and_order(st):
    st.add("w1", "keys", {})
    st.add("w2", "keys", {})
    rows = st.history("w1")
    assert len(rows) == 1
    assert rows[0]["worker"] == "w1"
    assert len(st.history()) == 2


def test_prune_keeps_recent(st):
    cmd = st.add("w1", "keys", {})
    st.finish(cmd["id"], "x", 0)
    st.prune()
    assert st.get_cmd(cmd["id"]) is not None


def test_prune_panes_drops_closed_windows(st):
    st.put_panes("w1", {"main": "$ a", "gpu": "$ b"})
    st.put_panes("w2", {"main": "$ c"})
    dropped = st.prune_panes("w1", ["main"])
    assert dropped == 1
    assert set(st.get_panes("w1")) == {"main"}
    assert set(st.get_panes("w2")) == {"main"}  # 别的工人不受影响


def test_pending_capacity_and_unknown_worker_survive_prune():
    st = Store(None, store_mod.Limits(max_cmds=3))
    for _ in range(3):
        st.add("not-registered", "keys", {})
    st.prune()
    assert st.pending_count("not-registered") == 3
    with pytest.raises(Exception, match="容量"):
        st.add("another", "keys", {})


def test_per_worker_capacity():
    st = Store(None, store_mod.Limits(max_pending_per_worker=2))
    st.add("w1", "keys")
    st.add("w1", "keys")
    with pytest.raises(Exception, match="容量"):
        st.add("w1", "keys")
    assert st.add("w2", "keys")


def test_expired_pending_has_terminal_status():
    st = Store()
    cmd = st.add("unknown", "keys")
    st._queues["unknown"][0]["created_at"] = "2000-01-01T00:00:00"
    st.prune()
    assert st.pending_count("unknown") == 0
    assert st.get_cmd(cmd["id"])["status"] == "expired"


def test_finish_removes_stale_redelivery():
    st = Store()
    cmd = st.add("w1", "keys")
    st.claim("w1")
    st._sent[cmd["id"]] = 0
    st.requeue_stale()
    st.finish(cmd["id"], "ok")
    assert st.claim("w1") == []


def test_renew_prevents_redelivery():
    st = Store()
    cmd = st.add("w1", "run")
    st.claim("w1")
    st._sent[cmd["id"]] = 0
    st.renew("other", [cmd["id"]])
    assert st._sent[cmd["id"]] == 0
    st.renew("w1", [cmd["id"]])
    assert st.requeue_stale() == 0


def test_kill_is_scoped_to_instance():
    st = Store()
    st.touch("w1", {"instance": "old"})
    st.set_flag("w1", kill=True)
    st.touch("w1", {"instance": "old"})
    assert st.get_flag("w1", "kill")
    st.touch("w1", {"instance": "new"})
    assert not st.get_flag("w1", "kill")


def test_pane_bytes_and_windows_are_bounded():
    st = Store()
    st.put_panes("w1", {f"w{i}": "中" * 100000 for i in range(20)})
    panes = st.get_panes("w1")
    assert len(panes) <= st.lims.panes_per_worker
    assert all(len(p["content"].encode()) <= st.lims.pane_bytes_max for p in panes.values())


def _pane_total(st):
    return sum(len(p["content"].encode("utf-8")) for b in st._panes.values() for p in b.values())


def test_pane_bytes_are_bounded_per_worker():
    """单工人的屏幕缓存有总字节上限，不是只按窗口数限制。"""
    st = Store(None, store_mod.Limits(worker_pane_bytes=2000))
    for i in range(6):
        st.put_panes("w1", {f"w{i}": "y" * 900})
    assert _pane_total(st) <= 2000


def test_pane_bytes_are_bounded_across_workers():
    """全部工人的屏幕缓存合计有上限，超限时先丢最老的工人。"""
    st = Store(None, store_mod.Limits(total_pane_bytes=4096))
    for i in range(8):
        st.put_panes(f"w{i}", {"main": "x" * 1000})
    assert _pane_total(st) <= 4096
    assert st.get_panes("w7")  # 最新推送的工人保留
    assert not st.get_panes("w0")  # 最老的先丢


def test_limits_come_from_env(monkeypatch):
    """上限可以写在 .env 或环境变量里，不用改代码。"""
    monkeypatch.setenv("besh_max_cmds", "7")
    monkeypatch.setenv("besh_total_pane_bytes", "4096")
    st = Store()
    assert st.lims.max_cmds == 7
    assert st.lims.total_pane_bytes == 4096
    assert st.lims.max_workers == 200  # 没设置就用默认值


def test_bad_env_value_falls_back_to_base(monkeypatch):
    """非法值和非正数都退回基准值，不能把上限设成 0。"""
    monkeypatch.setenv("besh_max_cmds", "不是数字")
    monkeypatch.setenv("besh_max_workers", "-5")
    base = store_mod.Limits()
    lims = store_mod.Limits.from_env(base=base)
    assert lims.max_cmds == base.max_cmds == 1000
    assert lims.max_workers == base.max_workers == 200


def test_command_args_are_bounded():
    with pytest.raises(Exception, match="64KB"):
        Store().add("w1", "keys", {"text": "x" * 100000})


# ---------------------------------------------------------------- 按内存自动推导


def test_limits_scale_with_memory():
    """机器内存越大，允许存的东西越多；4GB 不能等价于 128MB。"""
    small = store_mod.Limits.for_machine(128 * 1024 * 1024)
    big = store_mod.Limits.for_machine(4 * 1024 ** 3)
    assert small.max_cmds >= store_mod.MIN_CMDS
    assert small.total_pane_bytes <= 16 * 1024 * 1024  # 128MB 容器：屏幕缓存很小
    assert big.max_cmds > small.max_cmds
    assert big.total_pane_bytes > small.total_pane_bytes
    assert big.memory_bytes == 4 * 1024 ** 3


def test_limits_have_ceiling():
    """内存再大也不能无上限：条数和屏幕缓存都有封顶。"""
    huge = store_mod.Limits.for_machine(1024 ** 4)
    assert huge.max_cmds == store_mod.MAX_CMDS_CAP
    assert huge.total_pane_bytes == store_mod.MAX_PANE_BYTES_CAP


def test_unknown_memory_falls_back_to_defaults(monkeypatch):
    monkeypatch.setattr(store_mod, "usable_memory_bytes", lambda: 0)
    lims = store_mod.Limits.for_machine()
    assert lims.max_cmds == 1000
    assert lims.total_pane_bytes == 8 * 1024 * 1024
    assert lims.memory_bytes == 0


def test_cgroup_limit_wins_over_free_memory(monkeypatch):
    """容器只给 256MB 时，即使宿主机还有 8GB 也按 256MB 算。"""
    monkeypatch.setattr(store_mod, "_system_memory", lambda: (8 * 1024 ** 3, 8 * 1024 ** 3))
    monkeypatch.setattr(store_mod, "_cgroup_limit", lambda: 256 * 1024 ** 2)
    store_mod.usable_memory_bytes.cache_clear()
    try:
        assert store_mod.usable_memory_bytes() == 256 * 1024 ** 2
        lims = store_mod.Limits.for_machine()
        assert lims.memory_bytes == 256 * 1024 ** 2
        assert lims.max_cmds < 1000
        assert lims.total_pane_bytes < 32 * 1024 * 1024
    finally:
        store_mod.usable_memory_bytes.cache_clear()


def test_env_beats_machine_budget(monkeypatch):
    """单个字段仍可用环境变量压过自动推导。"""
    monkeypatch.setattr(store_mod, "usable_memory_bytes", lambda: 64 * 1024 ** 3)
    monkeypatch.setenv("besh_max_cmds", "42")
    lims = store_mod.Limits.from_env()
    assert lims.max_cmds == 42
    assert lims.memory_bytes == 64 * 1024 ** 3


def test_manual_memory_budget(monkeypatch):
    """探测不准时可以用 besh_memory_bytes 手工指定预算。"""
    monkeypatch.setattr(store_mod, "usable_memory_bytes", lambda: 8 * 1024 ** 3)
    monkeypatch.setenv("besh_memory_bytes", str(2 * 1024 ** 3))
    lims = store_mod.Limits.from_env()
    assert lims.memory_bytes == 2 * 1024 ** 3
    assert lims.total_pane_bytes == int(2 * 1024 ** 3 * store_mod.MEMORY_FRACTION * store_mod.PANES_BUDGET_FRACTION)
