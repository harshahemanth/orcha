import asyncio
import json
from typing import Protocol

import httpx

from .config import ModelConfig


class ModelClient(Protocol):
    async def complete(self, messages, tools, emit): ...


class StreamError(RuntimeError):
    pass


async def discover_models(config, transport=None):
    """Read the configured provider's catalog without blocking agent loops."""
    catalog = {"provider": config.provider, "configured_model": config.model, "models": [], "error": None}
    try:
        key = config.key()
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        async with httpx.AsyncClient(timeout=5, transport=transport, trust_env=False) as client:
            response = await asyncio.wait_for(client.get(config.base_url.rstrip("/") + "/models", headers=headers), 5)
            response.raise_for_status()
            entries = response.json()["data"]
            if not isinstance(entries, list):
                raise ValueError("Invalid model catalog")
            catalog["models"] = sorted({entry["id"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]})
    except httpx.HTTPStatusError as exc:
        catalog["error"] = f"Model list unavailable (HTTP {exc.response.status_code}). You can enter a model name."
    except (httpx.HTTPError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
        catalog["error"] = "Could not load the model list. You can still enter a model name."
    return catalog


class CompatibleClient:
    def __init__(self, config: ModelConfig, transport=None):
        self.config = config
        self.transport = transport

    async def complete(self, messages, tools, emit):
        for attempt in range(self.config.retries + 1):
            await emit("stream_start", {"attempt": attempt})
            try:
                return await asyncio.wait_for(self._once(messages, tools, emit), self.config.total_seconds)
            except (httpx.TransportError, asyncio.TimeoutError, StreamError, httpx.HTTPStatusError) as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in (408, 429, 500, 502, 503, 504):
                    raise StreamError(f"Model HTTP {exc.response.status_code}") from exc
                if attempt == self.config.retries:
                    raise StreamError(f"Model stream failed after {attempt + 1} attempts ({type(exc).__name__})") from exc
                await emit("stream_retry", {"attempt": attempt + 1, "reason": type(exc).__name__})
                await asyncio.sleep(min(2 ** attempt, 8))

    async def _once(self, messages, tools, emit):
        cfg = self.config
        body = {"model": cfg.model, "messages": messages, "stream": True, "max_tokens": cfg.max_tokens}
        if tools:
            body["tools"] = tools
        key = cfg.key()
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        timeout = httpx.Timeout(cfg.stall_seconds)
        async with httpx.AsyncClient(timeout=timeout, transport=self.transport, trust_env=False) as client:
            async with client.stream("POST", cfg.base_url.rstrip("/") + "/chat/completions", json=body, headers=headers) as response:
                response.raise_for_status()
                content, refusal, calls, finish = "", "", {}, None
                iterator = response.aiter_lines().__aiter__()
                # Deadline applies to meaningful model progress, not SSE heartbeat comments.
                deadline = asyncio.get_running_loop().time() + cfg.stall_seconds
                while True:
                    try:
                        remaining = deadline - asyncio.get_running_loop().time()
                        line = await asyncio.wait_for(iterator.__anext__(), max(0, remaining))
                    except StopAsyncIteration:
                        if finish is None:
                            raise StreamError("Stream ended before finish_reason")
                        break
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        if finish is None:
                            raise StreamError("Stream ended without a completed choice")
                        break
                    try:
                        chunk = json.loads(raw)
                        if "error" in chunk:
                            raise StreamError("Provider returned a streaming error")
                        choices = chunk.get("choices", [])
                        if not choices:
                            continue
                        choice = choices[0]
                        delta = choice.get("delta", {})
                    except (ValueError, TypeError, KeyError) as exc:
                        raise StreamError("Malformed SSE response") from exc
                    progress = False
                    if delta.get("content"):
                        content += delta["content"]
                        await emit("token", {"text": delta["content"]})
                        progress = True
                    if delta.get("refusal"):
                        refusal += delta["refusal"]
                        progress = True
                    for call in delta.get("tool_calls", []):
                        entry = calls.setdefault(call["index"], {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                        entry["id"] += call.get("id", "")
                        for field in ("name", "arguments"):
                            entry["function"][field] += call.get("function", {}).get(field, "")
                        progress = True
                    if delta.get("reasoning_content") or delta.get("reasoning"):
                        progress = True
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]
                        progress = True
                    if progress:
                        deadline = asyncio.get_running_loop().time() + cfg.stall_seconds
                    if finish is not None:
                        break
                if finish == "length":
                    raise StreamError("Model hit output limit; increase max_tokens")
                message = {"role": "assistant", "content": content or refusal or None}
                if calls:
                    message["tool_calls"] = [calls[i] for i in sorted(calls)]
                    if any(not c["id"] or not c["function"]["name"] for c in message["tool_calls"]):
                        raise StreamError("Incomplete tool call")
                return {"message": message, "refused": bool(refusal) or finish == "content_filter"}


def make_client(config, transport=None):
    # Provider selects a compatible wire adapter. All v1 providers share it.
    if config.provider not in {"openai", "openai-compatible", "ollama", "llamacpp", "openrouter", "anthropic", "gateway"}:
        raise ValueError("Unsupported provider; use openai-compatible for a custom gateway")
    return CompatibleClient(config, transport)
