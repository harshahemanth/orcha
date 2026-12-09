"""MCP stdio: newline-delimited JSON-RPC, initialization, discovery and calls."""
import asyncio
import json
import os
import re
import shlex
import shutil
import signal
from collections import deque

from .tools import Tool
from .sandbox import clean_environment


class MCPError(RuntimeError):
    pass


INSTALL_HINTS = {
    "npx": "Install Node.js (https://nodejs.org or `brew install node`).",
    "node": "Install Node.js (https://nodejs.org or `brew install node`).",
    "uvx": "Install uv: `brew install uv` (or see https://docs.astral.sh/uv/).",
    "uv": "Install uv: `brew install uv` (or see https://docs.astral.sh/uv/).",
    "docker": "Install and start Docker Desktop.",
    "python3": "Install Python 3.",
}


def search_path():
    """Directories to find a server's launcher: the operator's own PATH (nvm, pyenv, ...) plus the usual system ones."""
    from .sandbox import clean_environment
    parts = (os.environ.get("PATH", "") + os.pathsep + clean_environment()["PATH"]).split(os.pathsep)
    return os.pathsep.join(dict.fromkeys(p for p in parts if p))


def resolve(command):
    found = command if os.path.isabs(command) and os.access(command, os.X_OK) else shutil.which(command, path=search_path())
    if not found:
        hint = INSTALL_HINTS.get(os.path.basename(command), "Check the command name, or use its full path.")
        raise MCPError(f"`{command}` was not found on this computer. {hint}")
    return found


def launch(config):
    """Resolve the launcher and give the server a PATH that includes it (npx needs node beside it)."""
    command = resolve(config["command"])
    env = clean_environment(config.get("env", {}))
    if "PATH" not in (config.get("env") or {}):
        env["PATH"] = os.pathsep.join(dict.fromkeys([os.path.dirname(command)] + search_path().split(os.pathsep)))
    return command, env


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
        command, env = launch(self.config)
        self.process = await asyncio.create_subprocess_exec(
            command, *self.config.get("args", []),
            cwd=self.config.get("cwd"), env=env,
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


SERVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")


def server_config(value):
    """Validate an operator-supplied stdio MCP server definition."""
    if not isinstance(value, dict) or set(value) - {"command", "args", "env", "cwd", "timeout", "trusted"}:
        raise ValueError("MCP server needs command, and optionally args, env, cwd and timeout")
    if not isinstance(value.get("command"), str) or not value["command"].strip():
        raise ValueError("MCP server command is required")
    args = value.get("args") or []
    if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
        raise ValueError("MCP args must be a list of strings")
    env = value.get("env") or {}
    if isinstance(env, dict):
        env = {k: str(v).lower() if isinstance(v, bool) else str(v) if isinstance(v, (int, float)) else v for k, v in env.items()}
    if not isinstance(env, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in env.items()):
        raise ValueError("MCP env must map names to string values")
    if value.get("cwd") is not None and not isinstance(value["cwd"], str):
        raise ValueError("MCP cwd must be a path")
    timeout = value.get("timeout", 30)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 300:
        raise ValueError("MCP timeout must be 1–300 seconds")
    if value.get("trusted") is not True:
        raise ValueError("Confirm that you trust this MCP server: it runs on this computer with your user's access")
    return {"command": value["command"].strip(), "args": args, "env": env, "cwd": value.get("cwd") or None, "timeout": timeout, "trusted": True}


REMOTE_HINT = "Remote MCP servers (a URL) aren't supported yet. Use a server that runs as a local command (stdio)."
IGNORED_KEYS = {"type", "transport", "disabled", "autoApprove", "alwaysAllow", "description", "name"}

PRESETS = [
    {"id": "filesystem", "name": "Filesystem", "description": "Read and write files in a folder you choose.",
     "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "{folder}"],
     "inputs": [{"key": "folder", "label": "Folder the server may access", "placeholder": "~/Documents/notes"}]},
    {"id": "fetch", "name": "Fetch", "description": "Fetch web pages as text, giving agents read access to the web.",
     "command": "uvx", "args": ["mcp-server-fetch"], "inputs": []},
    {"id": "memory", "name": "Memory", "description": "A persistent knowledge graph agents can store facts in and query.",
     "command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"], "inputs": []},
    {"id": "sequential-thinking", "name": "Sequential thinking", "description": "Structured step-by-step reasoning for hard problems.",
     "command": "npx", "args": ["-y", "@modelcontextprotocol/server-sequential-thinking"], "inputs": []},
    {"id": "git", "name": "Git", "description": "Read history, diffs and status of a local Git repository.",
     "command": "uvx", "args": ["mcp-server-git", "--repository", "{repository}"],
     "inputs": [{"key": "repository", "label": "Repository folder", "placeholder": "~/projects/my-repo"}]},
    {"id": "time", "name": "Time", "description": "Current time and time-zone conversions.",
     "command": "uvx", "args": ["mcp-server-time"], "inputs": []},
]


def presets():
    result = []
    for preset in PRESETS:
        try:
            resolve(preset["command"])
            ready, hint = True, None
        except MCPError:
            ready, hint = False, INSTALL_HINTS.get(preset["command"])
        result.append({**preset, "ready": ready, "install_hint": hint})
    return result


def slug(text):
    text = re.sub(r"^@[^/]+/", "", str(text)).split("/")[-1]
    text = re.sub(r"\.(js|py|ts)$", "", text)
    text = re.sub(r"^(mcp[-_]server[-_]|server[-_])|([-_]mcp[-_]server|[-_]mcp)$", "", text)
    text = re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-_")
    return (text or "server")[:32]


def from_command_line(line):
    parts = shlex.split(line)
    if not parts:
        raise ValueError("Paste a command or an MCP JSON config")
    env = {}
    while parts and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", parts[0]):
        key, value = parts.pop(0).split("=", 1)
        env[key] = value
    if not parts:
        raise ValueError("The command line has no program to run")
    command, args = parts[0], parts[1:]
    package = next((a for a in args if not a.startswith(("-", "/", "~", "./", "../"))), None)
    return {slug(package or os.path.basename(command)): {"command": command, "args": args, "env": env}}


def parse_import(text):
    """Accepts Claude Desktop/Cursor `mcpServers`, VS Code `servers`, a name->config map, one config, or a command line."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Paste a command or an MCP JSON config")
    if text[0] not in "{[":
        return from_command_line(text)
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"That isn't valid JSON: {exc}") from None
    if isinstance(value, dict) and isinstance(value.get("mcpServers"), dict):
        value = value["mcpServers"]
    elif isinstance(value, dict) and isinstance(value.get("servers"), dict):
        value = value["servers"]
    elif isinstance(value, dict) and ("command" in value or "url" in value):
        value = {slug(next((a for a in value.get("args", []) if isinstance(a, str) and not a.startswith("-")), value.get("command", "server"))): value}
    if not isinstance(value, dict) or not value or not all(isinstance(v, dict) for v in value.values()):
        raise ValueError("Expected an object of servers, like {\"mcpServers\": {\"name\": {\"command\": ...}}}")
    servers = {}
    for name, config in value.items():
        if "url" in config or config.get("type") in ("http", "sse", "streamable-http"):
            raise ValueError(f"{name}: {REMOTE_HINT}")
        clean = {k: v for k, v in config.items() if k not in IGNORED_KEYS}
        servers[slug(name)] = clean
    return servers


class MCPManager:
    def __init__(self, daemon):
        self.daemon = daemon
        self.clients, self.errors, self.tool_counts = {}, {}, {}
        self.path = daemon.store.root / "mcp_servers.json"
        self.added = self.load_added()

    def load_added(self):
        try:
            value = json.loads(self.path.read_text())
            return {k: v for k, v in value.items() if isinstance(v, dict)} if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_added(self):
        from .store import atomic_json
        atomic_json(self.path, self.added)

    def configs(self):
        return {**self.added, **self.daemon.config.mcp_servers}

    def config_for(self, name):
        return self.configs().get(name)

    def status(self):
        return [{"name": name, "source": "config" if name in self.daemon.config.mcp_servers else "added",
                 "command": " ".join([config.get("command", "")] + list(config.get("args", []))),
                 "connected": name in self.clients and name not in self.errors, "error": self.errors.get(name),
                 "tools": sorted(t.name for t in self.daemon.tools.entries.values() if t.server == name)}
                for name, config in sorted(self.configs().items())]

    async def connect(self, name, config):
        client = self.clients[name] = StdioClient(config)
        self.errors.pop(name, None)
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

    async def start(self):
        await asyncio.gather(*(self.connect(name, config) for name, config in self.configs().items()))

    async def add_server(self, name, config):
        if not isinstance(name, str) or not SERVER_NAME.fullmatch(name):
            raise ValueError("MCP server name: 1–32 letters, digits, _ or -, starting with a letter or digit")
        if name in self.configs():
            raise ValueError("An MCP server with that name already exists")
        config = server_config(config)
        try:
            resolve(config["command"])
        except MCPError as exc:
            raise ValueError(str(exc)) from None
        self.added[name] = config
        self.save_added()
        await self.connect(name, config)
        return next(s for s in self.status() if s["name"] == name)

    async def import_servers(self, text, trusted):
        """Add every server in a pasted config. Returns one result per server; one failure doesn't stop the rest."""
        results = []
        for name, config in parse_import(text).items():
            base, n = name, 2
            while name in self.configs():
                name = f"{base[:29]}-{n}"
                n += 1
            try:
                server = await self.add_server(name, {**config, "trusted": trusted})
                results.append({"name": name, "ok": not server["error"], "error": server["error"], "tools": server["tools"]})
            except (ValueError, MCPError) as exc:
                results.append({"name": name, "ok": False, "error": str(exc), "tools": []})
        return results

    async def add_preset(self, preset_id, inputs, trusted):
        preset = next((p for p in PRESETS if p["id"] == preset_id), None)
        if not preset:
            raise KeyError(preset_id)
        values = {}
        for spec in preset["inputs"]:
            value = str((inputs or {}).get(spec["key"], "")).strip()
            if not value:
                raise ValueError(f"{preset['name']} needs: {spec['label']}")
            values[spec["key"]] = os.path.expanduser(value)
        args = [a.format(**values) for a in preset["args"]]
        name, n = preset["id"], 2
        while name in self.configs():
            name = f"{preset['id']}-{n}"
            n += 1
        return await self.add_server(name, {"command": preset["command"], "args": args, "trusted": trusted})

    async def remove_server(self, name):
        if name in self.daemon.config.mcp_servers:
            raise ValueError("This server is defined in config.json; remove it there")
        if name not in self.added:
            raise KeyError(name)
        client = self.clients.pop(name, None)
        self.daemon.tools.remove_server(name)
        self.errors.pop(name, None)
        del self.added[name]
        self.save_added()
        if client:
            await client.close()
        return {"name": name, "removed": True}

    async def close(self):
        await asyncio.gather(*(client.close() for client in self.clients.values()))
