import json

import httpx
import pytest

from orcha import limits
from orcha.config import Config, ModelConfig
from orcha.daemon import Daemon
from tests.test_daemon import until

pytestmark = pytest.mark.live_limits


def ollama(loaded=None, model_max=262144, name="gemma4-26b:latest"):
    def handler(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": name, "context_length": loaded}] if loaded else []})
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"model_info": {"gemma4.context_length": model_max}} if model_max else {})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def cfg(**values):
    return ModelConfig(**{"model": "gemma4-26b", "base_url": "http://ollama.test:11434/v1", **values})


def test_ollama_window_comes_from_ollama_not_config():
    limits._cache.clear(); limits._seen.clear()
    loaded = limits.context_limits(cfg(), transport=ollama(loaded=4096))
    assert loaded == {"configured": 32768, "model_max": 262144, "loaded": 4096, "effective": 4096, "source": "loaded", "window": 4096}
    # Unloaded later: remember what Ollama last used for this model.
    limits._cache.clear()
    assert limits.context_limits(cfg(), transport=ollama(loaded=None))["source"] == "last-loaded"
    # Never seen loaded: assume Ollama's default, never more than the model supports.
    limits._cache.clear(); limits._seen.clear()
    assert limits.context_limits(cfg(), transport=ollama(loaded=None))["effective"] == 4096
    limits._cache.clear()
    assert limits.context_limits(cfg(), transport=ollama(loaded=None, model_max=2048))["effective"] == 2048
    # A larger loaded window is still capped by config.json.
    limits._cache.clear()
    assert limits.context_limits(cfg(context_tokens=16384), transport=ollama(loaded=65536))["effective"] == 16384
    # Other providers and an unreachable Ollama fall back to the configured bound.
    assert limits.context_limits(cfg(provider="openrouter"))["source"] == "config"
    limits._cache.clear()
    down = httpx.MockTransport(lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused")))
    assert limits.context_limits(cfg(), transport=down)["effective"] == 32768


async def test_requests_fit_the_real_window_and_history_is_summarized(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "context_limits", lambda cfg, transport=None, ttl=10: {
        "configured": cfg.context_tokens, "model_max": 262144, "loaded": 4096, "effective": 4096, "source": "loaded"})
    sizes, configs = [], []

    class Recorder:
        async def complete(self, messages, tools, emit):
            sizes.append(limits.estimate_tokens(len(json.dumps([messages, tools], ensure_ascii=False).encode())))
            return {"message": {"role": "assistant", "content": "noted " + "x" * 600}, "refused": False}

    def factory(model_cfg):
        configs.append(model_cfg)
        return Recorder()

    daemon = Daemon(Config(data_dir=str(tmp_path)), factory)
    await daemon.start()
    try:
        daemon.spawn("w")
        for n in range(8):
            daemon.message("w", f"note {n}: " + "detail " * 300)
            await until(lambda: daemon.store.get("agents", "w")["status"] == "Sleeping", 10)
        state = daemon.store.get("agents", "w")
        assert state["summary"], "older turns should have been summarized"
        window, reserve = configs[-1].context_tokens, configs[-1].max_tokens
        assert window == 4096 and reserve == limits.reply_reserve(4096, 2048) == 1024
        assert max(sizes) <= window - reserve  # no request was larger than what Ollama would keep
        details = __import__("orcha.insights", fromlist=["x"]).agent_details(daemon, "w")["context"]
        assert details["limit_tokens"] == 4096 and details["model_max"] == 262144 and details["source"] == "loaded"
    finally:
        await daemon.close()
