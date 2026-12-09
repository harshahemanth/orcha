"""Durable operator notification feed, derived from agent status transitions."""
import time
import uuid

FEED = "feed"
LIMIT = 200


class Notifications:
    def __init__(self, daemon):
        self.daemon = daemon
        # Seed from committed state so restarts never re-announce old transitions.
        self.last = {s["id"]: (s["status"], (s.get("hand") or {}).get("kind")) for s in daemon.store.all("agents")}

    def items(self):
        try:
            return self.daemon.store.get("notifications", FEED)["items"]
        except KeyError:
            return []

    def unread(self):
        return sum(1 for item in self.items() if not item["read"])

    def add(self, kind, title, body="", agent=None, ref=None):
        item = {"id": uuid.uuid4().hex[:12], "time": time.time(), "kind": kind, "title": title,
                "body": (body or "")[:2000], "agent": agent, "ref": ref, "read": False}
        items = (self.items() + [item])[-LIMIT:]
        self.daemon.store.commit("notifications", FEED, {"items": items}, "notified", {"id": item["id"], "kind": kind})
        self.daemon.publish(None, "notification", item)
        return item

    def mark_read(self, ids=None):
        items = self.items()
        for item in items:
            if ids is None or item["id"] in ids:
                item["read"] = True
        if items:
            self.daemon.store.commit("notifications", FEED, {"items": items}, "read", {"ids": ids})
        self.daemon.publish(None, "notifications_read", {"ids": ids})
        return {"unread": self.unread()}

    def clear(self):
        if self.items():
            self.daemon.store.commit("notifications", FEED, {"items": []}, "cleared")
        self.daemon.publish(None, "notifications_read", {"ids": None, "cleared": True})
        return {"unread": 0}

    def observe(self, public):
        """Called with every agent status publication; notifies on meaningful transitions."""
        agent, status = public["id"], public["status"]
        kind = (public.get("hand") or {}).get("kind")
        before = self.last.get(agent)
        self.last[agent] = (status, kind)
        if before == (status, kind) or before is None and status != "Blocked":
            return
        hand = public.get("hand") or {}
        if status == "Blocked" and kind == "permission":
            tool = (hand.get("tool") or {}).get("name", "a tool")
            self.add("approval", f"{agent} needs approval", f"Wants to run {tool}. Approve or deny it on the Approvals page.", agent)
        elif status == "Blocked" and kind == "permission_denied":
            self.add("attention", f"{agent} was blocked by permissions", hand.get("reason", ""), agent)
        elif status == "Blocked":
            self.add("attention", f"{agent} needs your input", hand.get("reason", ""), agent)
        elif status == "Error":
            self.add("error", f"{agent} hit an error", public.get("error") or "", agent)
        elif status == "Refused":
            self.add("error", f"{agent}: model refused", "The model declined the request.", agent)
        elif before and before[0] == "Running" and status == "Done":
            self.add("done", f"{agent} finished", "The agent completed or was stopped.", agent)
        elif before and before[0] == "Running" and status == "Sleeping":
            self.add("reply", f"{agent} replied", "Open the agent to read its response.", agent)
