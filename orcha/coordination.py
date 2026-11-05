import time

from .store import identifier
from .tools import STRING, Tool, schema


def install_coordination(registry):
    daemon = registry.daemon

    def control(agent, op, event, mutate, result):
        state = daemon.store.get("agents", agent)
        receipts = state.setdefault("control_receipts", {})
        if op in receipts:
            return receipts[op]
        mutate(state)
        receipts[op] = result
        state = daemon.store.commit("agents", agent, state, event)
        daemon.publish(agent, "status", daemon.public(state))
        return result

    def who(agent, op):
        return [{k: s[k] for k in ("id", "status", "model", "kind", "skill")} for s in daemon.who()]

    def send(agent, op, recipient, text):
        daemon.permissions.can_message(agent, recipient)
        return daemon.message(recipient, text, sender="agent:" + agent, message_id=op)

    def spawn(agent, op, name, prompt, message="", kind="task", model=None, skill=None):
        return daemon.spawn(name, prompt, message, kind, model, skill, operation_id=op, parent_id=agent)

    def hand(agent, op, reason):
        return control(agent, op, "raise_hand", lambda s: s.update(status="Blocked", hand={"kind": "decision", "reason": reason}), {"blocked": True, "reason": reason})

    def sleep(agent, op, seconds):
        if seconds <= 0 or seconds > 365 * 86400:
            raise ValueError("seconds must be between 0 and one year")
        wake_at = time.time() + seconds
        return control(agent, op, "scheduled", lambda s: s.update(status="Sleeping", wake_at=wake_at), {"wake_at": wake_at})

    def complete(agent, op, reason="Work complete"):
        return control(agent, op, "completed", lambda s: s.update(status="Done", wake_at=None), {"done": True, "reason": reason})

    def subscribe(agent, op, channel):
        identifier(channel)
        try:
            state = daemon.store.get("channels", channel)
        except KeyError:
            state = {"id": channel, "members": [], "posts": []}
        if agent not in state["members"]:
            state["members"].append(agent)
            daemon.store.commit("channels", channel, state, "subscribe", {"agent": agent})
        return {"channel": channel, "members": state["members"]}

    def post(agent, op, channel, text):
        state = daemon.store.get("channels", channel)
        if agent not in state["members"]:
            raise PermissionError("Subscribe to the channel before posting")
        for recipient in state["members"]:
            if recipient != agent:
                daemon.permissions.can_message(agent, recipient)
        if not any(p["id"] == op for p in state["posts"]):
            state["posts"].append({"id": op, "sender": agent, "text": text, "recipients": [m for m in state["members"] if m != agent], "delivered": False})
            daemon.store.commit("channels", channel, state, "post")
        deliver_channels(daemon)
        return {"channel": channel, "posted": True}

    registry.add(Tool("who", "List persistent agent identities and statuses.", schema(), who))
    registry.add(Tool("send_message", "Deliver context to another agent; sleeping agents wake. Human-blocked agents stay blocked.", schema({"recipient": STRING, "text": STRING}, ["recipient", "text"]), send))
    registry.add(Tool("spawn_agent", "Spawn a persistent named agent or one-shot task agent.", schema({"name": STRING, "prompt": STRING, "message": STRING, "kind": {"type": "string", "enum": ["named", "task"]}, "model": {"type": "object"}, "skill": STRING}, ["name", "prompt"]), spawn))
    registry.add(Tool("raise_hand", "Pause and ask the human operator for a decision.", schema({"reason": STRING}, ["reason"]), hand))
    registry.add(Tool("sleep_until", "Sleep for a number of seconds, then receive a durable scheduled wake.", schema({"seconds": {"type": "number"}}, ["seconds"]), sleep))
    registry.add(Tool("complete", "Explicitly finish this agent's work.", schema({"reason": STRING}), complete))
    registry.add(Tool("subscribe_channel", "Subscribe yourself to a durable channel; creates it if absent.", schema({"channel": STRING}, ["channel"]), subscribe))
    registry.add(Tool("post_channel", "Post to a channel; delivers to its current subscribers, excluding you.", schema({"channel": STRING, "text": STRING}, ["channel", "text"]), post))


def deliver_channels(daemon):
    # Transactional outbox: channel write first, idempotent recipient delivery second.
    for state in daemon.store.all("channels"):
        for post in state["posts"]:
            if post["delivered"]:
                continue
            for recipient in post["recipients"]:
                try:
                    daemon.permissions.can_message(post["sender"], recipient)
                except PermissionError as exc:
                    post.setdefault("denied_recipients", {})[recipient] = str(exc)
                    continue
                daemon.message(recipient, post["text"], sender=f"#{state['id']} / {post['sender']}", message_id=f"channel-{post['id']}")
            post["delivered"] = True
            daemon.store.commit("channels", state["id"], state, "delivered", {"post_id": post["id"]})
