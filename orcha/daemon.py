import asyncio
import json
import time
import uuid
from collections import defaultdict, deque

from .model import make_client
from .runner import AgentRunner, new_agent
from .store import Store, identifier
from .tools import Registry, install_local
from .coordination import install_coordination, deliver_channels
from .mcp import MCPManager
from .workflows import Workflows, install_workflows
from .history import OutputBuffer
from .permissions import Permissions, PolicyDenied, policy
from .sandbox import Sandbox
from .schedules import Schedules
from .notifications import Notifications


class Daemon:
    def __init__(self, config, client_factory=make_client):
        self.config = config
        self.store = Store(config.data_dir)
        self.load_settings()
        self.client_factory = client_factory
        self.runners = {}
        self.stopping = set()
        self.buffers = defaultdict(OutputBuffer)
        self.subscribers = set()
        self.epoch, self.sequence = uuid.uuid4().hex, 0
        self.permissions = Permissions(self)
        self.sandbox = Sandbox(self)
        self.tools = Registry(self)
        install_local(self.tools)
        install_coordination(self.tools)
        self.mcp = MCPManager(self)
        self.workflows = Workflows(self)
        install_workflows(self.tools)
        self.notifications = Notifications(self)
        self.schedules = Schedules(self)

    def settings_path(self):
        return self.store.root / "settings.json"

    def load_settings(self):
        try:
            value = json.loads(self.settings_path().read_text())
        except (OSError, ValueError):
            return
        if isinstance(value, dict) and isinstance(value.get("default_model"), str) and value["default_model"].strip():
            self.config.model = self.config.model.override({"model": value["default_model"].strip()})

    def set_default_model(self, model):
        """Operator choice saved beside the agents; config.json stays untouched."""
        from .store import atomic_json
        if not isinstance(model, str) or not model.strip() or len(model) > 256:
            raise ValueError("Choose a model name between 1 and 256 characters")
        self.config.model = self.config.model.override({"model": model.strip()})
        atomic_json(self.settings_path(), {"default_model": model.strip()})
        for state in self.store.all("agents"):
            self.publish(state["id"], "status", self.public(state))
        return {"default_model": self.config.model.model}

    def workdir(self, agent_id):
        path = self.store.directory("agents", agent_id) / "work"
        path.mkdir(exist_ok=True, mode=0o700)
        if path.is_symlink():
            raise PolicyDenied("Agent workspace cannot be a symbolic link")
        return path

    def public(self, state):
        return {key: state.get(key) for key in ("id", "kind", "status", "hand", "error", "wake_at", "created_at", "revision", "last_active", "archived_at")} | {
            "paused": bool(state.get("paused")), "archived": bool(state.get("archived")), "mcp_servers": state.get("mcp_servers") or [],
            "model": self.config.model.override(state["model"]).model,
            "model_follows_default": "model" not in (state["model"] or {}),
            "model_provider": self.config.model.override(state["model"]).provider,
            "pending_messages": len(state["inbox"]), "turn_count": len(state["turns"]),
            "skill": (state.get("skill") or {}).get("name"),
            "permissions": self.permissions.public(state),
        }

    def who(self):
        return [self.public(state) for state in self.store.all("agents")]

    def queue(self):
        return [agent for agent in self.who() if agent["status"] in ("Blocked", "Error", "Done", "Refused") and not agent["archived"]]

    def publish(self, agent_id, event, data):
        self.sequence += 1
        item = {"id": f"{self.epoch}:{self.sequence}", "agent": agent_id, "event": event, "data": data, "time": time.time()}
        if agent_id:
            self.buffers[agent_id].append(item)
        if event == "status" and agent_id and getattr(self, "notifications", None):
            self.notifications.observe(data)
        for queue in tuple(self.subscribers):
            if queue.full():
                # Force an authoritative snapshot; never backpressure an agent.
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait({"event": "resync"})
            else:
                queue.put_nowait(item)

    def snapshot(self):
        return {"event": "snapshot", "agents": self.who(), "queue": self.queue(),
                "buffers": {key: list(value) for key, value in self.buffers.items()},
                "workflows": self.store.all("workflows"), "schedules": self.schedules.all(),
                "notifications": self.notifications.items()}

    async def start(self):
        await self.sandbox.start()
        await self.mcp.start()
        for state in self.store.all("agents"):
            if "permissions" not in state:
                state = self.store.update("agents", state["id"], "permissions_migrated",
                                          lambda s: s.update(permissions=policy(self.config.permissions), parent_id=None))
            # Reconstruct recent committed output from the untruncated archive.
            history = deque(maxlen=1000)
            archive = self.store.directory("agents", state["id"]) / "archive.jsonl"
            with archive.open() as stream:
                for line in stream:
                    record = json.loads(line)
                    if record["event"] == "turn":
                        names = {}
                        for message in record["data"]["messages"]:
                            for call in message.get("tool_calls", []):
                                names[call["id"]] = call["function"]["name"]
                            if message["role"] in ("assistant", "user") and message.get("content"):
                                history.append(("history", message))
                            elif message["role"] == "tool":
                                history.append(("tool_result", {"name": names.get(message["tool_call_id"], "tool"), "result": json.loads(message["content"])}))
            for event, data in history:
                self.publish(state["id"], event, data)
            for message in (state["pending"] or {}).get("inputs", []):
                self.publish(state["id"], "history", message)
            for message in state["inbox"]:
                self.publish(state["id"], "history", {"role": "user", "content": f"[{message['sender']}] {message['text']}"})
            self.ensure_runner(state["id"])
        deliver_channels(self)
        await self.workflows.start()
        await self.schedules.start()

    def ensure_runner(self, agent_id):
        if agent_id in self.stopping:
            return
        runner = self.runners.get(agent_id)
        if runner is None or runner.task.done():
            runner = self.runners[agent_id] = AgentRunner(self, agent_id)
            runner.task = asyncio.create_task(runner.run(), name="agent:" + agent_id)
        runner.wake.set()

    def spawn(self, name, prompt="", message="", kind="named", model=None, skill=None, operation_id=None, permissions=None, parent_id=None):
        identifier(name)
        if kind not in ("named", "task"):
            raise ValueError("kind must be named or task")
        self.config.model.override(model)
        existing = [s for s in self.store.all("agents") if s["id"] == name]
        if existing:
            if operation_id and existing[0].get("spawn_operation") == operation_id:
                return self.public(existing[0])
            raise ValueError("Agent already exists: " + name)
        if len(self.store.all("agents")) >= self.config.max_agents:
            raise PolicyDenied("Agent limit reached; the operator can adjust max_agents in config")
        inherited_mcp = []
        if parent_id:
            parent = self.store.get("agents", parent_id)
            if model and set(model) - {"model"}:
                raise PolicyDenied("Agents may select a model name, but cannot change providers, endpoints, or credentials")
            model = {**parent["model"], **(model or {})}
            permissions = parent.get("permissions", self.config.permissions)
            inherited_mcp = list(parent.get("mcp_servers") or [])
        bundle = None
        if skill:
            if skill not in self.config.skills:
                raise ValueError("Unknown skill: " + skill)
            bundle = {**self.config.skills[skill], "name": skill}
        state = new_agent(name, prompt, model, kind, bundle)
        state.update(permissions=policy(permissions if permissions is not None else self.config.permissions), parent_id=parent_id)
        state["mcp_servers"] = inherited_mcp if parent_id else []
        state["spawn_operation"] = operation_id
        sender = "agent:" + parent_id if parent_id else "operator"
        if message:
            state["inbox"] = [{"id": uuid.uuid4().hex, "sender": sender, "text": message}]
            state["status"] = "Running"
        state = self.store.commit("agents", name, state, "spawn")
        self.workdir(name)
        if message:
            self.publish(name, "history", {"role": "user", "content": f"[{sender}] " + message})
        self.publish(name, "status", self.public(state))
        self.ensure_runner(name)
        return self.public(state)

    def message(self, agent_id, text, sender=None, message_id=None):
        if not isinstance(text, str) or len(text.encode()) > 400000:
            raise ValueError("Message limit is 400 KiB")
        human = sender is None
        sender = "operator" if human else sender
        message_id = message_id or uuid.uuid4().hex
        state = self.store.get("agents", agent_id)
        if state.get("archived"):
            raise PolicyDenied(f"{agent_id} is archived; restore it from the Archive page first")
        if message_id in state["seen"]:
            return self.public(state)
        if len(state["inbox"]) >= 256 or sum(len(m["text"].encode()) for m in state["inbox"]) + len(text.encode()) > 4 * 1024 * 1024:
            raise PolicyDenied("Agent inbox is full; process pending messages before sending more")
        state["seen"].append(message_id)
        state["inbox"].append({"id": message_id, "sender": sender, "text": text})
        if state.get("paused"):
            pass  # Queued; a paused agent starts work only when resumed.
        elif human and (not state["hand"] or state["hand"]["kind"] not in ("uncertain_tool", "permission", "permission_denied")):
            state.update(hand=None, error=None, status="Running", wake_at=None)
        elif state["status"] == "Sleeping":
            state.update(status="Running", wake_at=None)
        state = self.store.commit("agents", agent_id, state, "message", state["inbox"][-1])
        self.publish(agent_id, "history", {"role": "user", "content": f"[{sender}] {text}"})
        self.publish(agent_id, "status", self.public(state))
        self.ensure_runner(agent_id)
        return self.public(state)

    def wake_agent(self, agent_id):
        state = self.store.get("agents", agent_id)
        if state.get("archived"):
            raise ValueError("Restore this agent from the Archive before waking it")
        if state.get("paused"):
            return self.resume(agent_id)
        if state["hand"] and state["hand"]["kind"] in ("uncertain_tool", "permission", "permission_denied"):
            raise ValueError("Resolve the pending tool in the attention panel before waking")
        state = self.store.update("agents", agent_id, "wake", lambda s: s.update(status="Running", hand=None, error=None, wake_at=None))
        self.publish(agent_id, "status", self.public(state))
        self.ensure_runner(agent_id)
        return self.public(state)

    def set_model(self, agent_id, model):
        """Takes effect at the agent's next model call, so it can change mid-session. None follows the default."""
        if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 256):
            raise ValueError("Choose a model name between 1 and 256 characters")
        state = self.store.get("agents", agent_id)
        override = {k: v for k, v in state["model"].items() if k != "model"}
        if model is not None:
            override["model"] = model.strip()
        self.config.model.override(override)
        state = self.store.update("agents", agent_id, "model_changed", lambda s: s.update(model=override), {"model": model.strip() if model else None})
        self.publish(agent_id, "status", self.public(state))
        return self.public(state)

    def set_permissions(self, agent_id, values):
        updated = policy(values)
        self.store.get("agents", agent_id)
        family = [s for s in self.store.all("agents") if agent_id in {a["id"] for a in self.permissions.chain(s)}]
        if any(s["status"] == "Running" or (s.get("pending") or {}).get("intent") for s in family):
            raise ValueError("Stop this agent and running descendants, and resolve interrupted tools, before changing permissions")
        family_ids = {s["id"] for s in family}
        if any(w["owner"] in family_ids and any(step["status"] == "gating" for step in w["steps"]) for w in self.store.all("workflows")):
            raise ValueError("Wait for the family's workflow gates to finish before changing permissions")
        state = self.store.update("agents", agent_id, "permissions_changed", lambda s: s.update(permissions=updated), {"policy": updated, "actor": "operator"})
        for member in family:
            self.publish(member["id"], "status", self.public(self.store.get("agents", member["id"])))
        return self.public(state)

    async def stop(self, agent_id):
        state = self.store.update("agents", agent_id, "stopped", lambda s: s.update(status="Done", wake_at=None, paused=False))
        self.publish(agent_id, "status", self.public(state))
        self.stopping.add(agent_id)
        runner = self.runners.get(agent_id)
        try:
            if runner:
                runner.task.cancel()
                await asyncio.gather(runner.task, return_exceptions=True)
        finally:
            self.stopping.discard(agent_id)
        state = self.store.get("agents", agent_id)
        if state["status"] == "Running":
            self.ensure_runner(agent_id)
        return self.public(state)

    async def halt(self, agent_id):
        """Cancel an in-flight turn. Its durable pending state resumes later."""
        self.stopping.add(agent_id)
        runner = self.runners.get(agent_id)
        try:
            if runner:
                runner.task.cancel()
                await asyncio.gather(runner.task, return_exceptions=True)
        finally:
            self.stopping.discard(agent_id)

    async def pause(self, agent_id):
        state = self.store.get("agents", agent_id)
        if state.get("paused"):
            return self.public(state)
        state = self.store.update("agents", agent_id, "paused", lambda s: s.update(paused=True, status="Paused", wake_at=None), {"from": state["status"], "actor": "operator"})
        self.publish(agent_id, "status", self.public(state))
        await self.halt(agent_id)
        return self.public(self.store.get("agents", agent_id))

    def resume(self, agent_id):
        state = self.store.get("agents", agent_id)
        if state.get("archived"):
            raise ValueError("Restore this agent from the Archive first")
        def change(s):
            s["paused"] = False
            if s["hand"]:
                s["status"] = "Blocked"
            elif s["inbox"] or (s.get("pending") and not (s["pending"] or {}).get("intent")):
                s["status"] = "Running"
            else:
                s["status"] = "Sleeping"
        state = self.store.update("agents", agent_id, "resumed", change, {"actor": "operator"})
        self.publish(agent_id, "status", self.public(state))
        self.ensure_runner(agent_id)
        return self.public(state)

    async def archive(self, agent_id):
        await self.pause(agent_id)
        state = self.store.update("agents", agent_id, "archived", lambda s: s.update(archived=True, archived_at=time.time()), {"actor": "operator"})
        for schedule in self.schedules.all():
            if schedule["agent"] == agent_id and schedule["enabled"]:
                self.schedules.update(schedule["id"], {"enabled": False})
        self.publish(agent_id, "status", self.public(state))
        return self.public(state)

    def unarchive(self, agent_id):
        state = self.store.update("agents", agent_id, "unarchived", lambda s: s.update(archived=False, archived_at=None), {"actor": "operator"})
        self.publish(agent_id, "status", self.public(state))
        return self.resume(agent_id)

    def set_mcp(self, agent_id, servers):
        if not isinstance(servers, list) or any(not isinstance(n, str) for n in servers):
            raise ValueError("servers must be a list of MCP server names")
        unknown = set(servers) - set(self.mcp.configs())
        if unknown:
            raise ValueError("Unknown MCP server: " + ", ".join(sorted(unknown)))
        state = self.store.get("agents", agent_id)
        if state["status"] == "Running" or (state.get("pending") or {}).get("intent"):
            raise ValueError("Pause or stop this agent before changing its MCP servers")
        state = self.store.update("agents", agent_id, "mcp_changed", lambda s: s.update(mcp_servers=sorted(set(servers))), {"servers": servers, "actor": "operator"})
        self.publish(agent_id, "status", self.public(state))
        return self.public(state)

    def answer(self, agent_id, text, action=None, request_id=None):
        state = self.store.get("agents", agent_id)
        pending = state["pending"]
        permission = (pending or {}).get("permission")
        if permission:
            if request_id != permission["request_id"]:
                raise ValueError("Approval request changed; review the current tool call before answering")
            options = ("approve", "deny") if permission["decision"] == "requested" else ("retry", "skip")
            if action not in options:
                raise ValueError("Permission request requires action=" + " or action=".join(options))
            def resolve_permission(s):
                if action in ("deny", "skip"):
                    s["pending"]["receipts"][permission["id"]] = {"denied": True, "operator_resolution": text}
                    s["pending"]["permission"] = None
                elif action == "approve":
                    s["pending"]["permission"].update(decision="approved", expires_at=time.time() + 600)
                else:
                    s["pending"]["permission"] = None
                s["hand"] = None
            self.store.update("agents", agent_id, "permission_resolved", resolve_permission,
                              {"action": action, "operation": permission["operation"], "request_id": request_id, "text": text, "actor": "operator",
                               "tool": permission.get("name"), "args": permission.get("args")})
        elif action in ("approve", "deny") or request_id:
            raise ValueError("There is no matching permission request to resolve")
        if pending and pending.get("intent"):
            if action not in ("retry", "skip"):
                raise ValueError("Interrupted tool requires action=retry or action=skip")
            intent = pending["intent"]
            def resolve(s):
                if action == "skip":
                    s["pending"]["receipts"][intent["id"]] = {"operator_resolution": text, "skipped": True}
                s["pending"]["intent"] = None
                s["hand"] = None
            self.store.update("agents", agent_id, "tool_resolved", resolve, {"action": action, "text": text, "intent": intent})
        return self.message(agent_id, text)

    async def close(self):
        await self.schedules.close()
        if self.workflows:
            await self.workflows.close()
        tasks = [runner.task for runner in self.runners.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.mcp:
            await self.mcp.close()
        self.sandbox.client_dir.cleanup()
        self.store.close()
