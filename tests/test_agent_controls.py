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
