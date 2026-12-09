import asyncio
import json
import time

from fastapi.testclient import TestClient

from orcha.api import create_app
from orcha.config import Config
from orcha.daemon import Daemon


class Echo:
    async def complete(self, messages, tools, emit):
        await emit("stream_start", {"attempt": 0})
        await emit("token", {"text": "durable answer"})
        await asyncio.sleep(0.02)
        return {"message": {"role": "assistant", "content": "durable answer"}, "refused": False}


async def until(predicate, seconds=3):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.005)
    await asyncio.wait_for(poll(), seconds)


async def test_messages_hand_status_and_restart_registry(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    daemon.spawn("alice")
    daemon.spawn("bob")
    await daemon.tools.call("alice", "send_message", {"recipient": "bob", "text": "hello"}, "delivery1")
    await until(lambda: daemon.store.get("agents", "bob")["status"] == "Sleeping")
    await daemon.tools.call("alice", "send_message", {"recipient": "bob", "text": "hello"}, "delivery1")
    assert len(daemon.store.get("agents", "bob")["turns"]) == 1
    await daemon.tools.call("bob", "raise_hand", {"reason": "Choose a path"}, "hand1")
    daemon.message("bob", "context while blocked", sender="alice")
    assert daemon.store.get("agents", "bob")["status"] == "Blocked"
    assert daemon.queue()[0]["hand"]["reason"] == "Choose a path"
    daemon.answer("bob", "Choose A")
    await until(lambda: daemon.store.get("agents", "bob")["status"] == "Sleeping")
    assert daemon.store.get("agents", "bob")["hand"] is None
    await daemon.close()
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    assert {a["id"] for a in daemon.who()} == {"alice", "bob"}
    assert daemon.buffers["bob"]
    await daemon.close()


async def test_channels_dedupe_and_scheduled_wake(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    for name in ("a", "b"):
        daemon.spawn(name)
        await daemon.tools.call(name, "subscribe_channel", {"channel": "team"}, name)
    for _ in range(2):
        await daemon.tools.call("a", "post_channel", {"channel": "team", "text": "news"}, "post1")
    await until(lambda: daemon.store.get("agents", "b")["status"] == "Sleeping")
    assert len(daemon.store.get("agents", "b")["turns"]) == 1
    await daemon.tools.call("a", "sleep_until", {"seconds": 0.05}, "schedule1")
    daemon.runners["a"].wake.set()
    await until(lambda: len(daemon.store.get("agents", "a")["turns"]) == 1)
    await daemon.close()


def test_ws_disconnect_is_a_non_event_and_reconnect_catches_up(tmp_path):
    app = create_app(Config(data_dir=str(tmp_path)), lambda _: Echo())
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect("ws://127.0.0.1/ws") as socket:
            socket.send_json({})
            assert socket.receive_json()["event"] == "snapshot"
            assert client.post("/api/agents", json={"name": "one", "message": "work"}).status_code == 201
            events = []
            while "token" not in events:
                events.append(socket.receive_json()["event"])
        for _ in range(100):
            if client.get("/api/agents").json()[0]["status"] == "Sleeping":
                break
            time.sleep(0.01)
        assert client.get("/api/agents").json()[0]["status"] == "Sleeping"
        with client.websocket_connect("ws://127.0.0.1/ws") as socket:
            socket.send_json({})
            snap = socket.receive_json()
            assert any(e["event"] == "turn_end" for e in snap["buffers"]["one"])
        assert client.post("/api/agents/one/stop").json()["status"] == "Done"


def test_remote_token_and_origin_boundary(tmp_path):
    app = create_app(Config(data_dir=str(tmp_path), token="test-secret"), lambda _: Echo())
    with TestClient(app, base_url="http://example.test", client=("192.0.2.1", 50000)) as client:
        assert client.get("/api/agents").status_code == 401
        assert client.get("/api/agents", headers={"Authorization": "Bearer test-secret"}).status_code == 200
        assert client.get("/api/agents", headers={"Authorization": "Bearer test-secret", "Origin": "https://evil.test"}).status_code == 401
    with TestClient(app, base_url="http://rebind.example", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/agents").status_code == 401


def test_artifacts_api_lists_and_serves_agent_files_inertly(tmp_path):
    app = create_app(Config(data_dir=str(tmp_path)), lambda _: Echo())
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        assert client.post("/api/agents", json={"name": "maker"}).status_code == 201
        daemon = app.state.daemon
        workdir = daemon.workdir("maker")
        (workdir / "page.html").write_text("<script>alert(1)</script>")
        (workdir / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        listed = client.get("/api/agents/maker/artifacts").json()
        assert {a["path"] for a in listed["artifacts"]} == {"page.html", "chart.png"}
        page = client.get("/api/agents/maker/artifacts/content", params={"path": "page.html"})
        assert page.status_code == 200 and page.content == b"<script>alert(1)</script>"
        assert page.headers["content-type"] == "application/octet-stream"
        assert "attachment" in page.headers["content-disposition"]
        assert "sandbox" in page.headers["content-security-policy"]
        assert client.get("/api/agents/maker/artifacts/content", params={"path": "chart.png"}).headers["content-type"] == "image/png"
        assert client.get("/api/agents/maker/artifacts/content", params={"path": "../state.json"}).status_code == 403
        assert client.get("/api/agents/ghost/artifacts").status_code == 404
        assert client.post("/api/agents", json={"name": "other"}).status_code == 201
        (daemon.workdir("other") / "notes.txt").write_text("hi")
        everything = client.get("/api/artifacts").json()["artifacts"]
        assert {(a["agent"], a["path"]) for a in everything} == {("maker", "page.html"), ("maker", "chart.png"), ("other", "notes.txt")}


def test_attachments_are_saved_under_uploads_without_overwriting(tmp_path):
    app = create_app(Config(data_dir=str(tmp_path)), lambda _: Echo())
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        client.post("/api/agents", json={"name": "a"})
        first = client.post("/api/agents/a/attachments", params={"name": "../../notes.txt"}, content=b"hello")
        assert first.status_code == 201 and first.json()["path"] == "uploads/notes.txt"
        second = client.post("/api/agents/a/attachments", params={"name": "notes.txt"}, content=b"again").json()
        assert second["path"] == "uploads/notes (1).txt"
        assert (app.state.daemon.workdir("a") / "uploads/notes.txt").read_bytes() == b"hello"
        listed = client.get("/api/agents/a/artifacts").json()["artifacts"]
        assert all(item["uploaded"] for item in listed)
        too_big = client.post("/api/agents/a/attachments", params={"name": "big.bin"}, content=b"x" * (10 * 1024 * 1024 + 1))
        assert too_big.status_code == 400
        assert client.post("/api/agents/ghost/attachments", params={"name": "x"}, content=b"x").status_code == 404
