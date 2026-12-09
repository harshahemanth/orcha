import pytest


@pytest.fixture(autouse=True)
def no_live_context_probe(monkeypatch, request):
    """Keep tests hermetic: unless a test asks for it, don't query a real Ollama for context limits."""
    if "live_limits" in request.keywords:
        return
    import orcha.limits
    monkeypatch.setattr(orcha.limits, "context_limits",
                        lambda cfg, transport=None, ttl=10: {"configured": cfg.context_tokens, "model_max": None, "loaded": None,
                                                              "effective": cfg.context_tokens, "source": "config"})
