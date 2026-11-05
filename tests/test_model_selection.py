import asyncio
import json

import httpx
from fastapi.testclient import TestClient

from orcha.api import create_app
from orcha.config import Config, ModelConfig
from orcha.daemon import Daemon
from orcha.model import discover_models
from tests.test_daemon import Echo, until


async def test_catalog_uses_configured_endpoint_and_auth_without_exposing_key():
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [{"id": "strong"}, {"id": "cheap"}, {"id": "cheap"}]})
    config = ModelConfig(provider="gateway", base_url="https://models.example/v1", api_key="secret", model="cheap")
    result = await discover_models(config, httpx.MockTransport(handle))
    assert result["models"] == ["cheap", "strong"]
    assert result["configured_model"] == "cheap"
    assert str(requests[0].url) == "https://models.example/v1/models"
    assert requests[0].headers["authorization"] == "Bearer secret"
    assert "secret" not in json.dumps(result)


async def test_unavailable_catalog_allows_custom_model_entry():
    result = await discover_models(ModelConfig(), httpx.MockTransport(lambda r: httpx.Response(404)))
    assert result["models"] == []
    assert "enter a model name" in result["error"]


def test_api_model_choice_is_per_agent_and_survives_restart(tmp_path, monkeypatch):
    config = Config(data_dir=str(tmp_path), model=ModelConfig(model="cheap"))
    async def catalog(cfg):
        return {"provider": cfg.provider, "configured_model": cfg.model, "models": ["cheap", "strong"], "error": None}
    monkeypatch.setattr("orcha.api.discover_models", catalog)
    app = create_app(config, lambda _: Echo())
    client_args = {"base_url": "http://127.0.0.1", "client": ("127.0.0.1", 50000)}
    with TestClient(app, **client_args) as client:
        for name in ("a", "b"):
            assert client.post("/api/agents", json={"name": name}).status_code == 201
        assert client.get("/api/models").json()["models"] == ["cheap", "strong"]
        changed = client.post("/api/agents/a/model", json={"model": "strong"})
        assert changed.json()["model"] == "strong"
        assert changed.json()["status"] == "Sleeping"
        assert client.get("/api/models?agent_id=a").json()["configured_model"] == "strong"
        assert client.get("/api/models?agent_id=b").json()["configured_model"] == "cheap"
        assert client.post("/api/agents/a/model", json={"model": "   "}).status_code == 400
    with TestClient(create_app(config, lambda _: Echo()), **client_args) as client:
        assert {a["id"]: a["model"] for a in client.get("/api/agents").json()} == {"a": "strong", "b": "cheap"}
    records = [json.loads(line) for line in (tmp_path / "agents/a/archive.jsonl").read_text().splitlines()]
    assert any(r["event"] == "model_changed" for r in records)


async def test_changing_model_does_not_interrupt_current_turn(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    used = []
    class Captured(Echo):
        def __init__(self, model):
            self.model = model
        async def complete(self, *args):
            used.append(self.model)
            started.set()
            await release.wait()
            return await super().complete(*args)
    daemon = Daemon(Config(data_dir=str(tmp_path), model=ModelConfig(model="cheap")), lambda cfg: Captured(cfg.model))
    await daemon.start()
    try:
        daemon.spawn("a", message="first")
        await started.wait()
        daemon.set_model("a", "strong")
        assert used == ["cheap"]
        assert daemon.store.get("agents", "a")["status"] == "Running"
        daemon.message("a", "second")
        release.set()
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Sleeping")
        assert used == ["cheap", "strong"]
    finally:
        release.set()
        await daemon.close()
