"""MCP stdio: newline-delimited JSON-RPC, initialization, discovery and calls."""
import asyncio
import json
import os
import re
import signal
from collections import deque

from .tools import Tool
from .sandbox import clean_environment


class MCPError(RuntimeError):
    pass


class StdioClient:
    def __init__(self, config):
        self.config = config
        self.timeout = config.get("timeout", 30)
        self.process = None
        self.pending = {}
        self.next_id = 0
        self.tasks = []
        self.stderr = deque(maxlen=100)
        self.write_lock = asyncio.Lock()
        self.failure = None

    async def start(self):
        if self.config.get("trusted") is not True:
            raise MCPError("MCP is a host process. Set trusted=true in operator config after reviewing the server and its access.")
        self.process = await asyncio.create_subprocess_exec(
            self.config["command"], *self.config.get("args", []),
            cwd=self.config.get("cwd"), env=clean_environment(self.config.get("env", {})),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=2 * 1024 * 1024, start_new_session=True)
        self.tasks = [asyncio.create_task(self.read()), asyncio.create_task(self.read_stderr())]
        result = await self.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "orcha", "version": "0.1.0"}})
        if result.get("protocolVersion") not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
            raise MCPError("Unsupported MCP protocol version")
        await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools, cursor, seen = [], None, set()
        for _ in range(100):
            page = await self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(page.get("tools", []))
            cursor = page.get("nextCursor")
            if not cursor:
                return tools
            if cursor in seen:
                raise MCPError("Repeated tools/list cursor")
            seen.add(cursor)
        raise MCPError("Too many tools/list pages")

    async def send(self, message):
        async with self.write_lock:
            if self.failure:
                raise MCPError(self.failure)
            if not self.process or self.process.returncode is not None:
                raise MCPError("MCP server is not running")
            self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            await asyncio.wait_for(self.process.stdin.drain(), self.timeout)

    async def request(self, method, params):
        self.next_id += 1
        key = self.next_id
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        try:
            await self.send({"jsonrpc": "2.0", "id": key, "method": method, "params": params})
            return await asyncio.wait_for(future, self.timeout)
        except asyncio.TimeoutError as exc:
            raise MCPError(f"MCP {method} timed out; its effects may be unknown") from exc
        finally:
            self.pending.pop(key, None)
            if not future.done():
                future.cancel()

    async def read(self):
        try:
            while True:
                line = await self.process.stdout.readline()
                if not line:
                    raise MCPError("MCP server closed stdout")
                message = json.loads(line)
                if message.get("jsonrpc") != "2.0":
                    raise MCPError("Invalid JSON-RPC version")
                if "method" in message:
                    if "id" in message:
                        reply = {"jsonrpc": "2.0", "id": message["id"]}
                        if message["method"] == "ping":
                            reply["result"] = {}
                        else:
                            reply["error"] = {"code": -32601, "message": "Client capability not supported"}
                        await self.send(reply)
                    continue
                future = self.pending.get(message.get("id"))
                if future and not future.done():
                    if "error" in message:
                        future.set_exception(MCPError(str(message["error"])))
                    elif "result" in message:
                        future.set_result(message["result"])
                    else:
                        future.set_exception(MCPError("Response has no result"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failure = str(exc)
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(MCPError(str(exc)))

    async def read_stderr(self):
        while True:
            chunk = await self.process.stderr.read(4096)
            if not chunk:
                return
            self.stderr.append(chunk.decode(errors="replace"))

    async def close(self):
        if self.process:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                await asyncio.wait_for(self.process.wait(), 2)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await self.process.wait()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


class MCPManager:
    def __init__(self, daemon):
        self.daemon = daemon
        self.clients, self.errors = {}, {}

    async def start(self):
        async def connect(name, config):
            client = self.clients[name] = StdioClient(config)
            try:
                discovered = await client.start()
                entries = []
                for remote in discovered:
                    tool_name = "mcp_" + name + "_" + remote["name"]
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tool_name):
                        raise MCPError("Invalid or overlong MCP tool name: " + tool_name)
                    def handler_for(remote_name):
                        async def call(agent, op, **arguments):
                            return await client.request("tools/call", {"name": remote_name, "arguments": arguments})
                        return call
                    entries.append(Tool(tool_name, remote.get("description", tool_name), remote["inputSchema"], handler_for(remote["name"]), False, name))
                if len({t.name for t in entries}) != len(entries) or any(t.name in self.daemon.tools.entries for t in entries):
                    raise MCPError("Duplicate MCP tool names")
                for entry in entries:
                    self.daemon.tools.add(entry)
            except Exception as exc:
                self.errors[name] = f"{type(exc).__name__}: {exc}"
                await client.close()
        await asyncio.gather(*(connect(name, config) for name, config in self.daemon.config.mcp_servers.items()))

    async def close(self):
        await asyncio.gather(*(client.close() for client in self.clients.values()))
