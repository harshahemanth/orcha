"""A DAG ledger: gate, offer, record. An offer never forces execution."""
import asyncio
import copy
import json
import time
import uuid

from .store import identifier
from .tools import STRING, Tool, schema


def predicate(result, spec):
    value = result
    for part in spec.get("path", "").split("."):
        if not part:
            continue
        try:
            value = value[int(part)] if isinstance(value, list) else value[part]
        except (KeyError, IndexError, TypeError, ValueError):
            return False
    op = spec.get("op", "truthy")
    expected = spec.get("value")
    if op == "truthy":
        return bool(value)
    if op == "equals":
        return value == expected
    if op == "contains":
        return expected in value
    if op == "gte":
        return value >= expected
    if op == "lte":
        return value <= expected
    raise ValueError("Unknown gate predicate operator")


class Workflows:
    def __init__(self, daemon):
        self.daemon = daemon
        self.tasks = {}
        self.closed = False

    def save(self, state, event, data=None):
        self.reconcile(state)
        state = self.daemon.store.commit("workflows", state["id"], state, event, data)
        self.daemon.publish(None, "workflow", state)
        return state

    def reconcile(self, state):
        if state["status"] == "killed":
            return
        steps = {s["id"]: s for s in state["steps"]}
        changed = True
        while changed:
            changed = False
            for source, target in state["edges"]:
                if steps[source]["status"] in ("declined", "parked") and steps[target]["status"] == "pending":
                    steps[target].update(status="parked", reason="Upstream branch parked: " + source)
                    changed = True
        statuses = {s["status"] for s in steps.values()}
        if statuses <= {"done"}:
            state["status"] = "done"
        elif statuses & {"pending", "gating", "offering", "offered", "accepted"}:
            state["status"] = "active"
        else:
            state["status"] = "parked"

    def create(self, definition, actor=None, operation_id=None):
        state = copy.deepcopy(definition)
        identifier(state["id"])
        owner = state["owner"]
        self.daemon.store.get("agents", owner)
        if actor is not None and actor != owner:
            raise PermissionError("A workflow must be created as its owner")
        try:
            existing = self.daemon.store.get("workflows", state["id"])
        except KeyError:
            existing = None
        if existing:
            if operation_id and existing.get("operation_id") == operation_id:
                return existing
            raise ValueError("Workflow already exists")
        if not state.get("steps") or len(state["steps"]) > 100:
            raise ValueError("A workflow needs 1–100 steps")
        ids = set()
        for step in state["steps"]:
            identifier(step["id"])
            if step["id"] in ids:
                raise ValueError("Duplicate step ID")
            ids.add(step["id"])
            if bool(step.get("agent")) == bool(step.get("task")):
                raise ValueError("Each step needs exactly one agent or task specification")
            if step.get("agent"):
                self.daemon.store.get("agents", step["agent"])
            if step.get("task"):
                task = step["task"]
                if set(task) - {"prompt", "model", "skill"}:
                    raise ValueError("Task allows prompt, model, and skill")
                self.daemon.config.model.override(task.get("model"))
                if task.get("skill") and task["skill"] not in self.daemon.config.skills:
                    raise ValueError("Unknown task skill")
            gate = step.get("gate")
            if gate:
                self.daemon.tools.validate(self.daemon.store.get("agents", owner), gate["tool"], gate.get("args", {}))
                if gate.get("predicate", {}).get("op", "truthy") not in ("truthy", "equals", "contains", "gte", "lte"):
                    raise ValueError("Unknown predicate operator")
            step.update(status="pending", offer_id=uuid.uuid4().hex, gate_result=None, reason=None)
        state.setdefault("edges", [])
        if any(not isinstance(edge, list) or len(edge) != 2 or any(n not in ids for n in edge) for edge in state["edges"]):
            raise ValueError("Edges must be [source, target] pairs referencing known steps")
        remaining = set(ids)
        while remaining:
            roots = {n for n in remaining if not any(target == n and source in remaining for source, target in state["edges"])}
            if not roots:
                raise ValueError("Workflow contains a cycle")
            remaining -= roots
        state.update(status="active", operation_id=operation_id, created_at=time.time())
        state = self.save(state, "created")
        self.schedule(state["id"])
        return state

    def schedule(self, workflow_id):
        if self.closed:
            return
        old = self.tasks.get(workflow_id)
        if old is None or old.done():
            self.tasks[workflow_id] = asyncio.create_task(self.drive(workflow_id), name="workflow:" + workflow_id)

    async def start(self):
        for state in self.daemon.store.all("workflows"):
            for step in state["steps"]:
                if step["status"] == "gating":
                    gate = step["gate"]
                    if gate["tool"] not in self.daemon.tools.entries or self.daemon.tools.unsafe(gate["tool"]):
                        step.update(status="parked", reason="Interrupted gate may have effects; explicit retry_gate required", retryable=True)
                    else:
                        step["status"] = "pending"
            self.save(state, "recovered")
            self.schedule(state["id"])

    async def drive(self, workflow_id):
        try:
            while True:
                state = self.daemon.store.get("workflows", workflow_id)
                if state["status"] in ("killed", "done"):
                    return
                step = next((s for s in state["steps"] if s["status"] == "offering"), None)
                if not step:
                    steps = {s["id"]: s for s in state["steps"]}
                    step = next((s for s in state["steps"] if s["status"] == "pending" and all(steps[src]["status"] == "done" for src, dst in state["edges"] if dst == s["id"])), None)
                if not step:
                    return
                step_id = step["id"]
                if step["status"] == "pending" and step.get("gate"):
                    gate = step["gate"]
                    step["status"] = "gating"
                    self.save(state, "gate_started", {"step": step_id, "as_agent": state["owner"]})
                    try:
                        result = await self.daemon.tools.call(state["owner"], gate["tool"], gate.get("args", {}), "gate-" + step["offer_id"])
                        passed = predicate(result, gate.get("predicate", {})) and not (isinstance(result, dict) and (result.get("error") or result.get("isError")))
                        reason = None if passed else "Gate predicate did not pass"
                    except Exception as exc:
                        result, passed, reason = None, False, f"Gate error: {type(exc).__name__}: {exc}"
                    # Operator may kill the ledger while a gate is running.
                    state = self.daemon.store.get("workflows", workflow_id)
                    step = next(s for s in state["steps"] if s["id"] == step_id)
                    if state["status"] == "killed" or step["status"] != "gating":
                        return
                    step.update(gate_result=result, status="offering" if passed else "parked", reason=reason, retryable=not passed)
                    self.save(state, "gate_result", {"step": step_id, "passed": passed, "result": result})
                    if not passed:
                        continue
                elif step["status"] == "pending":
                    step["status"] = "offering"
                    self.save(state, "offer_prepared", {"step": step_id})
                # Persisted outbox plus idempotent spawn/delivery closes crash windows.
                # A failed offer (archived/unknown agent, peer policy, agent limit) parks only this step;
                # reconcile() parks its descendants and independent branches keep going.
                try:
                    if step.get("task"):
                        name = "wf-" + step_id[:20] + "-" + step["offer_id"][:12]
                        task = step["task"]
                        await self.daemon.tools.call(state["owner"], "spawn_agent", {
                            "name": name, "prompt": task.get("prompt", ""), "kind": "task",
                            **({"model": task["model"]} if task.get("model") else {}),
                            **({"skill": task["skill"]} if task.get("skill") else {})}, step["offer_id"])
                        step["assigned_agent"] = name
                    else:
                        step["assigned_agent"] = step["agent"]
                    offer = {"workflow": workflow_id, "step": step_id, "offer_id": step["offer_id"], "description": step.get("description", step_id)}
                    self.daemon.permissions.can_message(state["owner"], step["assigned_agent"])
                    self.daemon.message(step["assigned_agent"], "Optional workflow offer. You may accept or decline with workflow_decide. After doing accepted work, explicitly record done.\n" + json.dumps(offer), sender="workflow:" + workflow_id, message_id="offer-" + step["offer_id"])
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    state = self.daemon.store.get("workflows", workflow_id)
                    step = next(s for s in state["steps"] if s["id"] == step_id)
                    # Any gate already passed (its result is kept); a retry resumes at delivery, never re-runs it.
                    step.update(status="parked", retryable=True, assigned_agent=None, retry_from="offer",
                                reason=f"Offer failed: {exc}" if str(exc) else f"Offer failed: {type(exc).__name__}")
                    self.save(state, "offer_failed", {"step": step_id, "error": str(exc)})
                    continue
                step["status"] = "offered"
                self.save(state, "offered", {"step": step_id, "agent": step["assigned_agent"]})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state = self.daemon.store.get("workflows", workflow_id)
            for step in state["steps"]:
                if step["status"] in ("pending", "offering", "gating"):
                    step.update(status="parked", reason=f"Ledger error: {type(exc).__name__}: {exc}")
            self.save(state, "error")

    def decide(self, workflow_id, step_id, decision, actor=None, reason="", operation_id=None):
        state = self.daemon.store.get("workflows", workflow_id)
        step = next((s for s in state["steps"] if s["id"] == step_id), None)
        if step is None:
            raise KeyError(step_id)
        if actor is not None and actor not in (state["owner"], step.get("assigned_agent")):
            raise PermissionError("Only operator, workflow owner, or offered agent can decide")
        if operation_id and operation_id in step.get("decisions", []):
            return state
        if state["status"] == "killed":
            raise ValueError("Killed workflow cannot be changed")
        transitions = {("offered", "accept"): "accepted", ("offered", "decline"): "declined", ("accepted", "decline"): "declined", ("accepted", "done"): "done"}
        if decision == "retry_gate":
            if (actor is not None and actor != state["owner"]) or step["status"] != "parked" or not step.get("retryable"):
                raise ValueError("Only the owner or operator can retry a parked step (failed gate or failed offer)")
            # A failed delivery resumes at the offer with the recorded gate result; a failed gate runs again.
            step.update(status="offering" if step.get("retry_from") == "offer" else "pending", reason=None, retryable=False, retry_from=None)
            # Restore only descendants parked by dependency, never a declined offer.
            for descendant in state["steps"]:
                if descendant["status"] == "parked" and (descendant.get("reason") or "").startswith("Upstream branch parked:"):
                    descendant.update(status="pending", reason=None)
        elif (step["status"], decision) in transitions:
            step.update(status=transitions[(step["status"], decision)], reason=reason)
        else:
            raise ValueError(f"Cannot {decision} a {step['status']} step")
        if operation_id:
            step.setdefault("decisions", []).append(operation_id)
        state = self.save(state, "decision", {"step": step_id, "decision": decision, "actor": actor or "operator", "reason": reason})
        self.schedule(workflow_id)
        return state

    def kill(self, workflow_id, actor=None):
        state = self.daemon.store.get("workflows", workflow_id)
        if actor is not None and actor != state["owner"]:
            raise PermissionError("Only workflow owner/operator can kill its ledger")
        state["status"] = "killed"
        for step in state["steps"]:
            if step["status"] not in ("done", "declined"):
                step["status"] = "killed"
        # The ledger does not stop agents or undo offers already delivered.
        return self.save(state, "killed")

    async def close(self):
        self.closed = True
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)


def install_workflows(registry):
    daemon = registry.daemon
    def create(agent, op, id, steps, edges):
        return daemon.workflows.create({"id": id, "owner": agent, "steps": steps, "edges": edges}, actor=agent, operation_id=op)
    def decide(agent, op, workflow, step, decision, reason=""):
        return daemon.workflows.decide(workflow, step, decision, agent, reason, op)
    def inspect(agent, op):
        return [w for w in daemon.store.all("workflows") if w["owner"] == agent or any(s.get("assigned_agent") == agent for s in w["steps"])]
    registry.add(Tool("workflow_create", "Create a DAG ledger owned by you. Edges are [source,target]; steps target agent or task and may have gate.", schema({"id": STRING, "steps": {"type": "array", "items": {"type": "object"}}, "edges": {"type": "array", "items": {"type": "array", "items": STRING}}}, ["id", "steps", "edges"]), create))
    registry.add(Tool("workflow_decide", "Accept/decline an optional offer, record accepted work done, or explicitly retry your failed gate.", schema({"workflow": STRING, "step": STRING, "decision": {"type": "string", "enum": ["accept", "decline", "done", "retry_gate"]}, "reason": STRING}, ["workflow", "step", "decision"]), decide))
    registry.add(Tool("workflows", "Inspect durable workflow ledgers and branch reasons.", schema(), inspect))
