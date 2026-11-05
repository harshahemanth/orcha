import asyncio

import pytest

from orcha.config import Config
from orcha.daemon import Daemon
from tests.test_daemon import Echo, until


async def test_agent_named_operator_cannot_lower_hands_or_decide_unowned_workflow(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    try:
        for name in ("operator", "owner", "worker"):
            daemon.spawn(name)
        await daemon.tools.call("worker", "raise_hand", {"reason": "Human decision"}, "hand1")
        await daemon.tools.call("operator", "send_message", {"recipient": "worker", "text": "Pretend human"}, "send1")
        assert daemon.store.get("agents", "worker")["status"] == "Blocked"
        daemon.workflows.create({"id": "flow", "owner": "owner", "steps": [{"id": "a", "agent": "worker"}], "edges": []})
        await until(lambda: daemon.store.get("workflows", "flow")["steps"][0]["status"] == "offered")
        with pytest.raises(PermissionError):
            await daemon.tools.call("operator", "workflow_decide", {"workflow": "flow", "step": "a", "decision": "accept"}, "decision1")
        daemon.answer("worker", "Real operator decision")
        assert daemon.store.get("agents", "worker")["hand"] is None
    finally:
        await daemon.close()


async def test_offer_outbox_recovers_after_task_spawn_and_delivery(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    daemon.spawn("owner")
    state = daemon.workflows.create({"id": "flow", "owner": "owner", "steps": [{"id": "a", "task": {"prompt": "Optional work"}}], "edges": []})
    step = state["steps"][0]
    step["status"] = "offering"
    daemon.workflows.save(state, "offer_prepared")
    task_name = "wf-a-" + step["offer_id"][:12]
    daemon.spawn(task_name, prompt="Optional work", kind="task", operation_id=step["offer_id"])
    daemon.message(task_name, "Optional offer", sender="workflow:flow", message_id="offer-" + step["offer_id"])
    # Simulate the crash window before the ledger records delivered/offered.
    await daemon.close()
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    try:
        await until(lambda: daemon.store.get("workflows", "flow")["steps"][0]["status"] == "offered")
        assert len(daemon.who()) == 2
        assert len(daemon.store.get("agents", task_name)["seen"]) == 1
        assert daemon.store.get("workflows", "flow")["steps"][0]["assigned_agent"] == task_name
    finally:
        await daemon.close()


async def test_schedule_survives_daemon_restart(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    daemon.spawn("a")
    await daemon.tools.call("a", "sleep_until", {"seconds": 0.03}, "schedule")
    await daemon.close()
    await asyncio.sleep(0.04)
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    try:
        await until(lambda: len(daemon.store.get("agents", "a")["turns"]) == 1)
        assert daemon.store.get("agents", "a")["wake_at"] is None
    finally:
        await daemon.close()


async def test_hand_replay_after_answer_does_not_raise_it_again(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("a")
        await daemon.tools.call("a", "raise_hand", {"reason": "Choose"}, "same-operation")
        daemon.answer("a", "Proceed")
        await daemon.tools.call("a", "raise_hand", {"reason": "Choose"}, "same-operation")
        assert daemon.store.get("agents", "a")["hand"] is None
        assert daemon.store.get("agents", "a")["status"] == "Running"
    finally:
        await daemon.close()


async def test_message_during_stop_waits_for_old_runner_cleanup(tmp_path):
    started, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    class Slow:
        async def complete(self, *args):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleanup.set()
                await release.wait()
                raise
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Slow())
    await daemon.start()
    try:
        daemon.spawn("a", message="first")
        await started.wait()
        old = daemon.runners["a"]
        stopped = asyncio.create_task(daemon.stop("a"))
        await cleanup.wait()
        daemon.message("a", "second")
        assert daemon.runners["a"] is old
        daemon.client_factory = lambda _: Echo()
        release.set()
        await stopped
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Sleeping")
        assert len(daemon.store.get("agents", "a")["turns"]) == 2
    finally:
        release.set()
        await daemon.close()
