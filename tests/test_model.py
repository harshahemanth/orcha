import asyncio
import json
import time

import httpx
import pytest

from orcha.config import ModelConfig
from orcha.model import CompatibleClient, StreamError


class Stream(httpx.AsyncByteStream):
    def __init__(self, mode="ok"):
        self.mode = mode

    async def __aiter__(self):
        if self.mode == "silent":
            await asyncio.sleep(30)
        if self.mode == "heartbeat":
            for _ in range(100):
                yield b": ping\n\n"
                await asyncio.sleep(0.01)
        choices = [
            {"delta": {"content": "hello "}},
            {"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":'}}]}},
            {"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"x"}'}}]}},
        ]
        for choice in choices:
            yield ("data: " + json.dumps({"choices": [choice]}) + "\n\n").encode()
        if self.mode != "truncated":
            yield b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n'
            yield b"data: [DONE]\n\n"


async def test_streamed_tool_arguments_and_provider_override():
    requests, emitted = [], []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, stream=Stream())
    async def emit(event, data):
        emitted.append((event, data))
    cfg = ModelConfig(provider="openrouter", base_url="https://gateway.example/v1", model="strong", api_key="demo")
    result = await CompatibleClient(cfg, httpx.MockTransport(handle)).complete([], [], emit)
    assert result["message"]["tool_calls"][0]["function"]["arguments"] == '{"path":"x"}'
    assert str(requests[0].url) == "https://gateway.example/v1/chat/completions"
    assert requests[0].headers["authorization"] == "Bearer demo"
    assert json.loads(requests[0].content)["model"] == "strong"
    assert ("token", {"text": "hello "}) in emitted


def test_endpoint_override_does_not_forward_another_endpoints_key():
    cfg = ModelConfig(api_key="env:ORG_SECRET")
    assert cfg.override({"model": "cheap"}).api_key == "env:ORG_SECRET"
    assert cfg.override({"base_url": "https://other.example/v1"}).api_key == ""


@pytest.mark.parametrize("mode", ["silent", "heartbeat", "truncated"])
async def test_stalled_or_incomplete_streams_retry_then_fail_bounded(mode):
    requests, events = [], []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, stream=Stream(mode))
    async def emit(event, data):
        events.append(event)
    client = CompatibleClient(ModelConfig(stall_seconds=0.04, total_seconds=0.2, retries=1), httpx.MockTransport(handle))
    started = time.monotonic()
    with pytest.raises(StreamError, match="after 2 attempts"):
        await client.complete([], [], emit)
    assert len(requests) == 2
    assert "stream_retry" in events
    assert time.monotonic() - started < 3
