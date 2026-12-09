import time

import pytest
from fastapi.testclient import TestClient

from orcha.api import create_app
from orcha.config import Config
from orcha.daemon import Daemon
from orcha.permissions import ApprovalRequired, PolicyDenied
from tests.test_daemon import Echo, until
from tests.test_mcp import server_config


async def test_pause_queues_messages_and_archive_blocks_them(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    daemon.spawn("w")
    await daemon.pause("w")
    daemon.message("w", "queued while paused")
    state = daemon.store.get("agents", "w")
    assert state["status"] == "Paused" and len(state["inbox"]) == 1 and not state["turns"]
    daemon.resume("w")
    await until(lambda: daemon.store.get("agents", "w")["status"] == "Sleeping")
    assert len(daemon.store.get("agents", "w")["turns"]) == 1

    schedule = daemon.schedules.create({"name": "n", "agent": "w", "message": "go", "cron": "0 9 * * *"})
    await daemon.archive("w")
    public = daemon.public(daemon.store.get("agents", "w"))
    assert public["archived"] and public["paused"] and not daemon.schedules.get(schedule["id"])["enabled"]
    with pytest.raises(PolicyDenied):
        daemon.message("w", "nope")
    assert daemon.schedules.run(schedule["id"], manual=True)["runs"][-1]["status"] == "failed"
    daemon.unarchive("w")
    assert daemon.store.get("agents", "w")["status"] == "Sleeping"
    await daemon.close()

    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    assert not daemon.store.get("agents", "w").get("archived")
    await daemon.close()


async def test_operator_attaches_and_adds_mcp_servers(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("a")
        with pytest.raises(ValueError, match="trust"):
            await daemon.mcp.add_server("demo", {**server_config(), "trusted": False})
        added = await daemon.mcp.add_server("demo", server_config())
        assert added["connected"] and added["tools"] == ["mcp_demo_echo"]
        with pytest.raises(PermissionError):
            await daemon.tools.call("a", "mcp_demo_echo", {"text": "no"}, "a0")
        with pytest.raises(ValueError):
            daemon.set_mcp("a", ["ghost"])
        daemon.set_mcp("a", ["demo"])
        with pytest.raises(ApprovalRequired):
            await daemon.tools.call("a", "mcp_demo_echo", {"text": "ask"}, "a1")
        daemon.spawn("child", parent_id="a")
        assert daemon.store.get("agents", "child")["mcp_servers"] == ["demo"]
    finally:
        await daemon.close()
    # Added servers persist across restarts; removal unregisters their tools.
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    try:
        assert "mcp_demo_echo" in daemon.tools.entries
        await daemon.mcp.remove_server("demo")
        assert "mcp_demo_echo" not in daemon.tools.entries and daemon.mcp.status() == []
    finally:
        await daemon.close()


def test_details_modes_and_controls_api(tmp_path):
    app = create_app(Config(data_dir=str(tmp_path)), lambda _: Echo())
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        assert client.post("/api/agents", json={"name": "d", "message": "hello there"}).status_code == 201
        for _ in range(200):
            if client.get("/api/agents").json()[0]["status"] == "Sleeping":
                break
            time.sleep(0.01)
        details = client.get("/api/agents/d/details").json()
        assert details["permissions"]["mode"] == "auto"
        assert details["context"]["used_tokens"] > 0 and details["context"]["limit_tokens"] == 32768
        assert details["runs"][0]["trigger"] == "operator" and details["runs"][0]["input"] == "hello there"
        assert details["runs"][0]["reply"] == "durable answer" and details["activity"]["last_active"]
        assert {"read_file", "write_file", "run_shell"} <= {t["name"] for t in details["tools"]}

        assert client.post("/api/agents/d/permission-mode", json={"mode": "ask"}).status_code == 200
        details = client.get("/api/agents/d/details").json()
        assert details["permissions"]["mode"] == "ask"
        assert next(t for t in details["tools"] if t["name"] == "write_file")["effective"] == "ask"
        assert client.post("/api/agents/d/permission-mode", json={"mode": "read-only"}).json()["permissions"]["workspace_read_only"]
        assert client.post("/api/agents/d/permission-mode", json={"mode": "bogus"}).status_code == 400

        assert client.post("/api/agents/d/pause").json()["status"] == "Paused"
        assert client.post("/api/agents/d/archive").json()["archived"] is True
        assert client.post("/api/agents/d/message", json={"text": "hi"}).status_code == 403
        assert client.post("/api/agents/d/unarchive").json()["archived"] is False
        assert client.get("/api/mcp").json() == []
    # Adding MCP servers is refused for remote (token) clients.
    remote = create_app(Config(data_dir=str(tmp_path / "remote"), host="0.0.0.0", token="t"), lambda _: Echo())
    with TestClient(remote, base_url="http://10.0.0.5", client=("10.0.0.9", 50000)) as client:
        response = client.post("/api/mcp", json={"name": "x", "command": "sh", "trusted": True}, headers={"Authorization": "Bearer t"})
        assert response.status_code == 403


def test_mcp_paste_formats_and_launcher_resolution(tmp_path, monkeypatch):
    import json as _json
    import os
    import sys as _sys
    from orcha.mcp import launch, parse_import
    claude = parse_import(_json.dumps({"mcpServers": {"files": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"], "env": {"DEBUG": True}}}}))
    assert claude["files"]["args"][-1] == "/tmp"
    assert list(parse_import('{"servers": {"My Server.v2": {"type": "stdio", "command": "node"}}}')) == ["My-Server-v2"]
    assert list(parse_import("npx -y @modelcontextprotocol/server-memory")) == ["memory"]
    assert parse_import("TOKEN=abc uvx mcp-server-fetch")["fetch"]["env"] == {"TOKEN": "abc"}
    for bad in ('{"mcpServers": {"r": {"url": "https://example.com/mcp"}}}', "{nope", "   "):
        with pytest.raises(ValueError):
            parse_import(bad)
    # A launcher found only on the operator's PATH (like nvm's npx) resolves, and its folder is on the server's PATH.
    bin_dir = tmp_path / "nvm-bin"
    bin_dir.mkdir()
    tool = bin_dir / "fake-npx"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    command, env = launch({"command": "fake-npx"})
    assert command == str(tool) and env["PATH"].split(os.pathsep)[0] == str(bin_dir)
    from orcha.mcp import MCPError
    with pytest.raises(MCPError, match="not found"):
        launch({"command": "definitely-not-installed-xyz"})


def test_mcp_import_endpoint_adds_and_reports(tmp_path):
    import json as _json
    app = create_app(Config(data_dir=str(tmp_path)), lambda _: Echo())
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        good = server_config()
        pasted = _json.dumps({"mcpServers": {"echo": {"command": good["command"], "args": good["args"]},
                                             "broken": {"command": "definitely-not-installed-xyz"}}})
        assert client.post("/api/mcp/import", json={"config": pasted}).status_code == 400  # trust required
        results = {r["name"]: r for r in client.post("/api/mcp/import", json={"config": pasted, "trusted": True}).json()}
        assert results["echo"]["ok"] and results["echo"]["tools"] == ["mcp_echo_echo"]
        assert not results["broken"]["ok"] and "not found" in results["broken"]["error"]
        again = client.post("/api/mcp/import", json={"config": pasted, "trusted": True}).json()
        assert again[0]["name"] == "echo-2"  # never overwrites an existing server
        presets = client.get("/api/mcp/presets").json()
        assert {p["id"] for p in presets} >= {"filesystem", "fetch", "memory"} and all("ready" in p for p in presets)
        assert client.post("/api/mcp/preset", json={"preset": "filesystem", "trusted": True}).status_code == 400  # folder required


async def test_default_model_setting_and_mid_session_switch(tmp_path):
    seen = []

    class Recorder(Echo):
        async def complete(self, messages, tools, emit):
            return await super().complete(messages, tools, emit)

    def factory(cfg):
        seen.append(cfg.model)
        return Recorder()

    daemon = Daemon(Config(data_dir=str(tmp_path)), factory)
    await daemon.start()
    daemon.spawn("a")
    daemon.spawn("b", model={"model": "pinned:1b"})
    daemon.set_default_model("better:8b")
    assert daemon.public(daemon.store.get("agents", "a"))["model"] == "better:8b"
    assert daemon.public(daemon.store.get("agents", "b"))["model"] == "pinned:1b"
    # Switching applies at the next model call; None returns the agent to the default.
    daemon.set_model("a", "other:3b")
    daemon.message("a", "go")
    await until(lambda: daemon.store.get("agents", "a")["status"] == "Sleeping")
    assert seen[-1] == "other:3b"
    daemon.set_model("a", None)
    assert daemon.public(daemon.store.get("agents", "a"))["model_follows_default"] is True
    await daemon.close()
    # The default survives a restart without editing config.json.
    daemon = Daemon(Config(data_dir=str(tmp_path)), factory)
    await daemon.start()
    assert daemon.config.model.model == "better:8b"
    with pytest.raises(ValueError):
        daemon.set_default_model("  ")
    await daemon.close()


def fake_claude_config(tmp_path, monkeypatch):
    from pathlib import Path as _P
    log = tmp_path / "claude-calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    return Config(data_dir=str(tmp_path / "data"), engines={"claude-code": {"command": str(_P(__file__).with_name("fake_claude.py"))}}), log


async def test_claude_code_agent_runs_resumes_and_records(tmp_path, monkeypatch):
    import json as _json
    config, log = fake_claude_config(tmp_path, monkeypatch)
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("cc", prompt="You review essays.", message="first task", engine="claude-code")
        await until(lambda: daemon.store.get("agents", "cc")["status"] == "Sleeping", 10)
        state = daemon.store.get("agents", "cc")
        assert state["cli_session"] and state["cli_usage"]["cost_usd"] == 0.0125 and state["cli_usage"]["context_window"] == 1000000
        assert (daemon.workdir("cc") / "note.md").read_text().endswith("first task")
        turn = state["turns"][-1]
        assert turn[-1] == {"role": "assistant", "content": "Done: [operator] first task"}
        assert any(m.get("tool_calls") for m in turn) and any(m["role"] == "tool" for m in turn)
        public = daemon.public(state)
        assert public["engine"] == "claude-code" and public["model_provider"] == "claude-code"
        # Second message resumes the same session with the newly chosen model.
        daemon.set_model("cc", "haiku")
        daemon.message("cc", "second task")
        await until(lambda: len(daemon.store.get("agents", "cc")["turns"]) == 2, 10)
        calls = [_json.loads(line) for line in log.read_text().splitlines()]
        assert "--session-id" in calls[0] and calls[1][calls[1].index("--resume") + 1] == state["cli_session"]
        assert calls[1][calls[1].index("--model") + 1] == "haiku"
        assert "--restricted" in calls[0] and "mcp__orcha__approve" in calls[0]
        assert calls[0][calls[0].index("--permission-mode") + 1] == "acceptEdits"
        # Read-only agents get no write or shell tools.
        await until(lambda: daemon.store.get("agents", "cc")["status"] == "Sleeping", 10)
        daemon.set_permissions("cc", {"files": "read-only", "shell": "deny", "mcp": "deny", "spawn": False})
        daemon.message("cc", "third")
        await until(lambda: len(daemon.store.get("agents", "cc")["turns"]) == 3, 10)
        tools = _json.loads(log.read_text().splitlines()[-1])
        listed = tools[tools.index("--tools") + 1].split(",")
        assert "Write" not in listed and "Bash" not in listed and "Read" in listed
        # A failure after the CLI started is surfaced as an interrupted run (retry/skip), never replayed by Wake.
        daemon.message("cc", "please FAIL")
        await until(lambda: (daemon.store.get("agents", "cc")["hand"] or {}).get("kind") == "uncertain_tool", 10)
        assert "boom" in daemon.store.get("agents", "cc")["hand"]["reason"]
        details = __import__("orcha.insights", fromlist=["x"]).agent_details(daemon, "cc")
        assert details["engine"]["cost_usd"] > 0 and details["context"]["limit_tokens"] == 1000000
    finally:
        await daemon.close()


async def test_claude_code_approval_round_trip(tmp_path, monkeypatch):
    import asyncio as _asyncio
    config, _ = fake_claude_config(tmp_path, monkeypatch)
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("cc", engine="claude-code")
        with pytest.raises(PermissionError):
            await daemon.cli_approval("cc", "wrong", "Bash", {"command": "ls"})
        daemon.cli_secrets["cc"] = "s3cret"
        waiting = _asyncio.create_task(daemon.cli_approval("cc", "s3cret", "Bash", {"command": "ls -la"}))
        await until(lambda: (daemon.store.get("agents", "cc")["hand"] or {}).get("kind") == "permission")
        hand = daemon.store.get("agents", "cc")["hand"]
        assert hand["tool"]["name"] == "Bash" and daemon.notifications.items()[-1]["kind"] == "approval"
        with pytest.raises(ValueError):
            daemon.answer("cc", "ok", "approve", "stale-id")
        daemon.answer("cc", "Operator approved", "approve", hand["tool"]["request_id"])
        assert (await waiting) == {"behavior": "allow", "updatedInput": {"command": "ls -la"}}
        assert daemon.store.get("agents", "cc")["hand"] is None
        denied = _asyncio.create_task(daemon.cli_approval("cc", "s3cret", "Write", {"file_path": "x"}))
        await until(lambda: (daemon.store.get("agents", "cc")["hand"] or {}).get("kind") == "permission")
        daemon.answer("cc", "no", "deny", daemon.store.get("agents", "cc")["hand"]["tool"]["request_id"])
        assert (await denied)["behavior"] == "deny"
        history = __import__("orcha.insights", fromlist=["x"]).approvals(daemon)["history"]
        assert [h["decision"] for h in history[:2]] == ["deny", "approve"] and history[1]["tool"] == "Bash"
        with pytest.raises(PolicyDenied):
            daemon.spawn("child", parent_id="cc", engine="claude-code")
    finally:
        await daemon.close()


async def test_codex_agent_runs_in_its_sandbox_and_resumes(tmp_path, monkeypatch):
    import json as _json
    from pathlib import Path as _P
    log = tmp_path / "codex-calls.jsonl"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    config = Config(data_dir=str(tmp_path / "data"), engines={"codex": {"command": str(_P(__file__).with_name("fake_codex.py"))}})
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("cx", prompt="You fix bugs.", message="first job", engine="codex")
        await until(lambda: daemon.store.get("agents", "cx")["status"] == "Sleeping", 10)
        state = daemon.store.get("agents", "cx")
        assert state["cli_session"] and state["turns"][-1][-1]["content"].startswith("Finished:")
        assert any(m.get("tool_calls") and m["tool_calls"][0]["function"]["name"] == "shell" for m in state["turns"][-1])
        first = _json.loads(log.read_text().splitlines()[0])
        assert first[:1] == ["exec"] and 'sandbox_mode="workspace-write"' in first and 'approval_policy="never"' in first
        assert "You fix bugs." in first[-1] and "--ignore-user-config" in first
        # Resume the same thread; "Ask before changes" runs read-only because headless Codex can't pause.
        daemon.set_permissions("cx", {"tools": {"write_file": "ask", "run_shell": "ask", "spawn_agent": "ask"}})
        daemon.set_model("cx", "gpt-test")
        daemon.message("cx", "second job")
        await until(lambda: len(daemon.store.get("agents", "cx")["turns"]) == 2, 10)
        second = _json.loads(log.read_text().splitlines()[1])
        assert second[:2] == ["exec", "resume"] and second[-2] == state["cli_session"]
        assert 'sandbox_mode="read-only"' in second and second[second.index("-m") + 1] == "gpt-test"
        public = daemon.public(daemon.store.get("agents", "cx"))
        assert public["engine"] == "codex" and public["model"] == "gpt-test"
        daemon.message("cx", "please FAIL")
        await until(lambda: (daemon.store.get("agents", "cx")["hand"] or {}).get("kind") == "uncertain_tool", 10)
        assert "quota exceeded" in daemon.store.get("agents", "cx")["hand"]["reason"]
        details = __import__("orcha.insights", fromlist=["x"]).agent_details(daemon, "cx")
        assert details["engine"]["name"] == "Codex" and details["engine"]["permission_mode"] == "read-only"
    finally:
        await daemon.close()


async def test_budget_caps_runs_warns_and_resumes(tmp_path, monkeypatch):
    import json as _json
    config, log = fake_claude_config(tmp_path, monkeypatch)
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("cc", engine="claude-code")
        with pytest.raises(ValueError):
            daemon.set_budget("cc", -1)
        daemon.spawn("plain")
        with pytest.raises(ValueError):
            daemon.set_budget("plain", 5)
        daemon.set_budget("cc", 0.02, "month")
        daemon.message("cc", "run one")
        await until(lambda: daemon.store.get("agents", "cc")["status"] == "Sleeping", 10)
        first = _json.loads(log.read_text().splitlines()[-1])
        assert first[first.index("--max-budget-usd") + 1] == "0.0200"
        assert any(n["title"] == "cc has used 62% of its budget" for n in daemon.notifications.items()) is False
        daemon.message("cc", "run two")
        await until(lambda: (daemon.store.get("agents", "cc")["hand"] or {}).get("kind") == "budget", 10)
        second = _json.loads(log.read_text().splitlines()[-1])
        assert second[second.index("--max-budget-usd") + 1] == "0.0100"  # $0.0075 left, floored to Claude's $0.01 minimum
        state = daemon.store.get("agents", "cc")
        assert state["status"] == "Blocked" and "$0.03 of $0.02 this month" in state["hand"]["reason"]
        assert daemon.notifications.items()[-1]["title"] == "cc hit its budget"
        calls = len(log.read_text().splitlines())
        daemon.message("cc", "run three")  # Queued, but no run happens while over budget.
        await until(lambda: (daemon.store.get("agents", "cc")["hand"] or {}).get("kind") == "budget", 10)
        assert len(log.read_text().splitlines()) == calls
        daemon.set_budget("cc", 1.0, "month")  # Raising the limit resumes the queued work.
        await until(lambda: len(log.read_text().splitlines()) == calls + 1 and daemon.store.get("agents", "cc")["status"] == "Sleeping", 10)
        details = __import__("orcha.insights", fromlist=["x"]).agent_details(daemon, "cc")
        assert details["engine"]["budget"]["spent"] == 0.0375 and details["engine"]["budget"]["limit"] == 1.0
        # 80% warning fires once per period.
        daemon.set_budget("cc", 0.06, "month")  # $0.05 after the next run = 83%
        daemon.message("cc", "run four")
        await until(lambda: any(n["title"] == "cc has used 83% of its budget" for n in daemon.notifications.items()), 10)
        assert daemon.store.get("agents", "cc")["hand"] is None
        daemon.set_budget("cc", None)
        assert daemon.store.get("agents", "cc")["budget"] is None
    finally:
        await daemon.close()


async def test_effort_is_passed_to_each_cli(tmp_path, monkeypatch):
    import json as _json
    from pathlib import Path as _P
    config, log = fake_claude_config(tmp_path, monkeypatch)
    codex_log = tmp_path / "codex.jsonl"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(codex_log))
    config.engines["codex"] = {"command": str(_P(__file__).with_name("fake_codex.py"))}
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("cc", engine="claude-code")
        daemon.spawn("cx", engine="codex")
        daemon.spawn("plain")
        with pytest.raises(ValueError):
            daemon.set_effort("plain", "high")
        with pytest.raises(ValueError):
            daemon.set_effort("cx", "max")  # Codex has no "max"
        daemon.set_effort("cc", "xhigh")
        daemon.set_effort("cx", "high")
        daemon.message("cc", "go")
        daemon.message("cx", "go")
        await until(lambda: daemon.store.get("agents", "cc")["status"] == "Sleeping" and daemon.store.get("agents", "cx")["status"] == "Sleeping" and codex_log.exists(), 10)
        claude = _json.loads(log.read_text().splitlines()[-1])
        codex = _json.loads(codex_log.read_text().splitlines()[-1])
        assert claude[claude.index("--effort") + 1] == "xhigh"
        assert 'model_reasoning_effort="high"' in codex
        assert daemon.public(daemon.store.get("agents", "cc"))["effort"] == "xhigh"
        daemon.set_effort("cc", None)
        daemon.message("cc", "again")
        await until(lambda: len(log.read_text().splitlines()) == 2 and daemon.store.get("agents", "cc")["status"] == "Sleeping", 10)
        assert "--effort" not in _json.loads(log.read_text().splitlines()[-1])
    finally:
        await daemon.close()


@pytest.mark.parametrize("engine", ["claude-code", "codex"])
async def test_cli_failure_after_start_uses_retry_skip_not_replay(tmp_path, monkeypatch, engine):
    from pathlib import Path as _P
    config, _ = fake_claude_config(tmp_path, monkeypatch)
    config.engines["codex"] = {"command": str(_P(__file__).with_name("fake_codex.py"))}
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("w", engine=engine)
        target = daemon.workdir("w") / "side-effect.txt"
        daemon.message("w", "please WRITE_THEN_FAIL")
        await until(lambda: daemon.store.get("agents", "w")["status"] in ("Blocked", "Error"), 10)
        state = daemon.store.get("agents", "w")
        # The run may have changed files, so it must not be replayable by Wake.
        assert state["status"] == "Blocked" and state["hand"]["kind"] == "uncertain_tool"
        assert "crashed after writing" in state["hand"]["reason"] and state["pending"]["intent"]
        assert target.read_text() == "written\n"
        with pytest.raises(ValueError):
            daemon.wake_agent("w")
        # Skip: nothing runs again and the agent settles.
        daemon.answer("w", "Already handled", action="skip")
        await until(lambda: daemon.store.get("agents", "w")["status"] == "Sleeping", 10)
        assert target.read_text() == "written\n" and daemon.store.get("agents", "w")["pending"] is None
        # Retry is an explicit operator choice and runs the job once more.
        daemon.message("w", "again WRITE_THEN_FAIL")
        await until(lambda: (daemon.store.get("agents", "w")["hand"] or {}).get("kind") == "uncertain_tool", 10)
        daemon.answer("w", "Run it again", action="retry")
        await until(lambda: target.read_text().count("written") == 3 and (daemon.store.get("agents", "w")["hand"] or {}).get("kind") == "uncertain_tool", 10)
    finally:
        await daemon.close()


async def test_cli_failure_before_start_is_a_plain_error(tmp_path, monkeypatch):
    config, _ = fake_claude_config(tmp_path, monkeypatch)
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("w", engine="claude-code")
        daemon.config.engines["claude-code"] = {"command": str(tmp_path / "missing-claude")}
        daemon.message("w", "hello")
        await until(lambda: daemon.store.get("agents", "w")["status"] == "Error", 10)
        state = daemon.store.get("agents", "w")
        assert "not installed" in state["error"] and not state["pending"]["intent"] and state["hand"] is None
    finally:
        await daemon.close()


@pytest.mark.parametrize("mode", ["START_THEN_DIE", "NO_COMPLETION"])
async def test_codex_turn_needs_clean_exit_and_completion(tmp_path, monkeypatch, mode):
    from pathlib import Path as _P
    config, _ = fake_claude_config(tmp_path, monkeypatch)
    config.engines["codex"] = {"command": str(_P(__file__).with_name("fake_codex.py"))}
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("t", kind="task", engine="codex", message="please " + mode)
        await until(lambda: daemon.store.get("agents", "t")["status"] in ("Blocked", "Done", "Error", "Sleeping"), 10)
        state = daemon.store.get("agents", "t")
        # A progress message is not a result: the turn is not committed and the task is not Done.
        assert state["status"] == "Blocked" and state["hand"]["kind"] == "uncertain_tool", state["status"]
        assert not state["turns"] and state["pending"]["intent"]
        assert (daemon.workdir("t") / "side-effect.txt").read_text() == "written\n"
        daemon.answer("t", "Handled it myself", action="skip")
        await until(lambda: daemon.store.get("agents", "t")["status"] == "Done", 10)
        assert (daemon.workdir("t") / "side-effect.txt").read_text() == "written\n"
    finally:
        await daemon.close()


async def test_engine_default_model_applies_and_persists(tmp_path, monkeypatch):
    import json as _json
    config, log = fake_claude_config(tmp_path, monkeypatch)
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        daemon.set_default_model("qwen-local")  # Saving one default must not erase the other.
        daemon.set_engine_default("claude-code", "opus")
        daemon.spawn("follows", engine="claude-code")
        daemon.spawn("pinned", engine="claude-code", model={"model": "haiku"})
        assert daemon.public(daemon.store.get("agents", "follows"))["model"] == "opus"
        daemon.message("follows", "go")
        daemon.message("pinned", "go")
        # Wait for both runs to finish, not just start: a run cut off by shutdown is (correctly) left for Retry/Skip.
        await until(lambda: (len(log.read_text().splitlines()) == 2 if log.exists() else False)
                    and all(daemon.store.get("agents", a)["status"] == "Sleeping" for a in ("follows", "pinned")), 10)
        models = sorted(c[c.index("--model") + 1] for c in map(_json.loads, log.read_text().splitlines()))
        assert models == ["haiku", "opus"]
        with pytest.raises(KeyError):
            daemon.set_engine_default("nope", "x")
    finally:
        await daemon.close()
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        assert daemon.engine_defaults == {"claude-code": "opus"} and daemon.config.model.model == "qwen-local"
        daemon.set_engine_default("claude-code", None)
        assert "claude-code" not in daemon.engine_defaults
        daemon.message("follows", "again")
        await until(lambda: len(log.read_text().splitlines()) == 3 and daemon.store.get("agents", "follows")["status"] == "Sleeping", 10)
        assert "--model" not in _json.loads(log.read_text().splitlines()[-1])  # Back to Claude Code's own default.
    finally:
        await daemon.close()


def test_create_agent_with_access_mode_matches_panel_presets(tmp_path):
    app = create_app(Config(data_dir=str(tmp_path)), lambda _: Echo())
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        for name, mode in (("a", "auto"), ("b", "ask"), ("c", "read-only")):
            assert client.post("/api/agents", json={"name": name, "mode": mode}).status_code == 201
            assert client.get(f"/api/agents/{name}/details").json()["permissions"]["mode"] == mode
        assert client.post("/api/agents", json={"name": "d", "mode": "bogus"}).status_code == 400
        assert client.post("/api/agents", json={"name": "e", "mode": "ask", "permissions": {"files": "read-only"}}).status_code == 400


async def test_needs_you_lists_only_decisions_as_plain_questions(tmp_path, monkeypatch):
    config, _ = fake_claude_config(tmp_path, monkeypatch)
    daemon = Daemon(config, lambda _: Echo())
    await daemon.start()
    try:
        from orcha import insights
        daemon.spawn("done-task", kind="task", message="finish")       # completes: recent work, not a decision
        daemon.spawn("Writer")
        await until(lambda: daemon.store.get("agents", "done-task")["status"] == "Done", 10)
        assert insights.needs(daemon) == [] and daemon.queue() == []
        assert any(r["agent"] == "done-task" and r["finished"] for r in insights.recent_work(daemon))
        # A pending file write becomes "Allow Writer to create review.md?" with the content to preview.
        def block(s, tool):
            s.update(status="Blocked", hand={"kind": "permission", "reason": "Operator approval required", "tool": tool})
        daemon.store.update("agents", "Writer", "test", lambda s: block(s, {"name": "write_file", "args": {"path": "review.md", "content": "# Review\nLooks good."}, "request_id": "r1"}))
        [item] = insights.needs(daemon)
        assert item["question"] == "Allow Writer to create review.md?" and item["preview"]["content"].startswith("# Review")
        assert [c["label"] for c in item["choices"]] == ["Allow", "Deny"] and item["request_id"] == "r1"
        (daemon.workdir("Writer") / "review.md").write_text("old")
        assert insights.needs(daemon)[0]["question"] == "Allow Writer to replace review.md?"
        assert insights.needs(daemon)[0]["preview"]["replaces"] == 3
        # Claude Code edits and commands read the same way; paths outside the folder are never inspected.
        work = str(daemon.workdir("Writer"))
        daemon.store.update("agents", "Writer", "test", lambda s: block(s, {"name": "Edit", "args": {"file_path": work + "/notes/a.md", "old_string": "x", "new_string": "y"}, "engine": "claude-code", "request_id": "r2"}))
        assert insights.needs(daemon)[0]["question"] == "Allow Writer to edit notes/a.md?"
        daemon.store.update("agents", "Writer", "test", lambda s: block(s, {"name": "Bash", "args": {"command": "npm test"}, "request_id": "r3"}))
        assert insights.needs(daemon)[0]["question"] == "Allow Writer to run `npm test`?"
        daemon.store.update("agents", "Writer", "test", lambda s: block(s, {"name": "Write", "args": {"file_path": "/etc/hosts", "content": "x"}, "request_id": "r4"}))
        assert insights.needs(daemon)[0]["question"] == "Allow Writer to create /etc/hosts?"
        # An interrupted run asks to run again; an agent question is passed through as the question.
        daemon.store.update("agents", "Writer", "test", lambda s: s.update(hand={"kind": "uncertain_tool", "reason": "stopped", "tool": {"name": "x", "args": {"prompt": "do it"}}}))
        item = insights.needs(daemon)[0]
        assert item["question"].endswith("Run it again?") and [c["action"] for c in item["choices"]] == ["retry", "skip"]
        daemon.store.update("agents", "Writer", "test", lambda s: s.update(hand={"kind": "decision", "reason": "Which essay should I start with?"}))
        assert insights.needs(daemon)[0]["question"] == "Which essay should I start with?"
        assert len(daemon.queue()) == 1
    finally:
        await daemon.close()
