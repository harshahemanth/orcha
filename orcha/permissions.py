"""Server-side capabilities. Agent text can request authority, never grant it."""
import hashlib
import json
import time
from copy import deepcopy

SAFE_TOOLS = frozenset({"read_file", "write_file", "search_files", "run_shell", "who", "send_message",
                       "spawn_agent", "raise_hand", "sleep_until", "complete", "subscribe_channel",
                       "post_channel", "workflow_create", "workflow_decide", "workflows"})
DEFAULT_POLICY = {"files": "read-write", "shell": "sandbox", "mcp": "ask", "spawn": True,
                  "peers": None, "tools": {}}
RANK = {"allow": 0, "ask": 1, "deny": 2}


def policy(value=None):
    if value is not None and not isinstance(value, dict):
        raise ValueError("Permissions must be an object")
    value = value or {}
    if set(value) - set(DEFAULT_POLICY):
        raise ValueError("Unknown permission field")
    result = {**deepcopy(DEFAULT_POLICY), **deepcopy(value)}
    for key, options in {"files": ("read-only", "read-write"), "shell": ("deny", "sandbox"), "mcp": ("deny", "ask")}.items():
        if result[key] not in options:
            raise ValueError("Invalid permission: " + key)
    if not isinstance(result["spawn"], bool):
        raise ValueError("spawn permission must be boolean")
    peers = result["peers"]
    if peers is not None and (not isinstance(peers, list) or any(not isinstance(p, str) for p in peers)):
        raise ValueError("peers must be null or an array of agent names")
    rules = result["tools"]
    if not isinstance(rules, dict) or any(not isinstance(k, str) or not isinstance(v, str) or v not in RANK for k, v in rules.items()):
        raise ValueError("tools must map exact tool names to allow, ask, or deny")
    return result


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class PolicyDenied(PermissionError):
    """The operation has not started; do not classify this as uncertain effects."""


class ApprovalRequired(PolicyDenied):
    def __init__(self, reason, request):
        super().__init__(reason)
        self.request = request


class Permissions:
    def __init__(self, daemon):
        self.daemon = daemon

    def chain(self, state):
        states, seen = [], set()
        while state:
            if state["id"] in seen:
                raise PolicyDenied("Invalid permission ancestry")
            seen.add(state["id"])
            states.append(state)
            parent = state.get("parent_id")
            state = self.daemon.store.get("agents", parent) if parent else None
        return states

    def action(self, state, tool):
        decisions = []
        for ancestor in self.chain(state):
            p = policy(ancestor.get("permissions", self.daemon.config.permissions))
            skill = ancestor.get("skill") or {}
            allowed = skill.get("allowed_tools")
            servers = set(skill.get("mcp_servers", [])) | set(ancestor.get("mcp_servers") or [])
            if allowed is not None and tool.name not in allowed or tool.server and tool.server not in servers:
                return "deny"
            if (tool.name == "write_file" and p["files"] == "read-only"
                    or tool.name == "run_shell" and p["shell"] == "deny"
                    or tool.name == "spawn_agent" and not p["spawn"]
                    or tool.server and p["mcp"] == "deny"):
                return "deny"
            default = "allow" if tool.name in SAFE_TOOLS and not tool.server else "ask"
            decisions.append(p["tools"].get(tool.name, default))
        return max(decisions, key=RANK.__getitem__)

    def blocked_by(self, state, tool):
        """Why a tool is off for this agent, or None. Explains the first rule that denies it."""
        for depth, ancestor in enumerate(self.chain(state)):
            where = "parent" if depth else "self"
            p = policy(ancestor.get("permissions", self.daemon.config.permissions))
            skill = ancestor.get("skill") or {}
            allowed = skill.get("allowed_tools")
            servers = set(skill.get("mcp_servers", [])) | set(ancestor.get("mcp_servers") or [])
            if allowed is not None and tool.name not in allowed:
                return {"reason": "skill", "agent": ancestor["id"]}
            if tool.server and tool.server not in servers:
                return {"reason": "mcp_detached", "agent": ancestor["id"]}
            for setting, blocked in (("files", tool.name == "write_file" and p["files"] == "read-only"),
                                     ("shell", tool.name == "run_shell" and p["shell"] == "deny"),
                                     ("spawn", tool.name == "spawn_agent" and not p["spawn"]),
                                     ("mcp", bool(tool.server) and p["mcp"] == "deny")):
                if blocked:
                    return {"reason": setting if where == "self" else "parent", "setting": setting, "agent": ancestor["id"]}
            if p["tools"].get(tool.name) == "deny":
                return {"reason": "rule" if where == "self" else "parent", "agent": ancestor["id"]}
        return None

    def read_only(self, state):
        return any(policy(s.get("permissions", self.daemon.config.permissions))["files"] == "read-only" for s in self.chain(state))

    def audit(self, agent, event, data):
        self.daemon.store.update("agents", agent, event, lambda s: None, data)

    def check(self, agent, tool, args, operation, consume=False):
        state = self.daemon.store.get("agents", agent)
        action = self.action(state, tool)
        scope = [{"id": s["id"], "policy": s.get("permissions", self.daemon.config.permissions), "skill": s.get("skill")} for s in self.chain(state)]
        fingerprint = digest({"agent": agent, "operation": operation, "tool": tool.name, "args": args,
                              "schema": tool.parameters, "scope": scope, "sandbox": self.daemon.config.sandbox,
                              "server": self.daemon.mcp.config_for(tool.server) if tool.server and getattr(self.daemon, "mcp", None) else None})
        audit = {"operation": operation, "tool": tool.name, "decision": action, "fingerprint": fingerprint}
        if action == "deny":
            self.audit(agent, "permission_denied", audit)
            raise PolicyDenied("Agent permissions deny " + tool.name + ". The operator can change permissions or skip this call.")
        request = (state.get("pending") or {}).get("permission") or {}
        approved = request.get("fingerprint") == fingerprint and request.get("decision") == "approved" and request.get("expires_at", 0) > time.time()
        if action == "ask" and not approved:
            raise ApprovalRequired("Operator approval required for " + tool.name + "; no action has run.",
                                   {"operation": operation, "name": tool.name, "args": args, "fingerprint": fingerprint, "decision": "requested"})
        if consume:
            def consume_grant(s):
                if s.get("pending"):
                    s["pending"]["permission"] = None
            self.daemon.store.update("agents", agent, "permission_used", consume_grant, audit | {"decision": "approved_once" if approved else "allow"})

    def can_message(self, sender, recipient):
        source = self.daemon.store.get("agents", sender)
        target = self.daemon.store.get("agents", recipient)
        for s in self.chain(source):
            peers = policy(s.get("permissions", self.daemon.config.permissions))["peers"]
            if peers is not None and recipient not in peers:
                raise PolicyDenied("Recipient is outside the agent's permitted peers")
        # A limited agent cannot launder a request through a more privileged peer.
        for tool in self.daemon.tools.entries.values():
            if RANK[self.action(target, tool)] < RANK[self.action(source, tool)]:
                raise PolicyDenied("Recipient has broader tool permissions; ask the operator to delegate this work")
        if self.read_only(source) and not self.read_only(target):
            raise PolicyDenied("A read-only agent cannot delegate to a writable agent")
        def peer_scope(state):
            scopes = [set(p) for s in self.chain(state) for p in [policy(s.get("permissions", self.daemon.config.permissions))["peers"]] if p is not None]
            return set.intersection(*scopes) if scopes else None
        source_peers, target_peers = peer_scope(source), peer_scope(target)
        if source_peers is not None and (target_peers is None or not target_peers <= source_peers):
            raise PolicyDenied("Recipient has broader peer permissions; ask the operator to delegate")

    def public(self, state):
        return {"policy": policy(state.get("permissions", self.daemon.config.permissions)), "parent_id": state.get("parent_id"),
                "effective_tools": {t.name: self.action(state, t) for t in self.daemon.tools.entries.values()},
                "workspace_read_only": self.read_only(state)}
