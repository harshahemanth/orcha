"""Durable cron-style schedules that deliver a task message to an agent.

Times use the daemon host's local clock. A run is a normal inbox message with a
deterministic message ID, so a crash between delivery and bookkeeping never
delivers the same run twice. A run missed while the daemon was down is
delivered once on startup, then the schedule continues from the current time.
"""
import asyncio
import time
import uuid
from datetime import datetime, timedelta

from .store import identifier

FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31), ("month", 1, 12), ("day of week", 0, 7))
ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@weekly": "0 0 * * 0",
           "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *"}
MAX_RUNS = 20


def parse_field(text, name, low, high):
    values = set()
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            if not step_text.isdigit() or int(step_text) < 1:
                raise ValueError(f"Invalid step in cron {name}: {text}")
            step = int(step_text)
        if part == "*":
            start, end = low, high
        elif "-" in part:
            a, b = part.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                raise ValueError(f"Invalid range in cron {name}: {text}")
            start, end = int(a), int(b)
        elif part.isdigit():
            start = end = int(part)
            if step > 1:
                end = high
        else:
            raise ValueError(f"Invalid cron {name}: {text}")
        if not low <= start <= end <= high:
            raise ValueError(f"Cron {name} must be between {low} and {high}: {text}")
        values.update(range(start, end + 1, step))
    return values


def parse_cron(expression):
    if not isinstance(expression, str):
        raise ValueError("Cron expression must be text")
    expression = ALIASES.get(expression.strip().lower(), expression.strip())
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("Cron needs 5 fields: minute hour day-of-month month day-of-week")
    minute, hour, dom, month, dow = (parse_field(p, *spec) for p, spec in zip(parts, FIELDS))
    if 7 in dow:
        dow = (dow - {7}) | {0}
    return {"minute": minute, "hour": hour, "dom": dom, "month": month, "dow": dow,
            "dom_any": parts[2] == "*", "dow_any": parts[4] == "*"}


def day_matches(cron, moment):
    dom = moment.day in cron["dom"]
    dow = (moment.isoweekday() % 7) in cron["dow"]
    if cron["dom_any"] or cron["dow_any"]:
        return dom and dow
    return dom or dow  # Standard cron: restricted day-of-month OR day-of-week.


def next_run(expression, after):
    """Next local time strictly after `after` (a POSIX timestamp) matching the cron expression."""
    cron = parse_cron(expression)
    moment = datetime.fromtimestamp(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = moment + timedelta(days=366 * 5)
    while moment < limit:
        if moment.month not in cron["month"]:
            moment = (moment.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
        elif not day_matches(cron, moment):
            moment = moment.replace(hour=0, minute=0) + timedelta(days=1)
        elif moment.hour not in cron["hour"]:
            moment = moment.replace(minute=0) + timedelta(hours=1)
        elif moment.minute not in cron["minute"]:
            moment += timedelta(minutes=1)
        else:
            return moment.timestamp()
    raise ValueError("Cron expression never matches a real date")


class Schedules:
    def __init__(self, daemon):
        self.daemon = daemon
        self.task = None
        self.closed = False
        self.wake = asyncio.Event()

    def all(self):
        items = [s for s in self.daemon.store.all("schedules") if not s.get("deleted")]
        return sorted(items, key=lambda s: (not s["enabled"], s.get("next_run") or float("inf"), s["name"]))

    def get(self, schedule_id):
        state = self.daemon.store.get("schedules", schedule_id)
        if state.get("deleted"):
            raise KeyError(schedule_id)
        return state

    def validate(self, values, current=None):
        merged = {**(current or {}), **values}
        name = merged.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise ValueError("Give the schedule a name (up to 120 characters)")
        self.daemon.store.get("agents", identifier(merged.get("agent")))
        message = merged.get("message")
        if not isinstance(message, str) or not message.strip() or len(message.encode()) > 100000:
            raise ValueError("Describe the task to run (up to 100 KB)")
        cron, at = merged.get("cron"), merged.get("at")
        if bool(cron) == bool(at):
            raise ValueError("Choose either a repeating cron schedule or a one-time run")
        if cron:
            parse_cron(cron)
            next_run(cron, time.time())
        elif isinstance(at, bool) or not isinstance(at, (int, float)):
            raise ValueError("One-time run needs a time")
        elif at <= time.time() and not current:
            raise ValueError("Choose a time in the future")
        return {"name": name.strip(), "agent": merged["agent"], "message": message, "cron": cron or None,
                "at": float(at) if at else None, "enabled": bool(merged.get("enabled", True))}

    def upcoming(self, state, after=None):
        if not state["enabled"]:
            return None
        if state["at"]:
            return state["at"] if not state.get("last_run") else None
        return next_run(state["cron"], after or time.time())

    def publish(self, state):
        self.daemon.publish(None, "schedule", state)
        self.wake.set()
        return state

    def create(self, values):
        clean = self.validate(values)
        schedule_id = "s-" + uuid.uuid4().hex[:10]
        state = {"id": schedule_id, **clean, "created_at": time.time(), "last_run": None, "runs": [], "deleted": False}
        state["next_run"] = self.upcoming(state)
        return self.publish(self.daemon.store.commit("schedules", schedule_id, state, "created", clean))

    def update(self, schedule_id, values):
        current = self.get(schedule_id)
        if set(values) - {"name", "agent", "message", "cron", "at", "enabled"}:
            raise ValueError("Unknown schedule field")
        if "cron" in values and values["cron"]:
            values = {**values, "at": None}
        if "at" in values and values["at"]:
            values = {**values, "cron": None}
            if values["at"] != current.get("at"):
                current["last_run"] = None  # A new one-time run is pending again.
        clean = self.validate(values, current)
        def change(s):
            s.update(clean)
            if "at" in values:
                s["last_run"] = current["last_run"]
            s["next_run"] = self.upcoming(s)
        return self.publish(self.daemon.store.update("schedules", schedule_id, "updated", change, values))

    def delete(self, schedule_id):
        self.get(schedule_id)
        state = self.daemon.store.update("schedules", schedule_id, "deleted", lambda s: s.update(deleted=True, enabled=False, next_run=None))
        self.daemon.publish(None, "schedule", state)
        return {"id": schedule_id, "deleted": True}

    def run(self, schedule_id, due=None, manual=False):
        state = self.get(schedule_id)
        due = due or time.time()
        run_key = "manual-" + uuid.uuid4().hex[:8] if manual else str(int(due))
        record = {"at": time.time(), "due": due, "manual": manual, "status": "sent", "error": None}
        try:
            self.daemon.message(state["agent"], f"[Scheduled task: {state['name']}]\n{state['message']}",
                                sender="schedule:" + state["name"], message_id=f"schedule-{schedule_id}-{run_key}")
        except (KeyError, ValueError, PermissionError) as exc:
            record.update(status="failed", error=str(exc) or type(exc).__name__)
        def change(s):
            s["runs"] = (s["runs"] + [record])[-MAX_RUNS:]
            s["last_run"] = record["at"]
            if s["at"] and not manual:
                s["enabled"] = False
            s["next_run"] = self.upcoming(s)
        state = self.publish(self.daemon.store.update("schedules", schedule_id, "ran", change, record))
        notes = getattr(self.daemon, "notifications", None)
        if notes:
            if record["status"] == "sent":
                notes.add("schedule", f"Schedule “{state['name']}” ran", f"Sent to {state['agent']}.", agent=state["agent"], ref=schedule_id)
            else:
                notes.add("error", f"Schedule “{state['name']}” failed", record["error"], agent=state["agent"], ref=schedule_id)
        return state

    async def start(self):
        now = time.time()
        for state in self.all():
            # Deliver at most one missed run, then continue from now.
            if state["enabled"] and state.get("next_run") and state["next_run"] <= now:
                self.run(state["id"], due=state["next_run"])
            elif state["enabled"] and not state.get("next_run"):
                self.daemon.store.update("schedules", state["id"], "rescheduled", lambda s: s.update(next_run=self.upcoming(s)))
        self.task = asyncio.create_task(self.loop(), name="schedules")

    async def loop(self):
        while not self.closed:
            self.wake.clear()
            now = time.time()
            for state in self.all():
                if state["enabled"] and state.get("next_run") and state["next_run"] <= now:
                    try:
                        self.run(state["id"], due=state["next_run"])
                    except Exception as exc:  # Never let one schedule stop the others.
                        self.daemon.store.update("schedules", state["id"], "error", lambda s: s.update(enabled=False, next_run=None), {"error": str(exc)})
            pending = [s["next_run"] for s in self.all() if s["enabled"] and s.get("next_run")]
            delay = max(0.05, min([30.0] + [t - time.time() for t in pending]))
            try:
                await asyncio.wait_for(self.wake.wait(), delay)
            except asyncio.TimeoutError:
                pass

    async def close(self):
        # Python < 3.12 wait_for can swallow a cancel racing a set event, so stop
        # with a flag and a wake, and cancel only as a backstop.
        self.closed = True
        self.wake.set()
        if self.task:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
