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
