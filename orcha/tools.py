"""Pluggable tool registry and four local tools. File traversal uses dir FDs.

No symlink is followed, including during parent-directory races. Agent shell
commands execute only through the Docker sandbox.
"""
import asyncio
import fnmatch
import inspect
import json
import math
import os
import signal
import uuid
from dataclasses import dataclass
from pathlib import Path
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from referencing import Registry as SchemaRegistry

from .permissions import PolicyDenied


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: object
    replay_safe: bool = True
    server: str = ""


def schema(properties=None, required=None):
    return {"type": "object", "properties": properties or {}, "required": required or [], "additionalProperties": False}


STRING = {"type": "string"}


class Registry:
    def __init__(self, daemon):
        self.daemon = daemon
        self.entries = {}

    def add(self, tool):
        if tool.name in self.entries:
            raise ValueError("Duplicate tool: " + tool.name)
        Draft202012Validator.check_schema(tool.parameters)
        # Only local schema references. Never fetch agent/MCP-supplied URLs.
        def check_refs(value):
            if isinstance(value, dict):
                if any(k in value and not value[k].startswith("#") for k in ("$ref", "$dynamicRef")):
                    raise ValueError("Remote JSON Schema references are not allowed")
                for child in value.values():
                    check_refs(child)
            elif isinstance(value, list):
                for child in value:
                    check_refs(child)
        check_refs(tool.parameters)
        self.entries[tool.name] = tool

    def remove_server(self, server):
        for name in [n for n, t in self.entries.items() if t.server == server]:
            del self.entries[name]

    def permitted(self, state, tool):
        return self.daemon.permissions.action(state, tool) != "deny"

    def schemas(self, state):
        return [{"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
                for t in self.entries.values() if self.permitted(state, t)]

    def validate(self, state, name, args):
        tool = self.entries.get(name)
        if not tool or not self.permitted(state, tool):
            self.daemon.permissions.audit(state["id"], "permission_denied", {"tool": name, "reason": "Unavailable or outside permissions"})
            raise PolicyDenied("Tool is unavailable or not allowed: " + name)
        parameters = tool.parameters
        if not isinstance(args, dict) or any(k not in args for k in parameters.get("required", [])):
            raise ValueError("Missing required tool arguments")
        if parameters.get("additionalProperties") is False and set(args) - set(parameters.get("properties", {})):
            raise ValueError("Unknown tool arguments")
        types = {"string": str, "object": dict, "array": list, "number": (int, float), "integer": int, "boolean": bool}
        for key, value in args.items():
            spec = parameters.get("properties", {}).get(key, {})
            declared = spec.get("type")
            expected = types.get(declared) if isinstance(declared, str) else None
            if expected and (not isinstance(value, expected) or spec.get("type") in ("number", "integer") and isinstance(value, bool)):
                raise ValueError("Invalid argument type: " + key)
            if "enum" in spec and value not in spec["enum"]:
                raise ValueError("Invalid argument value: " + key)
        try:
            if len(json.dumps(args, allow_nan=False).encode()) > 2 * 1024 * 1024:
                raise ValueError("Tool arguments exceed 2 MiB")
            Draft202012Validator(parameters, registry=SchemaRegistry()).validate(args)
        except ValidationError as exc:
            raise ValueError("Tool arguments do not match the schema at " + "/".join(map(str, exc.path))) from None

    def unsafe(self, name):
        return not self.entries[name].replay_safe

    async def call(self, agent_id, name, args, operation_id):
        self.validate(self.daemon.store.get("agents", agent_id), name, args)
        self.daemon.permissions.check(agent_id, self.entries[name], args, operation_id, consume=True)
        handler = self.entries[name].handler
        if inspect.iscoroutinefunction(handler):
            return await handler(agent_id, operation_id, **args)
        # State-changing handlers are synchronous and run on the single event loop.
        return handler(agent_id, operation_id, **args)


class Files:
    def __init__(self, root):
        self.root = Path(root).absolute()

    def parent(self, path, create=False):
        path = Path(path)
        if path.is_absolute():
            try:
                path = path.relative_to(self.root)
            except ValueError:
                raise PermissionError("Path is outside the agent working directory")
        parts = path.parts
        if not parts or any(p in ("..", "") for p in parts):
            raise PermissionError("Invalid path or parent traversal")
        fd = os.open(str(self.root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts[:-1]:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                        os.fsync(fd)
                    except FileExistsError:
                        pass
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            return fd, parts[-1]
        except BaseException:
            os.close(fd)
            raise

    def read(self, path):
        parent, name = self.parent(path)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                import stat
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise PermissionError("Only regular files with one hard link can be read")
                data = stream.read(65537)
            return {"text": data[:65536].decode("utf-8", errors="replace"), "truncated": len(data) > 65536}
        finally:
            os.close(parent)

    def write(self, path, content, limit=1024 * 1024):
        data = content if isinstance(content, bytes) else content.encode()
        if len(data) > limit:
            raise ValueError(f"write_file limit is {limit // (1024 * 1024)} MiB")
        parent, name = self.parent(path, create=True)
        temp = ".orcha-" + uuid.uuid4().hex
        try:
            if os.path.islink(self.root / path):
                raise PermissionError("Symlink targets are forbidden")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
            return {"path": path, "bytes": len(data)}
        finally:
            try:
                os.unlink(temp, dir_fd=parent)
            except FileNotFoundError:
                pass
            os.close(parent)

    def upload(self, filename, data, limit=10 * 1024 * 1024):
        """Save an operator attachment under uploads/ without overwriting anything."""
        import re
        name = re.sub(r"[^A-Za-z0-9._ -]", "_", Path(str(filename)).name).strip(" .")[:120] or "attachment"
        if len(data) > limit:
            raise ValueError(f"Attachments are limited to {limit // (1024 * 1024)} MiB each")
        stem, dot, ext = name.rpartition(".") if "." in name[1:] else (name, "", "")
        for n in range(1000):
            candidate = "uploads/" + (name if n == 0 else f"{stem} ({n}){dot}{ext}")
            try:
                parent, leaf = self.parent(candidate)
                try:
                    os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                    continue
                except FileNotFoundError:
                    break
                finally:
                    os.close(parent)
            except FileNotFoundError:
                break  # uploads/ does not exist yet
        else:
            raise ValueError("Too many files with this name")
        return self.write(candidate, data, limit)

    def raw(self, path, limit=32 * 1024 * 1024):
        """Bytes of one regular file in the workspace, for operator download."""
        import stat
        parent, name = self.parent(path)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise PermissionError("Only regular files with one hard link can be read")
                if info.st_size > limit:
                    raise ValueError(f"Artifact exceeds the {limit // (1024 * 1024)} MiB download limit")
                return stream.read(limit + 1)[:limit]
        finally:
            os.close(parent)

    def listing(self, limit=2000):
        """Regular files the agent produced in its workspace, newest first. Symlinks are skipped."""
        import stat
        entries, scanned, truncated = [], 0, False
        for directory, dirs, names, fd in os.fwalk(self.root, follow_symlinks=False):
            dirs.sort()
            for name in sorted(names):
                scanned += 1
                if scanned > 10000 or len(entries) >= limit:
                    truncated = True
                    break
                if name.startswith(".orcha-"):
                    continue  # in-progress atomic write
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                path = str((Path(directory) / name).relative_to(self.root))
                entries.append({"path": path, "bytes": info.st_size, "modified": info.st_mtime, "uploaded": path.startswith("uploads/")})
            if truncated:
                break
        entries.sort(key=lambda e: (-e["modified"], e["path"]))
        return {"artifacts": entries, "truncated": truncated}

    def search(self, query, pattern="*", limit=100):
        limit = max(1, min(limit, 500))
        matches, scanned = [], 0
        for directory, dirs, names in os.walk(self.root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not (Path(directory) / d).is_symlink())
            for name in sorted(names):
                scanned += 1
                if scanned > 10000:
                    return {"matches": matches, "truncated": True}
                path = str((Path(directory) / name).relative_to(self.root))
                if not fnmatch.fnmatch(path, pattern):
                    continue
                try:
                    for line, text in enumerate(self.read(path)["text"].splitlines(), 1):
                        if query in text:
                            matches.append({"path": path, "line": line, "text": text[:1000]})
                            if len(matches) == limit:
                                return {"matches": matches, "truncated": True}
                except (OSError, PermissionError):
                    continue
        return {"matches": matches, "truncated": False}


async def run_process(command, cwd, timeout=60, env=None):
    if not math.isfinite(float(timeout)):
        raise ValueError("Timeout must be finite")
    timeout = max(0.1, min(float(timeout), 300))
    from .sandbox import clean_environment
    argv = ["/bin/sh", "-c", command] if isinstance(command, str) else command
    process = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd), env=clean_environment() if env is None else env,
                                                  stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                  start_new_session=True)
    async def drain(stream):
        result, total = bytearray(), 0
        while True:
            chunk = await stream.read(8192)
            if not chunk:
                return {"text": result.decode(errors="replace"), "truncated": total > 65536}
            total += len(chunk)
            result.extend(chunk[:max(0, 65536 - len(result))])
    readers = [asyncio.create_task(drain(process.stdout)), asyncio.create_task(drain(process.stderr))]
    try:
        async def collect():
            await process.wait()
            return await asyncio.gather(*readers)
        stdout, stderr = await asyncio.wait_for(collect(), timeout)
        return {"exit_code": process.returncode, "stdout": stdout, "stderr": stderr}
    finally:
        # Kill descendants too, including a command that backgrounds its children.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


def install_local(registry):
    def files(agent):
        return Files(registry.daemon.workdir(agent))
    async def read(agent, op, path):
        return await asyncio.to_thread(files(agent).read, path)
    async def write(agent, op, path, content):
        return await asyncio.to_thread(files(agent).write, path, content)
    async def search(agent, op, query, pattern="*", limit=100):
        return await asyncio.to_thread(files(agent).search, query, pattern, limit)
    async def shell(agent, op, command, timeout=60):
        return await registry.daemon.sandbox.run(agent, op, command, timeout)
    registry.add(Tool("read_file", "Read UTF-8 text within your working directory (64 KiB maximum).", schema({"path": STRING}, ["path"]), read))
    registry.add(Tool("write_file", "Atomically replace a file within your working directory.", schema({"path": STRING, "content": STRING}, ["path", "content"]), write, False))
    registry.add(Tool("search_files", "Search file contents in your working directory; returns paths and line numbers.", schema({"query": STRING, "pattern": STRING, "limit": {"type": "integer"}}, ["query"]), search))
    registry.add(Tool("run_shell", "Run a command in an isolated container at /workspace. No network or host files; time and resource limits apply.", schema({"command": STRING, "timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 300}}, ["command"]), shell, False))
