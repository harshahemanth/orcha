import pytest

from orcha.config import Config
from orcha.daemon import Daemon
from orcha.tools import Tool, schema
from tests.test_daemon import Echo, until


async def setup(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    for agent in ("owner", "worker"):
        daemon.spawn(agent)
    return daemon


async def test_offers_are_optional_decline_parks_only_its_branch(tmp_path):
    daemon = await setup(tmp_path)
    try:
        ledger = daemon.workflows
        ledger.create({"id": "flow", "owner": "owner", "steps": [{"id": s, "agent": "worker"} for s in ("a", "b", "independent")], "edges": [["a", "b"]]})
        await until(lambda: all(s["status"] == "offered" for s in daemon.store.get("workflows", "flow")["steps"] if s["id"] != "b"))
        # Finishing a model turn doesn't implicitly accept or complete an offer.
        await until(lambda: daemon.store.get("agents", "worker")["status"] == "Sleeping")
        state = ledger.decide("flow", "a", "decline", actor="worker", reason="Human should decide")
        assert [s["status"] for s in state["steps"]] == ["declined", "parked", "offered"]
        assert state["status"] == "active"
        with pytest.raises(ValueError):
            ledger.decide("flow", "a", "accept")
        ledger.decide("flow", "independent", "accept")
        assert ledger.decide("flow", "independent", "done")["status"] == "parked"
        count = len(daemon.store.get("agents", "worker")["seen"])
        await daemon.close()
        daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
        await daemon.start()
        assert len(daemon.store.get("agents", "worker")["seen"]) == count
        assert daemon.store.get("workflows", "flow")["status"] == "parked"
    finally:
        await daemon.close()


async def test_gate_runs_as_owner_and_requires_explicit_retry(tmp_path):
    daemon = await setup(tmp_path)
    try:
        owner_work = daemon.workdir("owner")
        (owner_work / "ready.txt").write_text("wait")
        definition = {"id": "gated", "owner": "owner", "steps": [
            {"id": "check", "agent": "worker", "gate": {"tool": "read_file", "args": {"path": "ready.txt"}, "predicate": {"path": "text", "op": "equals", "value": "ready"}}},
            {"id": "follow", "task": {"prompt": "Review optional work"}}
        ], "edges": [["check", "follow"]]}
        daemon.workflows.create(definition)
        await until(lambda: daemon.store.get("workflows", "gated")["status"] == "parked")
        assert daemon.store.get("agents", "worker")["inbox"] == []
        (owner_work / "ready.txt").write_text("ready")
        assert daemon.store.get("workflows", "gated")["status"] == "parked"
        daemon.workflows.decide("gated", "check", "retry_gate")
        await until(lambda: daemon.store.get("workflows", "gated")["steps"][0]["status"] == "offered")
        daemon.workflows.decide("gated", "check", "accept")
        daemon.workflows.decide("gated", "check", "done")
        await until(lambda: daemon.store.get("workflows", "gated")["steps"][1]["status"] == "offered")
        state = daemon.store.get("workflows", "gated")
        assert state["steps"][0]["gate_result"]["text"] == "ready"
        task = state["steps"][1]["assigned_agent"]
        assert daemon.store.get("agents", task)["kind"] == "task"
        daemon.workflows.decide("gated", "follow", "accept", actor=task)
        assert daemon.workflows.decide("gated", "follow", "done", actor=task)["status"] == "done"
    finally:
        await daemon.close()


async def test_cycle_rejected_and_kill_does_not_command_agent(tmp_path):
    daemon = await setup(tmp_path)
    try:
        with pytest.raises(ValueError, match="cycle"):
            daemon.workflows.create({"id": "cycle", "owner": "owner", "steps": [{"id": "a", "agent": "worker"}], "edges": [["a", "a"]]})
        daemon.workflows.create({"id": "flow", "owner": "owner", "steps": [{"id": "a", "agent": "worker"}], "edges": []})
        await until(lambda: daemon.store.get("workflows", "flow")["steps"][0]["status"] == "offered")
        before = daemon.store.get("agents", "worker")["status"]
        assert daemon.workflows.kill("flow")["status"] == "killed"
        assert daemon.store.get("agents", "worker")["status"] == before
    finally:
        await daemon.close()


async def test_failed_offer_parks_only_its_branch(tmp_path):
    daemon = await setup(tmp_path)
    try:
        daemon.spawn("gone")
        await daemon.archive("gone")  # Archived agents refuse messages, so offering to it fails.
        ledger = daemon.workflows
        ledger.create({"id": "flow", "owner": "owner", "steps": [
            {"id": "blocked", "agent": "gone"}, {"id": "after_blocked", "agent": "worker"},
            {"id": "independent", "agent": "worker"}, {"id": "also_independent", "agent": "worker"}],
            "edges": [["blocked", "after_blocked"]]})
        steps = lambda: {s["id"]: s for s in daemon.store.get("workflows", "flow")["steps"]}
        await until(lambda: steps()["independent"]["status"] == "offered" and steps()["also_independent"]["status"] == "offered")
        s = steps()
        assert s["blocked"]["status"] == "parked" and "archived" in s["blocked"]["reason"] and s["blocked"]["retryable"]
        assert s["after_blocked"]["status"] == "parked" and s["after_blocked"]["reason"] == "Upstream branch parked: blocked"
        # The independent workers can finish and the ledger records it.
        for step in ("independent", "also_independent"):
            ledger.decide("flow", step, "accept", actor="worker")
            ledger.decide("flow", step, "done", actor="worker")
        assert {k: v["status"] for k, v in steps().items()} == {"blocked": "parked", "after_blocked": "parked", "independent": "done", "also_independent": "done"}
        # Restoring the agent and retrying re-offers the parked branch.
        daemon.unarchive("gone")
        ledger.decide("flow", "blocked", "retry_gate")
        await until(lambda: steps()["blocked"]["status"] == "offered")
        assert steps()["after_blocked"]["status"] == "pending"
    finally:
        await daemon.close()


async def test_retrying_failed_offer_reuses_passed_gate(tmp_path):
    daemon = await setup(tmp_path)
    try:
        daemon.spawn("gone")
        await daemon.archive("gone")
        gate_file = daemon.workdir("owner") / "gate.txt"
        daemon.workflows.create({"id": "flow", "owner": "owner", "steps": [
            {"id": "deliver", "agent": "gone", "gate": {"tool": "write_file", "args": {"path": "gate.txt", "content": "from gate"},
                                                      "predicate": {"path": "bytes", "op": "truthy"}}}]})
        step = lambda: daemon.store.get("workflows", "flow")["steps"][0]
        await until(lambda: step()["status"] == "parked")
        assert gate_file.read_text() == "from gate" and step()["gate_result"]["bytes"] == 9
        assert step()["reason"].startswith("Offer failed")
        gate_file.write_text("edited by a person")  # Work done after the offer failed must survive a retry.
        daemon.unarchive("gone")
        daemon.workflows.decide("flow", "deliver", "retry_gate")
        await until(lambda: step()["status"] == "offered")
        assert gate_file.read_text() == "edited by a person"
        assert step()["gate_result"]["bytes"] == 9 and step()["assigned_agent"] == "gone"
        # A failed gate (not a failed offer) still re-runs its gate on retry.
        (daemon.workdir("owner") / "ready.txt").write_text("no")
        daemon.workflows.create({"id": "g2", "owner": "owner", "steps": [{"id": "check", "agent": "worker",
            "gate": {"tool": "read_file", "args": {"path": "ready.txt"}, "predicate": {"path": "text", "op": "equals", "value": "yes"}}}]})
        await until(lambda: daemon.store.get("workflows", "g2")["steps"][0]["status"] == "parked")
        (daemon.workdir("owner") / "ready.txt").write_text("yes")
        daemon.workflows.decide("g2", "check", "retry_gate")
        await until(lambda: daemon.store.get("workflows", "g2")["steps"][0]["status"] == "offered")
        assert daemon.store.get("workflows", "g2")["steps"][0]["gate_result"]["text"] == "yes"
    finally:
        await daemon.close()
