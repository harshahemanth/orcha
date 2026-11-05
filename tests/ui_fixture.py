"""Manual browser QA server. Uses an isolated temp directory and no model API.

python -m uvicorn tests.ui_fixture:app --host 127.0.0.1 --port 7332
"""
import asyncio
import json
import tempfile

from orcha.api import create_app
from orcha.config import Config


class BrowserFixture:
    async def complete(self, messages, tools, emit):
        text = next((m.get("content", "") for m in reversed(messages) if m["role"] == "user"), "")
        await emit("stream_start", {"attempt": 0})
        if "permission write" in text.lower() and not any(m["role"] == "tool" for m in messages):
            return {"message": {"role": "assistant", "content": "Requesting the test file write.", "tool_calls": [
                {"id": "write-test", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "approved.txt", "content": "APPROVED_ONCE"})}}
            ]}, "refused": False}
        if "raise hand" in text.lower():
            return {"message": {"role": "assistant", "content": "A human decision is needed.", "tool_calls": [
                {"id": "hand", "type": "function", "function": {"name": "raise_hand", "arguments": json.dumps({"reason": "Choose approach A or B for this browser test."})}}
            ]}, "refused": False}
        answer = "This is a deterministic browser test. The daemon saved your message, streamed this response, and will keep the checkpoint when this window disconnects."
        if "long" in text.lower():
            answer = " ".join([answer] * 10)
        for word in answer.split(" "):
            await emit("token", {"text": word + " "})
            await asyncio.sleep(0.04)
        return {"message": {"role": "assistant", "content": answer}, "refused": False}


app = create_app(Config(data_dir=tempfile.mkdtemp(prefix="orcha-browser-qa-")), lambda _: BrowserFixture())
