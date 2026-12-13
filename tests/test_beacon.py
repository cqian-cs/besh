# SPDX-FileCopyrightText: 2026-present cqian-cs <cqian.cs@qq.com>
#
# SPDX-License-Identifier: MIT
"""信标 API：在进程内跑一个假工人，验证命令下发与屏幕回读。"""

import asyncio
import json
import os
import pathlib

import pytest
import sqless

import besh.beacon as B
from besh.util import DEFAULT_PORT
from tests.fake_worker import FakeShell


@pytest.fixture(autouse=True)
def isolate_besh_env():
    """serve() 会把 .env 载入 os.environ，测完要擦干净，否则会污染别的测试。"""
    saved = {k: v for k, v in os.environ.items() if k.lower().startswith("besh_")}

    def _clear():
        for key in [k for k in os.environ if k.lower().startswith("besh_")]:
            os.environ.pop(key, None)

    _clear()
    try:
        yield
    finally:
        _clear()
        os.environ.update(saved)


class FakeRemote:
    """进程内的假工人：长轮询 + 执行 + 回报。"""

    def __init__(self, worker: str = "w1"):
        self.worker = worker
        self.shell = FakeShell()
        self.task = None
        self.killed = False

    async def loop(self):
        while True:
            ret = await B.poll(self.worker, json.dumps(self.shell.meta()), 2)
            if ret.get("kill"):
                self.killed = True
                return
            for cmd in ret.get("data") or []:
                output, code, status = self.shell.handle(cmd)
                B.report(cmd["id"], output, code, status)


@pytest.fixture()
def bound(tmp_path):
    dbs = sqless.DBS(str(tmp_path / "db"))
    B.STATE.update({"cfg": {}, "dbs": dbs, "store": None, "app": ""})
    B._WAKE.clear()
    B._RESULT.clear()
    B._REQUEUE_AT.clear()
    B._TOUCH_AT.clear()
    B._TOUCH_META.clear()
    B._PRUNE_AT = 0.0
    B.bind({"path_base_db": str(tmp_path / "db")}, dbs)
    return dbs


@pytest.mark.asyncio
async def test_send_keys_then_capture(bound):
    remote = FakeRemote()
    task = asyncio.create_task(remote.loop())
    try:
        ret = await B.send_keys("w1", json.dumps(["echo hi", "Enter"]), window="main")
        assert ret["suc"] is True
        cap = await B.capture_pane("w1", "main", lines=50, escapes=False, refresh=True)
        assert cap["suc"] is True
        assert "echo hi" in cap["content"]
        assert cap["live"] is True
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_run_returns_output_and_exit_code(bound):
    remote = FakeRemote()
    task = asyncio.create_task(remote.loop())
    try:
        ret = await B.run("w1", "uname -a", window="main", timeout=10)
        assert ret["suc"] is True, ret
        assert ret["exit_code"] == 0
        assert "ran: uname -a" in ret["output"]
        # 哨兵与提示符都不能留在输出里
        assert "__BESH_" not in ret["output"]
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_type_text(bound):
    remote = FakeRemote()
    task = asyncio.create_task(remote.loop())
    try:
        await B.type_text("w1", "hello world", window="main")
        cap = await B.capture_pane("w1", "main", refresh=True)
        assert "hello world" in cap["content"]
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_windows_and_new_window(bound):
    remote = FakeRemote()
    task = asyncio.create_task(remote.loop())
    try:
        ret = await B.list_windows("w1", refresh=True, timeout=5)
        assert ret["live"] is True
        assert [w["name"] for w in ret["data"]] == ["main"]

        await B.new_window("w1", "gpu")
        ret = await B.list_windows("w1", refresh=True, timeout=5)
        assert "gpu" in [w["name"] for w in ret["data"]]

        await B.kill_window("w1", "gpu")
        ret = await B.list_windows("w1", refresh=True, timeout=5)
        assert "gpu" not in [w["name"] for w in ret["data"]]
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_panes_cache_and_offline_fallback(bound):
    B.panes("w1", json.dumps({"main": "$ cached"}))
    ret = await B.capture_pane("w1", "main", refresh=False)
    assert ret["content"] == "$ cached"
    assert ret["live"] is False


@pytest.mark.asyncio
async def test_list_workers_online(bound):
    remote = FakeRemote()
    task = asyncio.create_task(remote.loop())
    try:
        await asyncio.sleep(0.3)
        ret = B.list_workers()
        assert ret["data"][0]["worker"] == "w1"
        assert ret["data"][0]["online"] is True
        assert ret["data"][0]["windows"] == ["main"]
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_kill_worker_flag(bound):
    remote = FakeRemote()
    task = asyncio.create_task(remote.loop())
    try:
        await asyncio.sleep(0.2)
        B.kill_worker("w1")
        await asyncio.wait_for(task, timeout=5)
        assert remote.killed is True
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_capture_timeout_falls_back(bound):
    # 没有工人时不应该抛异常，而是给出 suc=False
    ret = await B.capture_pane("nobody", "main", refresh=True)
    assert ret["suc"] is False
    assert "没有响应" in ret["msg"]


def test_extract_run():
    content = "\n".join(
        [
            "$ ls",
            "file1",
            '$ echo hi; echo "__BESH_ab12__$?"',
            "hi",
            "__BESH_ab12__0",
            "$ ",
        ]
    )
    code, body = B._extract_run(content, "__BESH_ab12__")
    assert code == 0
    assert body == "hi"


def test_pane_idle_detects_prompt():
    assert B._pane_idle("$ ls\nfile1\n$ ") is True
    assert B._pane_idle("data %") is True
    assert B._pane_idle("PS C:\\Users> ") is True
    assert B._pane_idle("$ python train.py") is False
    assert B._pane_idle("running...") is False
    assert B._pane_idle("") is False
    assert B._pane_idle("\n\n") is False


@pytest.mark.asyncio
async def test_wait_idle_returns_when_prompt_back(bound):
    remote = FakeRemote()
    task = asyncio.create_task(remote.loop())
    try:
        await B.type_text("w1", "hello world", window="main")
        ret = await B.wait_idle("w1", "main", timeout=15)
        assert ret["suc"] is True, ret
        assert "ran: hello world" in ret["content"]
        assert ret["content"].splitlines()[-1].strip() == "$"
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_wait_idle_no_worker_fails(bound):
    ret = await B.wait_idle("nobody", "main", timeout=3)
    assert ret["suc"] is False


def test_extract_run_nonzero_and_multiline():
    content = "\n".join(
        [
            '$ make; echo "__BESH_ff__$?"',
            "line1",
            "line2",
            "__BESH_ff__2",
        ]
    )
    code, body = B._extract_run(content, "__BESH_ff__")
    assert code == 2
    assert body == "line1\nline2"


def test_extract_run_missing_marker():
    code, body = B._extract_run("$ ls\nfile\n$ ", "__BESH_none__")
    assert code is None
    assert body == ""


def test_hello(bound):
    ret = B.hello()
    assert ret["suc"] is True
    assert ret["name"] == "besh beacon"


def test_parse_keys():
    assert B._parse_keys('["ls -l", "Enter"]') == ["ls -l", "Enter"]
    assert B._parse_keys("ls -l") == ["ls -l"]
    assert B._parse_keys("") == []





# ---------------- 配置集中在 .env（入口程序里不写字面量） ----------------

def test_make_cfg_explicit_args_win(tmp_path, monkeypatch):
    """显式传入的 host/port 优先于环境变量（给旧入口程序和测试用）。"""
    monkeypatch.setenv("besh_host", "10.0.0.1")
    monkeypatch.setenv("besh_port", "19090")
    cfg = B.make_cfg(tmp_path / "besh_beacon.py", host="127.0.0.1", port=18080)
    assert cfg["host"] == "127.0.0.1"
    assert cfg["port"] == 18080


def test_make_cfg_env_fallback(tmp_path, monkeypatch):
    """没传参数时用 besh_host / besh_port，再不行用默认值。"""
    monkeypatch.delenv("besh_host", raising=False)
    monkeypatch.delenv("besh_port", raising=False)
    cfg = B.make_cfg(tmp_path / "besh_beacon.py")
    assert cfg["host"] == "0.0.0.0"
    assert cfg["port"] == DEFAULT_PORT
    monkeypatch.setenv("besh_host", "10.0.0.1")
    monkeypatch.setenv("besh_port", "19090")
    cfg = B.make_cfg(tmp_path / "besh_beacon.py")
    assert cfg["host"] == "10.0.0.1"
    assert cfg["port"] == 19090


def test_write_app_has_no_cfg_literals(tmp_path, monkeypatch):
    """生成的入口程序里没有 CFG_HOST/CFG_PORT，配置只在 .env。"""
    from besh import serve as S

    monkeypatch.delenv("besh_host", raising=False)
    monkeypatch.delenv("besh_port", raising=False)
    path, created = S.write_app(str(tmp_path))
    assert created is True
    text = pathlib.Path(path).read_text(encoding="utf-8")
    assert "CFG_HOST" not in text
    assert "CFG_PORT" not in text
    assert "beacon.make_cfg(__file__)" in text
    assert S.read_legacy_cfg(path) is None

    # 文件已存在时不再生成（保护用户追加的函数）
    pathlib.Path(path).write_text(text + "\n# 我自己的改动\n", encoding="utf-8")
    _, created2 = S.write_app(str(tmp_path))
    assert created2 is False
    assert "我自己的改动" in pathlib.Path(path).read_text(encoding="utf-8")


def test_ensure_env_appends_missing_key(tmp_path, monkeypatch):
    """.env 已存在但缺 besh_secret 时追加，不覆盖用户写的内容。"""
    from besh import serve as S

    monkeypatch.delenv("besh_secret", raising=False)
    env = pathlib.Path(str(tmp_path)) / ".env"
    env.write_text("# 用户自己的注释\nbesh_url=http://x:1?secret=y\n", encoding="utf-8")
    value = S.ensure_env(str(tmp_path), host="0.0.0.0", port=12242)
    assert value
    text = env.read_text(encoding="utf-8")
    assert "# 用户自己的注释" in text  # 原内容保留
    assert "besh_url=http://x:1?secret=y" in text
    assert "besh_secret=" + value in text
    assert "besh_host=0.0.0.0" in text
    assert "besh_port=12242" in text


def test_beacon_secret_only_when_given(monkeypatch):
    """全局 --secret 不再把环境变量塞成默认值，否则 .env 会被它盖掉。"""
    from besh.cli import build_parser

    monkeypatch.setenv("besh_secret", "from-shell")
    assert build_parser().parse_args(["beacon"]).secret is None
    assert build_parser().parse_args(["beacon", "--secret", "typed"]).secret == "typed"


def test_worker_accepts_url_positional():
    """besh worker ID URL：地址直接写在命令行，不依赖环境变量。"""
    from besh.cli import build_parser

    args = build_parser().parse_args(["worker", "w1", "http://1.2.3.4:12242?secret=abc"])
    assert args.worker_id == "w1"
    assert args.beacon_url == "http://1.2.3.4:12242?secret=abc"
    args2 = build_parser().parse_args(["worker", "w1"])
    assert args2.beacon_url is None


def test_ensure_env_writes_host_port_and_secret(tmp_path, monkeypatch):
    """首次运行生成 .env：地址、端口、密钥、两项内存上限都在。"""
    from besh import serve as S

    monkeypatch.delenv("besh_secret", raising=False)
    monkeypatch.delenv("besh_max_cmds", raising=False)
    monkeypatch.delenv("besh_total_pane_bytes", raising=False)
    value = S.ensure_env(str(tmp_path), host="0.0.0.0", port=12242)
    assert value  # 返回的是密钥
    text = (pathlib.Path(str(tmp_path)) / ".env").read_text(encoding="utf-8")
    assert "besh_host=0.0.0.0" in text
    assert "besh_port=12242" in text
    assert "besh_secret=" + value in text

    # 算出来的两项上限也写进来了，值是正整数
    env = dict(
        line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#")
    )
    assert int(env["besh_max_cmds"]) >= 500
    assert int(env["besh_total_pane_bytes"]) >= 8 * 1024 * 1024
    # 不写任何给遥控器 / 工人用的键
    assert "besh_url" not in text


def test_ensure_env_updates_values_in_place(tmp_path, monkeypatch):
    """--host/--port 更新 .env 里已有的行，其它内容不破坏。"""
    from besh import serve as S

    monkeypatch.delenv("besh_secret", raising=False)
    S.ensure_env(str(tmp_path), host="0.0.0.0", port=12242)
    S.ensure_env(str(tmp_path), host="127.0.0.1", port=19090)
    text = (pathlib.Path(str(tmp_path)) / ".env").read_text(encoding="utf-8")
    assert "besh_host=127.0.0.1" in text
    assert "besh_port=19090" in text
    assert text.count("besh_host=") == 1  # 原地替换，没有追加第二行
    assert text.count("besh_port=") == 1
    assert text.count("besh_max_cmds=") == 1
    assert text.count("besh_total_pane_bytes=") == 1


def test_ensure_env_keeps_hand_edited_limits(tmp_path, monkeypatch):
    """手动改过的上限不会被下一次推导盖掉。"""
    from besh import serve as S

    monkeypatch.delenv("besh_secret", raising=False)
    S.ensure_env(str(tmp_path))
    env = pathlib.Path(str(tmp_path)) / ".env"
    lines = [
        "besh_max_cmds=777" if line.startswith("besh_max_cmds=") else line
        for line in env.read_text(encoding="utf-8").splitlines()
    ]
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")

    S.ensure_env(str(tmp_path))
    assert "besh_max_cmds=777" in env.read_text(encoding="utf-8")


def test_ensure_env_drops_legacy_worker_lines(tmp_path, monkeypatch):
    """旧 .env 里给遥控器/工人的示例注释被清掉，换成真实上限值。"""
    from besh import serve as S

    monkeypatch.delenv("besh_secret", raising=False)
    env = pathlib.Path(str(tmp_path)) / ".env"
    env.write_text(
        "# besh 信标环境变量\n"
        "besh_host=0.0.0.0\n"
        "besh_port=12242\n"
        "besh_secret=keep-me\n"
        "\n"
        "# 内存上限可按需覆盖（不写就用默认值，全部键名见 README「信标的内存上限」）：\n"
        "# besh_max_cmds=2000\n"
        "# besh_total_pane_bytes=16777216\n"
        "\n"
        "# 遥控器 / 工人也可以在这个目录放 .env，用下面这行指定信标地址：\n"
        "# besh_url=http://HOST:12242?secret=...\n",
        encoding="utf-8",
    )
    value = S.ensure_env(str(tmp_path))
    assert value == "keep-me"
    text = env.read_text(encoding="utf-8")
    assert "# besh_url" not in text
    assert "# besh_max_cmds=2000" not in text
    assert "# besh_total_pane_bytes=16777216" not in text
    assert text.count("besh_max_cmds=") == 1
    assert text.count("besh_total_pane_bytes=") == 1


def test_ensure_env_respects_cli_secret(tmp_path, monkeypatch):
    """命令行给的密钥写进 .env，并覆盖旧值。"""
    from besh import serve as S

    monkeypatch.delenv("besh_secret", raising=False)
    S.ensure_env(str(tmp_path), secret="old-secret")
    value = S.ensure_env(str(tmp_path), secret="new-secret")
    assert value == "new-secret"
    text = (pathlib.Path(str(tmp_path)) / ".env").read_text(encoding="utf-8")
    assert "besh_secret=new-secret" in text
    assert "old-secret" not in text


def test_legacy_app_cfg_is_migrated_to_env(tmp_path, monkeypatch):
    """旧入口程序的 CFG_HOST/CFG_PORT 被搬进 .env，文件里不再保留。"""
    from besh import serve as S

    monkeypatch.delenv("besh_host", raising=False)
    monkeypatch.delenv("besh_port", raising=False)
    monkeypatch.delenv("besh_secret", raising=False)
    app = pathlib.Path(str(tmp_path)) / "besh_beacon.py"
    app.write_text(
        'import besh.beacon as beacon\n'
        "\n"
        "# ============ 配置（直接改这里，改完重启生效） ============\n"
        'CFG_HOST = "127.0.0.1"   # 监听地址\n'
        "CFG_PORT = 18080     # 监听端口\n"
        "# =========================================================\n"
        "\n"
        "cfg = beacon.make_cfg(__file__, host=CFG_HOST, port=CFG_PORT)\n",
        encoding="utf-8",
    )
    assert S.read_legacy_cfg(str(app)) == ("127.0.0.1", 18080)

    S.serve(base_dir=str(tmp_path), no_run=True)

    text = app.read_text(encoding="utf-8")
    assert "CFG_HOST" not in text
    assert "CFG_PORT" not in text
    assert "beacon.make_cfg(__file__)" in text
    env = (pathlib.Path(str(tmp_path)) / ".env").read_text(encoding="utf-8")
    assert "besh_host=127.0.0.1" in env
    assert "besh_port=18080" in env
    # 旧文件留了备份
    backups = list(pathlib.Path(str(tmp_path)).glob("besh_beacon_bk-*.py"))
    assert len(backups) == 1


def test_serve_cli_port_lands_in_env(tmp_path, monkeypatch):
    """besh beacon --port 19090 把端口写进 .env，入口程序保持干净。"""
    from besh import serve as S

    monkeypatch.delenv("besh_host", raising=False)
    monkeypatch.delenv("besh_port", raising=False)
    monkeypatch.delenv("besh_secret", raising=False)
    S.serve(base_dir=str(tmp_path), port=19090, no_run=True)
    env = (pathlib.Path(str(tmp_path)) / ".env").read_text(encoding="utf-8")
    assert "besh_port=19090" in env
    assert "CFG_PORT" not in (pathlib.Path(str(tmp_path)) / "besh_beacon.py").read_text(
        encoding="utf-8"
    )


def test_serve_passes_resolved_host_port_to_child(tmp_path, monkeypatch):
    """环境里留着旧端口时，子进程拿到的必须是本次算好的值。

    回归：load_env 不覆盖已存在的环境变量，父进程继承的 besh_port 会盖掉
    刚写进 .env 的新端口，导致改了端口却仍监听旧端口。
    """
    from besh import serve as S

    monkeypatch.delenv("besh_secret", raising=False)
    monkeypatch.setenv("besh_host", "10.0.0.1")
    monkeypatch.setenv("besh_port", "12242")
    seen = {}
    monkeypatch.setattr(
        S.subprocess, "call", lambda cmd, cwd=None, env=None: seen.update(env or {}) or 0
    )
    assert S.serve(base_dir=str(tmp_path), port=19090) == 0
    assert seen["besh_port"] == "19090"
    assert seen["besh_host"] == "10.0.0.1"
    assert seen["besh_secret"]


def test_env_file_wins_over_ambient_env(tmp_path, monkeypatch):
    """.env 里写了值就以文件为准，shell 里残留的旧值不生效。"""
    from besh import serve as S

    monkeypatch.delenv("besh_secret", raising=False)
    S.ensure_env(str(tmp_path), host="127.0.0.1", port=18080, secret="from-file")
    monkeypatch.setenv("besh_host", "10.0.0.1")
    monkeypatch.setenv("besh_port", "19090")
    monkeypatch.setenv("besh_secret", "from-shell")

    cfg = B.make_cfg(tmp_path / "besh_beacon.py")
    assert cfg["host"] == "127.0.0.1"
    assert cfg["port"] == 18080
    assert cfg["secret"] == "from-file"

    seen = {}
    monkeypatch.setattr(
        S.subprocess, "call", lambda cmd, cwd=None, env=None: seen.update(env or {}) or 0
    )
    S.serve(base_dir=str(tmp_path))
    assert seen["besh_port"] == "18080"
    assert seen["besh_secret"] == "from-file"


@pytest.mark.asyncio
async def test_run_reports_no_response(bound, monkeypatch):
    """工人没响应时给出明确错误，而不是含混的超时。"""
    async def fake_request(*args, **kwargs):
        return None

    monkeypatch.setattr(B, "_request", fake_request)
    ret = await B.run("w1", "ls", window="main", timeout=1)
    assert ret["suc"] is False
    assert "没有响应" in ret["msg"]


# ---------------- MCP inputSchema：标量类型不能被标成 object ----------------

def test_mcp_schema_scalar_types(bound):
    """回归：注解若变成字符串（from __future__ import annotations），
    sqless 会把所有参数标成 object，导致 MCP 客户端类型校验直接拒绝。"""
    tools = {t["name"]: t for t in __import__("sqless").server.tools}

    run_props = tools["run"]["inputSchema"]["properties"]
    assert run_props["worker"]["type"] == "string"
    assert run_props["command"]["type"] == "string"
    assert run_props["timeout"]["type"] == "integer"

    win_props = tools["list_windows"]["inputSchema"]["properties"]
    assert win_props["refresh"]["type"] == "boolean"
    assert win_props["timeout"]["type"] == "integer"

    cap_props = tools["capture_pane"]["inputSchema"]["properties"]
    assert cap_props["lines"]["type"] == "integer"
    assert cap_props["escapes"]["type"] == "boolean"

    # 全局兜底：不应再有参数退化成 object
    bad = [
        f"{name}.{p}"
        for name, tool in tools.items()
        for p, schema in tool["inputSchema"]["properties"].items()
        if schema["type"] == "object"
    ]
    assert not bad, f"这些参数被误标成 object：{bad}"


@pytest.mark.asyncio
async def test_touch_is_throttled(bound, monkeypatch):
    """心跳写库要节流：meta 没变就不写，变了立即写。"""
    calls = []
    real_touch = B.store().touch
    monkeypatch.setattr(B.store(), "touch", lambda w, m=None: calls.append((w, m)) or real_touch(w, m))

    meta = {"host": "h", "windows": [{"name": "main", "active": True}]}
    B._touch("w1", meta)
    B._touch("w1", dict(meta))   # 同内容，节流期内不写
    assert len(calls) == 1

    meta2 = dict(meta, active="gpu")  # meta 变化 → 立即写
    B._touch("w1", meta2)
    assert len(calls) == 2


def test_panes_accepts_compressed_payload(bound):
    """屏幕快照支持压缩负载（省日志和磁盘写入）。"""
    import base64 as _b64
    import zlib as _zlib

    payload = "z:" + _b64.b64encode(
        _zlib.compress(json.dumps({"main": "$ hi"}).encode())
    ).decode()
    ret = B.panes("w1", payload)
    assert ret["suc"] is True
    assert B.store().get_pane("w1", "main")["content"] == "$ hi"

    # 纯 JSON 仍然兼容（老工人）
    assert B.panes("w1", json.dumps({"main": "$ old"}))["suc"] is True


class ErrorRemote:
    """假工人：每条命令都回 ``status="error"``（模拟 tmux 失败）。"""

    def __init__(self, worker: str = "w1"):
        self.worker = worker
        self.shell = FakeShell()

    async def loop(self):
        while True:
            ret = await B.poll(self.worker, json.dumps(self.shell.meta()), 2)
            for cmd in ret.get("data") or []:
                B.report(cmd["id"], "tmux failure", 1, "error")


@pytest.mark.asyncio
async def test_send_keys_error_status_is_not_success(bound):
    """工人回执是 error 时，接口必须报失败并带回退出码。"""
    task = asyncio.create_task(ErrorRemote().loop())
    try:
        ret = await B.send_keys("w1", json.dumps(["ls"]), window="main", wait=5)
        assert ret["suc"] is False
        assert ret["exit_code"] == 1
        assert "tmux failure" in ret["msg"]

        typed = await B.type_text("w1", "hi", window="main", wait=5)
        assert typed["suc"] is False
        assert typed["exit_code"] == 1
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_send_keys_done_status_is_success(bound):
    """回执是 done 时仍然报成功，且 msg 为空。"""
    remote = FakeRemote()
    task = asyncio.create_task(remote.loop())
    try:
        ret = await B.send_keys("w1", json.dumps(["ls"]), window="main", wait=5)
        assert ret["suc"] is True
        assert ret["exit_code"] == 0
        assert ret["msg"] == ""
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_capacity_rejection_returns_error(bound):
    """队列满时返回 suc=false，不抛异常（抛异常会让 sqless 写异常日志到磁盘）。"""
    from besh.store import Limits

    B.store().lims = Limits(max_pending_per_worker=1)
    first = await B.send_keys("w1", json.dumps(["a"]), window="main")
    assert first["suc"] is True

    second = await B.send_keys("w1", json.dumps(["b"]), window="main")
    assert second["suc"] is False
    assert "容量" in second["msg"]

    # 同步接口走的是另一条路径，也要返回错误而不是抛异常
    ret = await B.run("w1", "ls", window="main", timeout=1)
    assert ret["suc"] is False
    assert "容量" in ret["msg"]


def test_command_history_has_target_and_trimmed_output(bound):
    """命令面板要显示目标窗口，默认不把整段输出搬给浏览器。"""
    st = B.store()
    cmd = st.add("w1", "capture", {"window": "main"})
    st.finish(cmd["id"], "x" * 5000)

    brief = B.command_history(limit=5)["data"][0]
    assert brief["args"]["window"] == "main"
    assert brief["status"] == "done"
    assert len(brief["output"]) <= 200

    full = B.command_history(limit=5, full=True)["data"][0]
    assert len(full["output"]) == 5000


# ---------------- 清空在途命令 ----------------

def test_clear_pending_api_cancels_and_keeps_history(bound):
    """清空在途：队列与未回执的都标 cancel，历史不动，迟到回执不改状态。"""
    st = B.store()
    queued = st.add("w1", "keys", {"window": "main"})
    sent = st.add("w1", "run", {"command": "sleep 99"})
    st.claim("w1")
    done = st.add("w1", "run", {"command": "echo hi"})
    st.claim("w1")
    st.finish(done["id"], "hi", 0)

    ret = B.clear_pending("w1")
    assert ret["suc"] is True
    assert ret["worker"] == "w1"
    assert ret["cleared"] == 2
    assert ret["pending"] == 0
    assert ret["sent"] == 2
    assert st.get_cmd(queued["id"])["status"] == "cancel"
    assert st.get_cmd(sent["id"])["status"] == "cancel"
    assert st.get_cmd(done["id"])["status"] == "done"

    late = B.report(sent["id"], "woke up", 0)
    assert late["suc"] is True
    assert st.get_cmd(sent["id"])["status"] == "cancel"


def test_clear_pending_api_all_workers(bound):
    """不给 worker 就清空所有工人的在途命令。"""
    st = B.store()
    st.add("w1", "keys", {})
    st.add("w2", "keys", {})
    ret = B.clear_pending("")
    assert ret["cleared"] == 2
    assert ret["worker"] == "*"
    assert st.pending_count("w1") == 0
    assert st.pending_count("w2") == 0


def test_clear_pending_api_counts_zero_when_nothing(bound):
    ret = B.clear_pending("w1")
    assert ret["suc"] is True
    assert ret["cleared"] == 0


@pytest.mark.asyncio
async def test_clear_pending_releases_waiter(bound):
    """正在等回执的 run() 会被立刻叫醒，而不是等满超时。"""
    task = asyncio.create_task(B.run("nobody", "sleep 99", window="main", timeout=60))
    await asyncio.sleep(0.3)
    B.clear_pending("nobody")
    ret = await asyncio.wait_for(task, timeout=5)
    assert ret["suc"] is False
    assert "已被清空" in ret["msg"]


def test_cli_has_clear_pending():
    from besh.cli import build_parser

    args = build_parser().parse_args(["clear-pending", "-t", "w1"])
    assert args.target == "w1"
    assert args.func.__name__ == "cmd_clear_pending"
    assert build_parser().parse_args(["clear-pending"]).target == ""
    # 别名
    assert build_parser().parse_args(["cancel", "-t", "w1"]).func.__name__ == "cmd_clear_pending"


def test_beacon_is_the_start_command(capsys):
    """启动命令叫 beacon；旧名字 serve 会被拦下并提示改名。"""
    from besh import cli

    args = cli.build_parser().parse_args(["beacon", "--no-run", "--port", "8080"])
    assert args.command == "beacon"
    assert args.no_run is True
    assert args.port == 8080

    assert cli.main(["serve"]) == 2
    assert "besh beacon" in capsys.readouterr().err
