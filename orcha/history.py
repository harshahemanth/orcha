"""Bounded, disposable UI history. Durable records remain in archive.jsonl."""
import copy
import json
from collections import deque


def tail(text):
    return "\n".join(text.splitlines()[-1000:])[-262144:]


class OutputBuffer:
    def __init__(self):
        self.items = deque()
        self.lines = 0
        self.live = None

    def append(self, item):
        event, data = item["event"], item["data"]
        if event in ("stream_start", "stream_retry"):
            self.live = ""
            return
        if event == "token":
            # Preserve whitespace between tokens; splitlines would drop a final LF.
            self.live = ((self.live or "") + data["text"])[-262144:]
            lines = self.live.splitlines(keepends=True)
            if len(lines) > 1000:
                self.live = "".join(lines[-1000:])
            return
        if event == "turn_end":
            self.live = None
        if event not in ("history", "tool_result", "turn_end"):
            return
        item = copy.deepcopy(item)
        if event == "tool_result":
            text = json.dumps(data["result"], ensure_ascii=False, indent=2)
            clipped = tail(text)
            if text != clipped:
                item["data"]["result"] = {"output_tail": clipped, "truncated": True}
        else:
            field = "content" if event == "history" else "text"
            text = tail(data.get(field) or "")
            item["data"][field] = text
            if not text:
                return
        count = min(1000, max(1, len(text.splitlines())))
        self.items.append((item, count))
        self.lines += count
        while self.lines > 1000 or len(self.items) > 1000:
            _, removed = self.items.popleft()
            self.lines -= removed

    def __iter__(self):
        yield from (item for item, _ in self.items)
        if self.live is not None:
            yield {"event": "stream_start", "data": {"attempt": 0}}
            yield {"event": "token", "data": {"text": self.live}}

    def __bool__(self):
        return bool(self.items) or self.live is not None
