import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from orcha.api import create_app
from orcha.config import Config
from orcha.daemon import Daemon
from orcha.schedules import next_run, parse_cron
from tests.test_daemon import Echo, until


def at(*parts):
    return datetime(*parts).timestamp()


def test_cron_next_run_semantics():
    assert next_run("*/15 * * * *", at(2026, 1, 5, 10, 7)) == at(2026, 1, 5, 10, 15)
    assert next_run("0 9 * * *", at(2026, 1, 5, 9, 0)) == at(2026, 1, 6, 9, 0)
    assert next_run("30 8 * * 1-5", at(2026, 1, 9, 9, 0)) == at(2026, 1, 12, 8, 30)  # Fri -> Mon
    assert next_run("0 0 1 * *", at(2026, 1, 15, 0, 0)) == at(2026, 2, 1, 0, 0)
    assert next_run("0 12 * * 7", at(2026, 1, 5, 0, 0)) == at(2026, 1, 11, 12, 0)  # 7 is Sunday
    assert next_run("@daily", at(2026, 1, 5, 0, 0)) == at(2026, 1, 6, 0, 0)
    # Restricted day-of-month OR restricted day-of-week, as in standard cron.
    assert next_run("0 0 13 * 5", at(2026, 2, 1, 0, 0)) == at(2026, 2, 6, 0, 0)
    for bad in ("* * * *", "61 * * * *", "* * 0 * *", "*/0 * * * *", "a b c d e"):
        with pytest.raises(ValueError):
            parse_cron(bad)
    with pytest.raises(ValueError):
        next_run("0 0 31 2 *", time.time())


async def test_schedule_runs_once_per_due_time_and_survives_restart(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    daemon.spawn("worker")
    with pytest.raises(ValueError):
        daemon.schedules.create({"name": "x", "agent": "worker", "message": "go"})
    with pytest.raises(KeyError):
        daemon.schedules.create({"name": "x", "agent": "ghost", "message": "go", "cron": "* * * * *"})
    once = daemon.schedules.create({"name": "Soon", "agent": "worker", "message": "write the report", "at": time.time() + 0.2})
    await until(lambda: daemon.schedules.get(once["id"])["runs"], 5)
    state = daemon.schedules.get(once["id"])
    assert state["enabled"] is False and state["next_run"] is None and state["runs"][0]["status"] == "sent"
    await until(lambda: daemon.store.get("agents", "worker")["status"] == "Sleeping")
    turn = daemon.store.get("agents", "worker")["turns"][0]
    assert "write the report" in turn[0]["content"] and "schedule:Soon" in turn[0]["content"]
    # Routine runs and replies do not notify; only things that need the operator do.
    assert daemon.notifications.items() == []

    daily = daemon.schedules.create({"name": "Daily", "agent": "worker", "message": "daily", "cron": "0 9 * * *"})
    assert daily["next_run"] > time.time()
    paused = daemon.schedules.update(daily["id"], {"enabled": False})
    assert paused["next_run"] is None
    daemon.schedules.run(daily["id"], manual=True)
    assert len(daemon.schedules.get(daily["id"])["runs"]) == 1
    # Simulate a run that was due while the daemon was down.
    daemon.schedules.update(daily["id"], {"enabled": True})
    daemon.store.update("schedules", daily["id"], "test", lambda s: s.update(next_run=time.time() - 60))
    await daemon.close()

    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    state = daemon.schedules.get(daily["id"])
    assert len(state["runs"]) == 2 and state["next_run"] > time.time()
    daemon.schedules.delete(daily["id"])
    assert [s["id"] for s in daemon.schedules.all()] == [once["id"]]
    await daemon.close()


def test_schedule_search_approvals_notifications_api(tmp_path):
    app = create_app(Config(data_dir=str(tmp_path)), lambda _: Echo())
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        assert client.post("/api/agents", json={"name": "scout", "message": "find the Quarterly numbers"}).status_code == 201
        for _ in range(200):
            if client.get("/api/agents").json()[0]["status"] == "Sleeping":
                break
            time.sleep(0.01)
        (app.state.daemon.workdir("scout") / "notes.md").write_text("line one\nquarterly revenue up\n")
        found = client.get("/api/search", params={"q": "QUARTERLY"}).json()["results"]
        kinds = {(r["type"], r.get("role") or r.get("path")) for r in found}
        assert ("message", "user") in kinds and ("artifact", "notes.md") in kinds
        assert next(r for r in found if r["type"] == "artifact")["line"] == 2
        assert client.get("/api/search", params={"q": "x"}).status_code == 400

        preview = client.get("/api/schedules/preview", params={"cron": "0 9 * * 1-5"}).json()
        assert len(preview["next"]) == 3 and preview["next"] == sorted(preview["next"])
        assert client.get("/api/schedules/preview", params={"cron": "bad"}).status_code == 400
        made = client.post("/api/schedules", json={"name": "Standup", "agent": "scout", "message": "summarize", "cron": "0 9 * * 1-5"})
        assert made.status_code == 201
        sid = made.json()["id"]
        assert client.post(f"/api/schedules/{sid}", json={"cron": "30 17 * * *"}).json()["cron"] == "30 17 * * *"
        assert client.post(f"/api/schedules/{sid}/run").json()["runs"][0]["manual"] is True
        assert client.post(f"/api/schedules/{sid}/delete").json()["deleted"] is True
        assert client.get("/api/schedules").json() == []

        assert client.get("/api/notifications").json() == []
        app.state.daemon.store.update("agents", "scout", "test", lambda s: None)
        app.state.daemon.publish("scout", "status", {**app.state.daemon.public(app.state.daemon.store.get("agents", "scout")), "status": "Blocked", "hand": {"kind": "decision", "reason": "Pick one"}})
        notes = client.get("/api/notifications").json()
        assert [n["kind"] for n in notes] == ["attention"]
        assert client.post("/api/notifications/read", json={}).json()["unread"] == 0
        assert client.get("/api/approvals").json() == {"pending": [], "history": []}
        overview = client.get("/api/models/overview").json()
        assert overview["default"]["model"] and overview["agents"][0]["id"] == "scout"
