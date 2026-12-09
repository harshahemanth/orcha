import asyncio
import time
import hmac
import ipaddress
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .daemon import Daemon
from .model import discover_models
from .tools import Files
from . import insights
from .schedules import next_run, parse_cron

PREVIEW_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


def loopback(host):
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
        return address.is_loopback or bool(getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback)
    except ValueError:
        return False


def local(connection):
    # Host checking closes the DNS-rebinding shortcut to loopback authentication.
    return bool(connection.client and loopback(connection.client.host) and loopback(connection.url.hostname or ""))


def same_origin(connection):
    origin = connection.headers.get("origin")
    return not origin or urlsplit(origin).netloc == connection.headers.get("host")


def authorized(connection, token, supplied):
    return same_origin(connection) and (local(connection) or bool(token and hmac.compare_digest(supplied, token)))


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Spawn(Command):
    name: str
    prompt: str = ""
    message: str = ""
    kind: str = "named"
    model: Optional[dict] = None
    skill: Optional[str] = None
    permissions: Optional[dict] = None
    engine: str = "builtin"
    mode: Optional[str] = None  # auto | ask | read-only, the same presets as the agent panel


class CliApproval(BaseModel):
    secret: str
    tool_name: str
    input: dict = Field(default_factory=dict)
    tool_use_id: Optional[str] = None


class PermissionSelection(Command):
    permissions: dict


class Message(Command):
    text: str = Field(min_length=1, max_length=100000)


class Answer(Message):
    action: Optional[str] = None
    request_id: Optional[str] = None


class ModelSelection(Command):
    model: Optional[str] = Field(default=None, max_length=256)


class Workflow(Command):
    id: str
    owner: str
    steps: list
    edges: list = Field(default_factory=list)


class ScheduleInput(Command):
    name: Optional[str] = None
    agent: Optional[str] = None
    message: Optional[str] = None
    cron: Optional[str] = None
    at: Optional[float] = None
    enabled: Optional[bool] = None


class ReadNotifications(Command):
    ids: Optional[list] = None


class ModeSelection(Command):
    mode: str


class ServerSelection(Command):
    servers: list


class NewServer(Command):
    name: str
    command: str
    args: list = Field(default_factory=list)
    env: dict = Field(default_factory=dict)
    cwd: Optional[str] = None
    timeout: float = 30
    trusted: bool = False


class ImportServers(Command):
    config: str = Field(min_length=1, max_length=100000)
    trusted: bool = False


class PresetServer(Command):
    preset: str
    inputs: dict = Field(default_factory=dict)
    trusted: bool = False


class EffortInput(Command):
    effort: Optional[str] = None


class BudgetInput(Command):
    limit: Optional[float] = None
    period: str = "month"


class Decision(Command):
    decision: str
    reason: str = ""


async def ollama_details(cfg):
    """Size, parameters and quantization from Ollama's native API; empty if unavailable."""
    import httpx
    base = cfg.base_url.rstrip("/").removesuffix("/v1")
    try:
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            response = await client.get(base + "/api/tags")
            response.raise_for_status()
            models = response.json().get("models", [])
            try:
                running = {m.get("name"): m.get("context_length") for m in (await client.get(base + "/api/ps")).json().get("models") or []}
            except (httpx.HTTPError, ValueError):
                running = {}
    except (httpx.HTTPError, ValueError, AttributeError):
        return {}
    result = {}
    for m in models if isinstance(models, list) else []:
        if not isinstance(m, dict) or not isinstance(m.get("name"), str):
            continue
        d = m.get("details") or {}
        result[m["name"]] = {"size": m.get("size"), "parameters": d.get("parameter_size") or None,
                             "quantization": d.get("quantization_level") or None, "family": d.get("family") or None,
                             "format": d.get("format") or None, "context": d.get("context_length"), "modified": m.get("modified_at"),
                             "loaded_context": running.get(m["name"])}
    return result


def create_app(config, client_factory=None):
    if not loopback(config.host) and not config.token:
        raise ValueError("Non-loopback binding requires ORCHA_TOKEN or config.token")

    @asynccontextmanager
    async def lifespan(app):
        daemon = Daemon(config, **({"client_factory": client_factory} if client_factory else {}))
        app.state.daemon = daemon
        try:
            await daemon.start()
            yield
        finally:
            await daemon.close()

    app = FastAPI(title="Orcha", lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            supplied = request.headers.get("authorization", "").removeprefix("Bearer ")
            if not authorized(request, config.token, supplied):
                return JSONResponse({"detail": "Bearer token required or origin rejected"}, status_code=401)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if "content-security-policy" not in response.headers:
            response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data: blob:; frame-ancestors 'none'"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        else:
            # Revalidate the UI shell so an upgraded daemon is never shown with stale HTML.
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(KeyError)
    async def missing(request, exc):
        return JSONResponse({"detail": "Unknown agent, workflow, or step"}, status_code=404)

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(PermissionError)
    async def forbidden(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.get("/api/agents")
    async def agents():
        return app.state.daemon.who()

    @app.get("/api/queue")
    async def queue():
        return app.state.daemon.queue()

    @app.get("/api/runtime")
    async def runtime():
        daemon = app.state.daemon
        return {"mcp_errors": daemon.mcp.errors, "tools": list(daemon.tools.entries), "sandbox": daemon.sandbox.status}

    @app.post("/api/sandbox/refresh")
    async def refresh_sandbox():
        await app.state.daemon.sandbox.start(cleanup=False)
        return app.state.daemon.sandbox.status

    @app.get("/api/permissions")
    async def permissions():
        daemon = app.state.daemon
        return {"default": daemon.config.permissions, "sandbox": daemon.sandbox.status}

    @app.post("/api/agents/{agent_id}/permissions")
    async def set_permissions(agent_id: str, command: PermissionSelection):
        return app.state.daemon.set_permissions(agent_id, command.permissions)

    @app.get("/api/models")
    async def models(agent_id: Optional[str] = None):
        daemon = app.state.daemon
        override = daemon.store.get("agents", agent_id)["model"] if agent_id else None
        return await discover_models(daemon.config.model.override(override))

    @app.post("/api/agents", status_code=201)
    async def spawn(command: Spawn):
        values = command.model_dump()
        mode = values.pop("mode")
        if mode:
            if values.get("permissions"):
                raise ValueError("Give either an access mode or explicit permissions, not both")
            values["permissions"] = insights.preset_policy(mode)
        return app.state.daemon.spawn(**values)

    @app.post("/api/agents/{agent_id}/message")
    async def message(agent_id: str, command: Message):
        return app.state.daemon.message(agent_id, command.text)

    @app.post("/api/agents/{agent_id}/wake")
    async def wake(agent_id: str):
        return app.state.daemon.wake_agent(agent_id)

    @app.post("/api/agents/{agent_id}/model")
    async def set_model(agent_id: str, command: ModelSelection):
        return app.state.daemon.set_model(agent_id, command.model or None)

    @app.post("/api/agents/{agent_id}/stop")
    async def stop(agent_id: str):
        return await app.state.daemon.stop(agent_id)

    @app.post("/api/agents/{agent_id}/answer")
    async def answer(agent_id: str, command: Answer):
        return app.state.daemon.answer(agent_id, command.text, command.action, command.request_id)

    @app.get("/api/artifacts")
    async def all_artifacts():
        daemon = app.state.daemon
        def collect():
            items, truncated = [], False
            for state in daemon.store.all("agents"):
                listing = Files(daemon.workdir(state["id"])).listing()
                truncated |= listing["truncated"]
                items.extend({**item, "agent": state["id"]} for item in listing["artifacts"])
            items.sort(key=lambda e: (-e["modified"], e["agent"], e["path"]))
            return {"artifacts": items, "truncated": truncated}
        return await asyncio.to_thread(collect)

    @app.post("/api/agents/{agent_id}/attachments", status_code=201)
    async def attach(agent_id: str, request: Request, name: str):
        daemon = app.state.daemon
        state = daemon.store.get("agents", agent_id)
        if state.get("archived"):
            raise PermissionError("Restore this agent before attaching files")
        limit = 10 * 1024 * 1024
        if int(request.headers.get("content-length") or 0) > limit:
            raise ValueError("Attachments are limited to 10 MiB each")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > limit:
                raise ValueError("Attachments are limited to 10 MiB each")
        return await asyncio.to_thread(Files(daemon.workdir(agent_id)).upload, name, bytes(body), limit)

    @app.get("/api/agents/{agent_id}/artifacts")
    async def artifacts(agent_id: str):
        daemon = app.state.daemon
        daemon.store.get("agents", agent_id)
        return await asyncio.to_thread(Files(daemon.workdir(agent_id)).listing)

    @app.get("/api/agents/{agent_id}/artifacts/content")
    async def artifact_content(agent_id: str, path: str):
        daemon = app.state.daemon
        daemon.store.get("agents", agent_id)
        data = await asyncio.to_thread(Files(daemon.workdir(agent_id)).raw, path)
        # Agent output is untrusted: never render it as an active same-origin document.
        suffix = Path(path).suffix.lower()
        media = PREVIEW_IMAGES.get(suffix, "application/octet-stream")
        name = quote(Path(path).name)
        return Response(data, media_type=media, headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{name}",
            "Content-Security-Policy": "default-src 'none'; sandbox"})

    @app.post("/api/agents/{agent_id}/effort")
    async def set_effort(agent_id: str, command: EffortInput):
        return app.state.daemon.set_effort(agent_id, command.effort or None)

    @app.post("/api/agents/{agent_id}/budget")
    async def set_budget(agent_id: str, command: BudgetInput):
        return app.state.daemon.set_budget(agent_id, command.limit, command.period)

    @app.get("/api/engines")
    async def engines():
        from .engines import ENGINES, engine_status
        result = [await engine_status(app.state.daemon.config, engine) for engine in ENGINES]
        for info in result:
            info["default_model"] = app.state.daemon.engine_defaults.get(info["id"])
        return result

    @app.post("/api/agents/{agent_id}/cli-approval")
    async def cli_approval(agent_id: str, request: Request, command: CliApproval):
        # Only the bridge process on this computer, holding the run's secret, may ask.
        if not local(request):
            raise PermissionError("Approval requests are accepted only from this computer")
        return await app.state.daemon.cli_approval(agent_id, command.secret, command.tool_name, command.input, command.tool_use_id)

    @app.get("/api/agents/{agent_id}/details")
    async def agent_details(agent_id: str):
        return await asyncio.to_thread(insights.agent_details, app.state.daemon, agent_id)

    @app.post("/api/agents/{agent_id}/pause")
    async def pause(agent_id: str):
        return await app.state.daemon.pause(agent_id)

    @app.post("/api/agents/{agent_id}/resume")
    async def resume(agent_id: str):
        return app.state.daemon.resume(agent_id)

    @app.post("/api/agents/{agent_id}/archive")
    async def archive(agent_id: str):
        return await app.state.daemon.archive(agent_id)

    @app.post("/api/agents/{agent_id}/unarchive")
    async def unarchive(agent_id: str):
        return app.state.daemon.unarchive(agent_id)

    @app.post("/api/agents/{agent_id}/permission-mode")
    async def permission_mode(agent_id: str, command: ModeSelection):
        state = app.state.daemon.store.get("agents", agent_id)
        policy_value = insights.preset_policy(command.mode)
        policy_value["peers"] = (state.get("permissions") or {}).get("peers")
        return app.state.daemon.set_permissions(agent_id, policy_value)

    @app.post("/api/agents/{agent_id}/mcp")
    async def agent_mcp(agent_id: str, command: ServerSelection):
        return app.state.daemon.set_mcp(agent_id, command.servers)

    @app.get("/api/mcp")
    async def mcp_servers():
        return app.state.daemon.mcp.status()

    @app.post("/api/mcp", status_code=201)
    async def add_mcp(request: Request, command: NewServer):
        # Starting a host process is reserved for the operator at this computer.
        if not local(request):
            raise PermissionError("MCP servers can only be added from this computer")
        values = command.model_dump()
        name = values.pop("name")
        return await app.state.daemon.mcp.add_server(name, values)

    @app.get("/api/mcp/presets")
    async def mcp_presets():
        from .mcp import presets
        return await asyncio.to_thread(presets)

    @app.post("/api/mcp/import")
    async def import_mcp(request: Request, command: ImportServers):
        if not local(request):
            raise PermissionError("MCP servers can only be added from this computer")
        if not command.trusted:
            raise ValueError("Confirm that you trust these servers: they run on this computer with your user's access")
        return await app.state.daemon.mcp.import_servers(command.config, True)

    @app.post("/api/mcp/preset", status_code=201)
    async def preset_mcp(request: Request, command: PresetServer):
        if not local(request):
            raise PermissionError("MCP servers can only be added from this computer")
        if not command.trusted:
            raise ValueError("Confirm that you trust this server: it runs on this computer with your user's access")
        return await app.state.daemon.mcp.add_preset(command.preset, command.inputs, True)

    @app.post("/api/mcp/{name}/delete")
    async def remove_mcp(request: Request, name: str):
        if not local(request):
            raise PermissionError("MCP servers can only be removed from this computer")
        return await app.state.daemon.mcp.remove_server(name)

    @app.get("/api/schedules")
    async def schedules():
        return app.state.daemon.schedules.all()

    @app.get("/api/schedules/preview")
    async def schedule_preview(cron: str, count: int = 3):
        parse_cron(cron)
        times, after = [], time.time()
        for _ in range(max(1, min(count, 10))):
            after = next_run(cron, after)
            times.append(after)
        return {"cron": cron, "next": times}

    @app.post("/api/schedules", status_code=201)
    async def create_schedule(command: ScheduleInput):
        return app.state.daemon.schedules.create(command.model_dump(exclude_none=True))

    @app.post("/api/schedules/{schedule_id}")
    async def update_schedule(schedule_id: str, command: ScheduleInput):
        return app.state.daemon.schedules.update(schedule_id, command.model_dump(exclude_unset=True))

    @app.post("/api/schedules/{schedule_id}/run")
    async def run_schedule(schedule_id: str):
        return app.state.daemon.schedules.run(schedule_id, manual=True)

    @app.post("/api/schedules/{schedule_id}/delete")
    async def delete_schedule(schedule_id: str):
        return app.state.daemon.schedules.delete(schedule_id)

    @app.get("/api/notifications")
    async def notifications():
        return app.state.daemon.notifications.items()

    @app.post("/api/notifications/read")
    async def read_notifications(command: ReadNotifications):
        return app.state.daemon.notifications.mark_read(command.ids)

    @app.post("/api/notifications/clear")
    async def clear_notifications():
        return app.state.daemon.notifications.clear()

    @app.get("/api/needs")
    async def needs():
        return await asyncio.to_thread(insights.needs, app.state.daemon)

    @app.get("/api/recent")
    async def recent():
        return await asyncio.to_thread(insights.recent_work, app.state.daemon)

    @app.get("/api/approvals")
    async def approvals():
        return await asyncio.to_thread(insights.approvals, app.state.daemon)

    @app.get("/api/search")
    async def search(q: str, agent: Optional[str] = None, files: bool = True):
        return await asyncio.to_thread(insights.search, app.state.daemon, q, agent or None, 100, files)

    @app.get("/api/models/overview")
    async def models_overview():
        daemon = app.state.daemon
        cfg = daemon.config.model
        catalog = await discover_models(cfg)
        catalog["details"] = await ollama_details(cfg) if cfg.provider == "ollama" else {}
        from .engines import ENGINES, engine_status
        engines = []
        for engine in ENGINES:
            info = await engine_status(daemon.config, engine)
            info["default_model"] = daemon.engine_defaults.get(engine)
            info["resolved"] = sorted({s.get("cli_model") for s in daemon.store.all("agents") if s.get("engine") == engine and s.get("cli_model")})
            engines.append(info)
        return {"engines": engines, "default": {"provider": cfg.provider, "base_url": cfg.base_url, "model": cfg.model,
                            "context_tokens": cfg.context_tokens, "max_tokens": cfg.max_tokens},
                "catalog": catalog,
                "agents": [{"id": a["id"], "model": a["model"], "provider": a["model_provider"], "status": a["status"],
                            "follows_default": a["model_follows_default"], "archived": a["archived"]} for a in daemon.who()]}

    @app.post("/api/engines/{engine}/default")
    async def set_engine_default(engine: str, command: ModelSelection):
        return app.state.daemon.set_engine_default(engine, command.model or None)

    @app.post("/api/models/default")
    async def set_default_model(command: ModelSelection):
        if not command.model:
            raise ValueError("Choose a model")
        return app.state.daemon.set_default_model(command.model)

    @app.get("/api/workflows")
    async def workflows():
        return app.state.daemon.store.all("workflows")

    @app.post("/api/workflows", status_code=201)
    async def create_workflow(command: Workflow):
        return app.state.daemon.workflows.create(command.model_dump())

    @app.post("/api/workflows/{workflow_id}/steps/{step_id}")
    async def decide_workflow(workflow_id: str, step_id: str, command: Decision):
        return app.state.daemon.workflows.decide(workflow_id, step_id, command.decision, reason=command.reason)

    @app.post("/api/workflows/{workflow_id}/kill")
    async def kill_workflow(workflow_id: str):
        return app.state.daemon.workflows.kill(workflow_id)

    @app.websocket("/ws")
    async def websocket(ws: WebSocket):
        if not same_origin(ws):
            await ws.close(code=1008)
            return
        await ws.accept()
        queue = asyncio.Queue(maxsize=2048)
        daemon = app.state.daemon
        try:
            # First frame authentication keeps secrets out of URLs and access logs.
            hello = await asyncio.wait_for(ws.receive_json(), 10)
            if not isinstance(hello, dict) or not authorized(ws, config.token, str(hello.get("token", ""))):
                await ws.close(code=1008)
                return
            daemon.subscribers.add(queue)
            await asyncio.wait_for(ws.send_json(daemon.snapshot()), 10)
            async def writer():
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), 20)
                    except asyncio.TimeoutError:
                        item = {"event": "ping"}
                    if item["event"] == "resync":
                        item = daemon.snapshot()
                    await asyncio.wait_for(ws.send_json(item), 10)
            async def reader():
                while True:
                    await ws.receive_text()
            tasks = [asyncio.create_task(writer()), asyncio.create_task(reader())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except (WebSocketDisconnect, asyncio.TimeoutError, asyncio.CancelledError, ValueError):
            pass
        finally:
            daemon.subscribers.discard(queue)

    app.mount("/", StaticFiles(directory=Path(__file__).parent / "web", html=True), name="web")
    return app
