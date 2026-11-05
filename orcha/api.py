import asyncio
import hmac
import ipaddress
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .daemon import Daemon
from .model import discover_models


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


class PermissionSelection(Command):
    permissions: dict


class Message(Command):
    text: str = Field(min_length=1, max_length=100000)


class Answer(Message):
    action: Optional[str] = None
    request_id: Optional[str] = None


class ModelSelection(Command):
    model: str = Field(min_length=1, max_length=256)


class Workflow(Command):
    id: str
    owner: str
    steps: list
    edges: list = Field(default_factory=list)


class Decision(Command):
    decision: str
    reason: str = ""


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
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data:; frame-ancestors 'none'"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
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
        return app.state.daemon.spawn(**command.model_dump())

    @app.post("/api/agents/{agent_id}/message")
    async def message(agent_id: str, command: Message):
        return app.state.daemon.message(agent_id, command.text)

    @app.post("/api/agents/{agent_id}/wake")
    async def wake(agent_id: str):
        return app.state.daemon.wake_agent(agent_id)

    @app.post("/api/agents/{agent_id}/model")
    async def set_model(agent_id: str, command: ModelSelection):
        return app.state.daemon.set_model(agent_id, command.model)

    @app.post("/api/agents/{agent_id}/stop")
    async def stop(agent_id: str):
        return await app.state.daemon.stop(agent_id)

    @app.post("/api/agents/{agent_id}/answer")
    async def answer(agent_id: str, command: Answer):
        return app.state.daemon.answer(agent_id, command.text, command.action, command.request_id)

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
