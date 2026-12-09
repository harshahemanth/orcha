"""The context window a request will really get.

config.json's ``context_tokens`` is only an upper bound. Ollama runs each model
with its own context length (``num_ctx``: OLLAMA_CONTEXT_LENGTH, the model file,
or Ollama's default), and silently drops the start of any prompt that doesn't
fit. So for Ollama, ask it: the loaded context length (``/api/ps``) and the
model's maximum (``/api/show``), and plan around the smallest of those.
"""
import time

import httpx

OLLAMA_DEFAULT_CONTEXT = 4096   # Ollama's num_ctx when nothing else sets it.
BYTES_PER_TOKEN = 3             # Conservative estimate across prose, code and JSON.
_cache, _seen = {}, {}


def estimate_tokens(text_bytes):
    return -(-text_bytes // BYTES_PER_TOKEN)


def reply_reserve(window, max_tokens):
    """Tokens kept free for the reply: the configured max, but never most of a small window."""
    return max(256, min(max_tokens, window // 4))


def _tagged(name):
    return name if ":" in name.split("/")[-1] else name + ":latest"


def ollama_base(url):
    url = url.rstrip("/")
    return url[:-3] if url.endswith("/v1") else url


def context_limits(cfg, transport=None, ttl=10):
    """Return {configured, model_max, loaded, effective, source} for a model config."""
    configured = cfg.context_tokens
    result = {"configured": configured, "model_max": None, "loaded": None, "effective": configured, "source": "config"}
    if cfg.provider != "ollama":
        return result
    base, model = ollama_base(cfg.base_url), _tagged(cfg.model)
    key = (base, model)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return {**hit[1], "configured": configured, "effective": min(configured, hit[1]["window"])}
    loaded = model_max = None
    try:
        with httpx.Client(timeout=2, trust_env=False, transport=transport) as client:
            running = client.get(base + "/api/ps").json().get("models") or []
            loaded = next((m.get("context_length") for m in running
                           if _tagged(m.get("name") or m.get("model") or "") == model and isinstance(m.get("context_length"), int)), None)
            shown = client.post(base + "/api/show", json={"model": cfg.model})
            if shown.status_code == 200:
                info = shown.json().get("model_info") or {}
                model_max = next((v for k, v in info.items() if k.endswith(".context_length") and isinstance(v, int)), None)
    except (httpx.HTTPError, ValueError, AttributeError):
        return result  # Ollama unreachable: the request will fail on its own; keep the configured bound.
    if loaded:
        _seen[key] = loaded
    if loaded:
        window, source = loaded, "loaded"
    elif key in _seen:
        window, source = _seen[key], "last-loaded"
    else:
        window, source = min(OLLAMA_DEFAULT_CONTEXT, model_max or OLLAMA_DEFAULT_CONTEXT), "ollama-default"
    info = {"model_max": model_max, "loaded": loaded, "source": source, "window": window}
    _cache[key] = (time.monotonic(), info)
    return {**info, "configured": configured, "effective": min(configured, window)}
