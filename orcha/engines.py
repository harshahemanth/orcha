"""External agent engines: run a local coding agent CLI (Claude Code) as an Orcha agent.

The CLI runs headless in the agent's working directory under the operator's own
login. Orcha streams its output, records each run as a turn, and answers its
permission prompts through the Approvals page via a small stdio MCP bridge.
"""
import asyncio
import json
import os
import shutil
import signal
import sys
import uuid
from pathlib import Path

CLAUDE_MODELS = [
    {"id": "", "label": "Claude Code default"},
    {"id": "fable", "label": "Fable (latest)"},
    {"id": "opus", "label": "Opus (latest)"},
    {"id": "sonnet", "label": "Sonnet (latest)"},
    {"id": "haiku", "label": "Haiku (latest)"},
]
READ_TOOLS = ["Read", "Glob", "Grep", "WebSearch", "WebFetch", "TodoWrite"]
WRITE_TOOLS = ["Edit", "Write", "NotebookEdit"]
MAX_RUN_SECONDS = 2 * 3600
ENGINE_PROMPT = """You are running as an agent inside Orcha, a local multi-agent workspace.
Your working directory is your workspace: files you create there are shown to the
operator as artifacts. Messages arrive as "[sender] text". Reply with a clear final
answer for the operator. Tools that change things may wait for the operator's approval.
"""


CODEX_MODELS = [{"id": "", "label": "Codex default"}]
ENGINES = {"claude-code": {"name": "Claude Code", "command": "claude", "models": CLAUDE_MODELS,
                           "efforts": ["low", "medium", "high", "xhigh", "max"]},
           "codex": {"name": "Codex", "command": "codex", "models": CODEX_MODELS,
                     "efforts": ["low", "medium", "high", "xhigh"]}}


def find_engine(config, engine):
    from .mcp import search_path
    command = (config.engines.get(engine) or {}).get("command") or ENGINES[engine]["command"]
    return command if os.path.isabs(command) and os.access(command, os.X_OK) else shutil.which(command, path=search_path())


def find_claude(config):
    return find_engine(config, "claude-code")


async def engine_status(config, engine="claude-code"):
    path = find_engine(config, engine)
    status = {"id": engine, "name": ENGINES[engine]["name"], "installed": bool(path), "path": path, "version": None, "models": ENGINES[engine]["models"], "efforts": ENGINES[engine]["efforts"]}
    if path:
        try:
            process = await asyncio.create_subprocess_exec(path, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(process.communicate(), 10)
            status["version"] = out.decode(errors="replace").strip().splitlines()[0] if out else None
        except (OSError, asyncio.TimeoutError, IndexError):
            pass
    return status


def permission_args(policy, mode_name):
    """Map Orcha permissions onto Claude Code's tools and permission mode."""
    tools = list(READ_TOOLS)
    if policy["files"] == "read-write":
        tools += WRITE_TOOLS
    if policy["shell"] != "deny":
        tools.append("Bash")
    if mode_name == "read-only" or policy["files"] == "read-only":
        mode = "default"          # Only read tools are available at all.
    elif mode_name == "ask":
        mode = "default"          # Edits and commands each ask the operator.
    else:
        mode = "acceptEdits"      # Edits inside the workspace are automatic; commands and web ask.
    return ["--tools", ",".join(tools), "--permission-mode", mode]


def build_argv(daemon, state, prompt, secret):
    from .insights import permission_mode
    path = find_claude(daemon.config)
    if not path:
        raise RuntimeError("Claude Code is not installed. Install it from https://claude.com/claude-code, then wake the agent.")
    policy = daemon.permissions.public(state)["policy"]
    bridge = {"mcpServers": {"orcha": {"command": sys.executable, "args": [str(Path(__file__).with_name("approval_mcp.py"))],
                                       "env": {"ORCHA_URL": daemon.local_url(), "ORCHA_AGENT": state["id"], "ORCHA_SECRET": secret}}}}
    argv = [path, "-p", prompt, "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--restricted", "--strict-mcp-config", "--mcp-config", json.dumps(bridge),
            "--permission-prompt-tool", "mcp__orcha__approve",
            "--append-system-prompt", ENGINE_PROMPT + ("\nYour role:\n" + state["prompt"] if state["prompt"] else "")]
    argv += permission_args(policy, permission_mode(policy))
    budget = budget_status(state)
    if budget["unit"] == "usd" and budget["remaining"] is not None:
        argv += ["--max-budget-usd", f"{max(budget['remaining'], 0.01):.4f}"]
    model = (state.get("model") or {}).get("model") or daemon.engine_defaults.get(state.get("engine"))
    if model:
        argv += ["--model", model]
    if state.get("effort"):
        argv += ["--effort", state["effort"]]
    session = state.get("cli_session")
    argv += ["--resume", session] if session else ["--session-id", state.get("cli_next_session") or str(uuid.uuid4())]
    return argv


def child_env():
    env = {k: v for k, v in os.environ.items() if k not in ("ORCHA_TOKEN",)}
    from .mcp import search_path
    env["PATH"] = search_path()
    return env


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return json.dumps(content)[:4000]


async def run_claude(runner, state, prompt, secret):
    """Run one Claude Code turn. Returns (messages, outcome) where messages follow Orcha's turn format."""
    daemon = runner.daemon
    argv = build_argv(daemon, state, prompt, secret)
    process = await asyncio.create_subprocess_exec(*argv, cwd=str(daemon.workdir(state["id"])), env=child_env(),
                                                   stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024, start_new_session=True)
    runner.cli_started = True
    messages, pending_tools, result, stderr = [], {}, None, bytearray()

    async def drain_stderr():
        while chunk := await process.stderr.read(4096):
            stderr.extend(chunk[:max(0, 8192 - len(stderr))])

    async def read():
        nonlocal result
        text_so_far = ""
        await runner.emit("stream_start", {"attempt": 0})
        while line := await process.stdout.readline():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                session = event.get("session_id")
                runner.update("cli_session", lambda s: s.update(cli_session=session, cli_next_session=None,
                                                                cli_tools=event.get("tools") or [], cli_model=event.get("model")))
            elif kind == "stream_event":
                delta = (event.get("event") or {}).get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    text_so_far += delta["text"]
                    await runner.emit("token", {"text": delta["text"]})
            elif kind == "assistant" and not event.get("parent_tool_use_id"):
                blocks = (event.get("message") or {}).get("content") or []
                calls = [b for b in blocks if b.get("type") == "tool_use"]
                text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
                if calls:
                    for call in calls:
                        pending_tools[call["id"]] = (call["name"], call.get("input") or {})
                    messages.append({"role": "assistant", "content": text,
                                     "tool_calls": [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c.get("input") or {})}} for c in calls]})
                    await runner.emit("stream_start", {"attempt": 0})
                    text_so_far = ""
            elif kind == "user" and not event.get("parent_tool_use_id"):
                for block in (event.get("message") or {}).get("content") or []:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    name, args = pending_tools.pop(block.get("tool_use_id"), ("tool", {}))
                    output = text_of(block.get("content"))
                    record = {"input": args, "output": output[:4000], "truncated": len(output) > 4000}
                    if block.get("is_error"):
                        record["error"] = output[:1000]
                    messages.append({"role": "tool", "tool_call_id": block.get("tool_use_id"), "content": json.dumps(record, ensure_ascii=False)})
                    await runner.emit("tool_result", {"name": name, "result": record})
            elif kind == "result":
                result = event

    stderr_task = asyncio.create_task(drain_stderr())
    try:
        await asyncio.wait_for(read(), MAX_RUN_SECONDS)
        await process.wait()
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                await asyncio.wait_for(process.wait(), 5)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
        stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)

    if result is None:
        detail = stderr.decode(errors="replace").strip()[-500:]
        if state.get("cli_session") and "No conversation found" in detail:
            runner.update("cli_session_reset", lambda s: s.update(cli_session=None))
        raise RuntimeError(f"Claude Code exited without a result (code {process.returncode}). {detail}".strip())
    final = result.get("result") or ""
    if "budget" in str(result.get("subtype", "")):
        messages.append({"role": "assistant", "content": final or "Stopped: this agent reached its budget during the run."})
        return messages, {**usage_summary(result), "budget_stopped": True}
    if result.get("is_error") or str(result.get("subtype", "")).startswith("error"):
        raise RuntimeError("Claude Code: " + (final or result.get("subtype") or "error")[:500])
    if process.returncode != 0:
        raise RuntimeError(f"Claude Code exited with code {process.returncode} after reporting a result")
    messages.append({"role": "assistant", "content": final})
    return messages, usage_summary(result)


def usage_summary(result):
    usage = result.get("usage") or {}
    last = (usage.get("iterations") or [usage])[-1] or {}
    context = sum(last.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    window = max([m.get("contextWindow") or 0 for m in (result.get("modelUsage") or {}).values()] or [0])
    return {"cost_usd": result.get("total_cost_usd") or 0, "context_tokens": context, "context_window": window or None,
            "output_tokens": usage.get("output_tokens") or 0, "turns": result.get("num_turns") or 0}


def codex_sandbox(policy, mode_name):
    """Codex runs in its own OS sandbox. Headless Codex can't pause for approval, so Ask runs read-only."""
    if mode_name in ("read-only", "ask") or policy["files"] == "read-only" or policy["shell"] == "deny":
        return "read-only"
    return "workspace-write"


def codex_argv(daemon, state, prompt):
    from .insights import permission_mode
    path = find_engine(daemon.config, "codex")
    if not path:
        raise RuntimeError("Codex is not installed. Install the Codex CLI, then wake the agent.")
    policy = daemon.permissions.public(state)["policy"]
    options = ["--json", "--skip-git-repo-check", "--ignore-user-config",
               "-c", f'sandbox_mode="{codex_sandbox(policy, permission_mode(policy))}"', "-c", 'approval_policy="never"']
    model = (state.get("model") or {}).get("model") or daemon.engine_defaults.get(state.get("engine"))
    if model:
        options += ["-m", model]
    if state.get("effort"):
        options += ["-c", f'model_reasoning_effort="{state["effort"]}"']
    session = state.get("cli_session")
    if session:
        return [path, "exec", "resume", *options, session, prompt]
    preamble = ENGINE_PROMPT + ("\nYour role:\n" + state["prompt"] + "\n" if state["prompt"] else "")
    return [path, "exec", *options, "-C", str(daemon.workdir(state["id"])), preamble + "\n" + prompt]


async def run_codex(runner, state, prompt, secret=None):
    """Run one Codex turn (``codex exec --json``); same contract as run_claude."""
    daemon = runner.daemon
    argv = codex_argv(daemon, state, prompt)
    process = await asyncio.create_subprocess_exec(*argv, cwd=str(daemon.workdir(state["id"])), env=child_env(),
                                                   stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024, start_new_session=True)
    runner.cli_started = True
    messages, finals, usage, failure, stderr = [], [], {}, None, bytearray()
    completed = False

    async def drain_stderr():
        while chunk := await process.stderr.read(4096):
            stderr.extend(chunk[:max(0, 8192 - len(stderr))])

    async def read():
        nonlocal usage, failure, completed
        await runner.emit("stream_start", {"attempt": 0})
        while line := await process.stdout.readline():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind, item = event.get("type"), event.get("item") or {}
            if kind == "thread.started" and event.get("thread_id"):
                thread = event["thread_id"]
                runner.update("cli_session", lambda s: s.update(cli_session=thread, cli_tools=["shell", "file changes", "web search", "plan"]))
            elif kind == "item.completed" and item.get("type") == "agent_message":
                finals.append(item.get("text") or "")
                await runner.emit("token", {"text": (item.get("text") or "") + "\n\n"})
            elif kind == "item.completed" and item.get("type") in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
                name = {"command_execution": "shell", "file_change": "edit files", "mcp_tool_call": item.get("tool") or "mcp", "web_search": "web search"}[item["type"]]
                args = {"command": item.get("command")} if item["type"] == "command_execution" else {"changes": item.get("changes")} if item["type"] == "file_change" else {"query": item.get("query"), "arguments": item.get("arguments")}
                output = item.get("aggregated_output") if item["type"] == "command_execution" else json.dumps(item.get("result") or item.get("changes") or "")[:4000]
                record = {"input": {k: v for k, v in args.items() if v is not None}, "output": (output or "")[:4000], "truncated": len(output or "") > 4000}
                if item.get("status") == "failed" or (item.get("exit_code") not in (None, 0)):
                    record["error"] = f"exit code {item.get('exit_code')}" if item.get("exit_code") not in (None, 0) else "failed"
                call_id = item.get("id") or uuid.uuid4().hex
                messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(record["input"])}}]})
                messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(record, ensure_ascii=False)})
                await runner.emit("tool_result", {"name": name, "result": record})
            elif kind == "turn.completed":
                usage = event.get("usage") or {}
                completed = True
            elif kind in ("turn.failed", "error"):
                failure = (event.get("error") or {}).get("message") if isinstance(event.get("error"), dict) else event.get("message") or event.get("error")

    stderr_task = asyncio.create_task(drain_stderr())
    try:
        await asyncio.wait_for(read(), MAX_RUN_SECONDS)
        await process.wait()
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                await asyncio.wait_for(process.wait(), 5)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
        stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
    # A progress message is not a result: commit only a clean exit that reported turn.completed.
    if failure or process.returncode != 0 or not completed:
        tail = stderr.decode(errors="replace").strip()[-400:]
        detail = failure or (f"exited with code {process.returncode} before finishing" if process.returncode != 0
                             else "ended without reporting that the turn completed")
        raise RuntimeError(f"Codex {detail}" + (f" ({tail})" if tail and not failure else ""))
    messages.append({"role": "assistant", "content": finals[-1] if finals else ""})
    return messages, {"cost_usd": 0, "context_tokens": usage.get("input_tokens") or 0, "context_window": None,
                      "output_tokens": usage.get("output_tokens") or 0, "turns": 1}


async def run_engine(engine, runner, state, prompt, secret):
    return await (run_codex if engine == "codex" else run_claude)(runner, state, prompt, secret)


BUDGET_UNIT = {"claude-code": "usd", "codex": "tokens"}
PERIODS = ("total", "day", "month")


def period_key(period, when=None):
    import time as _time
    local = _time.localtime(when)
    return _time.strftime("%Y-%m-%d", local) if period == "day" else _time.strftime("%Y-%m", local) if period == "month" else ""


def spent(state, period):
    """Spend in the current period from per-day buckets: {"YYYY-MM-DD": {"usd": x, "tokens": n}}."""
    buckets = state.get("cli_spend") or {}
    prefix = period_key(period)
    unit = BUDGET_UNIT.get(state.get("engine"), "usd")
    return sum(v.get(unit, 0) for k, v in buckets.items() if k.startswith(prefix))


def budget_status(state):
    budget = state.get("budget") or {}
    unit = BUDGET_UNIT.get(state.get("engine"), "usd")
    limit = budget.get("limit")
    used = spent(state, budget.get("period", "month"))
    return {"unit": unit, "limit": limit, "period": budget.get("period", "month"), "spent": round(used, 6) if unit == "usd" else int(used),
            "remaining": None if limit is None else max(0, limit - used), "exceeded": limit is not None and used >= limit,
            "percent": None if not limit else min(100, round(used / limit * 100))}
