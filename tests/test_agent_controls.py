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
