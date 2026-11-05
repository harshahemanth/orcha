"""Disposable Docker command sandboxes. No host-shell fallback, no implicit pulls."""
import asyncio
import hashlib
import math
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from .permissions import PolicyDenied

DEFAULT_SANDBOX = {"image": "python:3.12-alpine", "memory_mb": 256, "cpus": 1, "pids": 64, "timeout": 60}


def sandbox_config(value=None):
    value = value or {}
    if not isinstance(value, dict) or set(value) - set(DEFAULT_SANDBOX):
        raise ValueError("Unknown sandbox configuration")
    cfg = {**DEFAULT_SANDBOX, **value}
    if not isinstance(cfg["image"], str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@-]{0,255}", cfg["image"]):
        raise ValueError("Invalid sandbox image")
    for key, low, high in (("memory_mb", 32, 8192), ("cpus", 0.1, 8), ("pids", 8, 512), ("timeout", 0.1, 300)):
        number = cfg[key]
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or not low <= number <= high:
            raise ValueError("Invalid sandbox limit: " + key)
    if not isinstance(cfg["memory_mb"], int) or not isinstance(cfg["pids"], int):
        raise ValueError("memory_mb and pids must be integers")
    return cfg


def clean_environment(extra=None):
    # Deliberately exclude API keys, bearer tokens, proxies, SSH agents, Python/Node
    # injection variables and shell startup hooks. Explicit server env is operator-owned.
    env = {"PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8"}
    if os.environ.get("HOME"):
        env["HOME"] = os.environ["HOME"]  # Docker context / explicit trusted MCP startup only
    return {**env, **(extra or {})}


class Sandbox:
    def __init__(self, daemon):
        self.daemon = daemon
        self.config = sandbox_config(daemon.config.sandbox)
        self.docker = shutil.which("docker")
        self.label = "orcha.instance=" + hashlib.sha256(str(daemon.store.root).encode()).hexdigest()[:20]
        self.status = {"backend": "docker", "available": False, "image": self.config["image"], "reason": "Not checked yet"}
        self.image_id = None
        self.active_agents = set()
        self.endpoint = None
        # Docker can inject proxy credentials from ~/.docker/config.json even
        # with a clean process environment. Use an empty client config for runs.
        self.client_dir = tempfile.TemporaryDirectory(prefix="orcha-docker-client-")

    async def control(self, *args):
        from .tools import run_process
        if not self.docker:
            raise PolicyDenied("Docker is not installed. Isolated shell execution is unavailable.")
        connection = ["--host", self.endpoint, "--config", self.client_dir.name] if self.endpoint and args[0] != "context" else []
        return await run_process([self.docker, *connection, *args], self.daemon.store.root, timeout=10, env=clean_environment())

    async def start(self, cleanup=True):
        if not cleanup and self.active_agents:
            raise ValueError("Wait for running sandbox commands to finish before refreshing")
        try:
            # Only a local context: volume paths and isolation checks refer to this machine.
            context = await self.control("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
            if context["exit_code"] or not context["stdout"]["text"].strip().startswith("unix://"):
                raise PolicyDenied("A local Docker context using a Unix socket is required")
            self.endpoint = context["stdout"]["text"].strip()
            old = await self.control("ps", "-aq", "--filter", "label=" + self.label)
            if old["exit_code"]:
                raise PolicyDenied("Docker is not running. Start Docker, then refresh sandbox status.")
            for container in old["stdout"]["text"].split() if cleanup else []:
                if not re.fullmatch(r"[0-9a-f]{12,64}", container):
                    raise PolicyDenied("Invalid Docker container identity")
                removed = await self.control("rm", "-f", container)
                if removed["exit_code"]:
                    raise PolicyDenied("Could not clean up an interrupted agent sandbox")
            image = await self.control("image", "inspect", "--format", "{{.Id}}", self.config["image"])
            if image["exit_code"] or not re.fullmatch(r"sha256:[0-9a-f]{64}", image["stdout"]["text"].strip()):
                raise PolicyDenied("Sandbox image is not installed. Install the configured image, then refresh sandbox status.")
            self.image_id = image["stdout"]["text"].strip()
            self.status.update(available=True, reason=None)
        except (OSError, asyncio.TimeoutError, PolicyDenied) as exc:
            self.image_id = None
            self.status.update(available=False, reason=str(exc) or "Docker check timed out")

    def argv(self, name, workdir, command, read_only=False):
        cfg = self.config
        root = Path(workdir)
        if root.is_symlink() or not root.is_dir() or "," in str(root):
            raise PolicyDenied("Invalid agent workspace mount")
        # Pre-existing host aliases must not turn a confined mount into a way to
        # modify another inode or connect to a host service through a Unix socket.
        count = 0
        for directory, dirs, files, fd in os.fwalk(root, follow_symlinks=False):
            for entry in dirs + files:
                count += 1
                if count > 10000:
                    raise PolicyDenied("Workspace exceeds the 10,000-entry sandbox inspection limit")
                info = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_nlink != 1 or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                    raise PolicyDenied("Remove hard links and special files from the workspace before running commands")
        mount = "type=bind,source=" + str(root.resolve()) + ",target=/workspace" + (",readonly" if read_only else "")
        # Run by immutable inspected ID, override image entrypoint, and never pass
        # host secrets or user-supplied Docker flags. Docker's default seccomp stays on.
        return [self.docker, "--host", self.endpoint, "--config", self.client_dir.name, "run", "--rm", "--pull=never", "--name", name, "--label", self.label,
                "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                "--user", f"{max(1, os.getuid())}:{max(1, os.getgid())}", "--no-healthcheck", "--pids-limit", str(cfg["pids"]),
                "--memory", f"{cfg['memory_mb']}m", "--memory-swap", f"{cfg['memory_mb']}m", "--cpus", str(cfg["cpus"]),
                "--ulimit", "nofile=256:256", "--ulimit", "core=0:0", "--init", "--log-driver=none",
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m,mode=1777", "--mount", mount,
                "--workdir", "/workspace", "--env", "HOME=/tmp", "--env", "TMPDIR=/tmp",
                "--entrypoint", "/bin/sh", self.image_id, "-c", command]

    async def run(self, agent, operation, command, timeout=60):
        from .tools import run_process
        if not self.status["available"]:
            raise PolicyDenied(self.status["reason"])
        if agent in self.active_agents:
            raise PolicyDenied("This agent already has a command running; retry after it finishes")
        if not isinstance(command, str) or len(command.encode()) > 32768:
            raise ValueError("Shell command limit is 32 KiB")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid shell timeout")
        name = "orcha-" + hashlib.sha256((self.label + operation).encode()).hexdigest()[:32]
        state = self.daemon.store.get("agents", agent)
        argv = self.argv(name, self.daemon.workdir(agent), command, self.daemon.permissions.read_only(state))
        self.active_agents.add(agent)
        try:
            return await run_process(argv, self.daemon.workdir(agent), min(timeout, self.config["timeout"]), env=clean_environment())
        finally:
            # Docker CLI termination alone does not terminate the container.
            try:
                result = await self.control("rm", "-f", name)
                if result["exit_code"] and "No such container" not in result["stderr"]["text"]:
                    raise PolicyDenied("Could not confirm sandbox cleanup")
            except (OSError, asyncio.TimeoutError, PolicyDenied) as exc:
                self.status.update(available=False, reason="Sandbox cleanup failed; restart Docker and the daemon before running more commands.")
                raise RuntimeError(self.status["reason"]) from exc
            finally:
                self.active_agents.discard(agent)
