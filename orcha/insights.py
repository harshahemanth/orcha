"""Read-only views over agent journals: cross-session search and approval history."""
import json

from .tools import Files


def records(daemon, agent_id):
    archive = daemon.store.directory("agents", agent_id) / "archive.jsonl"
    if not archive.exists():
        return
    with archive.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            try:
                yield json.loads(line)
            except ValueError:
                continue


def snippet(text, index, length, width=90):
    start = max(0, index - width)
    end = min(len(text), index + length + width)
    return ("…" if start else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")


def search(daemon, query, agent=None, limit=100, include_files=True):
    query = (query or "").strip()
    if len(query) < 2:
        raise ValueError("Search for at least 2 characters")
    if len(query) > 200:
        raise ValueError("Search text is limited to 200 characters")
    needle = query.lower()
    agents = [daemon.store.get("agents", agent)] if agent else daemon.store.all("agents")
    results, truncated = [], False
    for state in agents:
        for record in records(daemon, state["id"]):
            if record.get("event") != "turn":
                continue
            names = {}
            for message in record["data"]["messages"]:
                for call in message.get("tool_calls") or []:
                    names[call["id"]] = call["function"]["name"]
                content = message.get("content")
                if not isinstance(content, str):
                    continue
                found = content.lower().find(needle)
                if found < 0:
                    continue
                role = message["role"]
                results.append({"type": "message", "agent": state["id"], "role": role,
                                "tool": names.get(message.get("tool_call_id")) if role == "tool" else None,
                                "time": record.get("time"), "turn": record["data"].get("turn_id"),
                                "snippet": snippet(content, found, len(query)), "content": content[:20000]})
        for message in state["inbox"]:
            found = message["text"].lower().find(needle)
            if found >= 0:
                results.append({"type": "message", "agent": state["id"], "role": "user", "tool": None, "time": None,
                                "turn": None, "snippet": snippet(message["text"], found, len(query)), "content": message["text"][:20000]})
        if include_files:
            files = Files(daemon.workdir(state["id"]))
            for item in files.listing()["artifacts"]:
                hit = None
                if needle in item["path"].lower():
                    hit = {"snippet": item["path"], "line": None}
                elif item["bytes"] <= 1024 * 1024:
                    try:
                        text = files.read(item["path"])["text"]
                    except (OSError, PermissionError):
                        continue
                    if "\x00" not in text:
                        found = text.lower().find(needle)
                        if found >= 0:
                            hit = {"snippet": snippet(text, found, len(query)), "line": text.count("\n", 0, found) + 1}
                if hit:
                    results.append({"type": "artifact", "agent": state["id"], "path": item["path"], "bytes": item["bytes"],
                                    "time": item["modified"], **hit})
    results.sort(key=lambda r: -(r["time"] or 0))
    if len(results) > limit:
        results, truncated = results[:limit], True
    return {"query": query, "results": results, "truncated": truncated}


def approvals(daemon, limit=100):
    pending, history = [], []
    for state in daemon.store.all("agents"):
        hand = state.get("hand") or {}
        if state["status"] == "Blocked" and hand.get("kind") in ("permission", "permission_denied", "uncertain_tool"):
            pending.append({"agent": state["id"], "kind": hand["kind"], "reason": hand.get("reason"), "tool": hand.get("tool")})
        requested = {}
        for record in records(daemon, state["id"]):
            event, data = record.get("event"), record.get("data") or {}
            if event == "permission_requested":
                requested[data.get("operation")] = data
            elif event == "permission_resolved":
                asked = requested.get(data.get("operation"), {})
                history.append({"agent": state["id"], "time": record.get("time"), "decision": data.get("action"),
                                "tool": data.get("tool") or asked.get("tool"), "args": data.get("args"),
                                "note": data.get("text"), "actor": data.get("actor")})
            elif event == "permission_denied" and data.get("reason"):
                history.append({"agent": state["id"], "time": record.get("time"), "decision": "blocked",
                                "tool": data.get("tool"), "args": None, "note": data.get("reason"), "actor": "policy"})
    history.sort(key=lambda h: -(h["time"] or 0))
    return {"pending": pending, "history": history[:limit]}


PRESETS = {
    "auto": {"label": "Auto", "description": "Works on its own: files, isolated shell and helpers run without asking. MCP tools ask first."},
    "ask": {"label": "Ask before changes", "description": "Asks you before writing files, running shell commands or spawning agents."},
    "read-only": {"label": "Read only", "description": "Can read and search its workspace. No writes, shell, MCP or spawning."},
}
ASK_TOOLS = ("write_file", "run_shell", "spawn_agent")


def preset_policy(mode):
    from .permissions import policy
    if mode == "auto":
        return policy({})
    if mode == "ask":
        return policy({"tools": {name: "ask" for name in ASK_TOOLS}})
    if mode == "read-only":
        return policy({"files": "read-only", "shell": "deny", "mcp": "deny", "spawn": False})
    raise ValueError("Unknown permission mode")


def permission_mode(current):
    from .permissions import policy
    for mode in PRESETS:
        expected = preset_policy(mode)
        if {k: v for k, v in policy(current).items() if k != "peers"} == {k: v for k, v in expected.items() if k != "peers"}:
            return mode
    return "custom"


def first_line(text, length=160):
    text = " ".join((text or "").split())
    return text[:length] + ("…" if len(text) > length else "")


def agent_details(daemon, agent_id):
    from .runner import BASE_PROMPT
    state = daemon.store.get("agents", agent_id)
    cfg = daemon.config.model.override(state["model"])
    skill = state.get("skill") or {}
    system = BASE_PROMPT + "\n" + skill.get("system_prompt", "") + "\n" + state["prompt"]
    schemas = daemon.tools.schemas(state)
    context = [{"role": "system", "content": system}]
    if state["summary"]:
        context.append({"role": "user", "content": state["summary"]})
    context += [m for turn in state["turns"] for m in turn] + ((state.get("pending") or {}).get("inputs") or [])
    from .limits import context_limits, estimate_tokens, reply_reserve
    used = estimate_tokens(len(json.dumps([context, schemas], ensure_ascii=False).encode()))
    limits = context_limits(cfg) if not state.get("engine") else None

    runs, current, started, last_active, compactions = [], None, None, None, 0
    for record in records(daemon, agent_id):
        event, at = record.get("event"), record.get("time")
        if event in ("turn_started", "completion", "turn", "tool_result", "message", "spawn") and at:
            last_active = at
        if event == "turn_started":
            started = at
        elif event == "compaction":
            compactions += 1
        elif event == "turn":
            messages = record["data"]["messages"]
            inputs = [m for m in messages if m["role"] == "user"]
            assistants = [m for m in messages if m["role"] == "assistant"]
            assistant = assistants[-1] if assistants else {}
            if inputs or current is None:
                current = {"started": started or at, "ended": at, "trigger": None, "input": "", "steps": 0, "tools": [], "reply": "", "outcome": "replied"}
                if inputs:
                    text = inputs[0]["content"]
                    if text.startswith("[") and "] " in text:
                        current["trigger"], text = text[1:text.index("] ")], text[text.index("] ") + 2:]
                    current["input"] = first_line(" ".join([text] + [m["content"] for m in inputs[1:]]))
                runs.append(current)
            current["steps"] += max(1, len(assistants))
            current["ended"] = at
            current["tools"] += [c["function"]["name"] for m in assistants for c in m.get("tool_calls") or []]
            if (record["data"].get("usage") or {}).get("cost_usd"):
                current["cost_usd"] = round(current.get("cost_usd", 0) + record["data"]["usage"]["cost_usd"], 6)
            if assistant.get("content"):
                current["reply"] = first_line(assistant["content"], 400)
            current["outcome"] = "working" if assistant.get("tool_calls") else "replied"
            started = None
        elif event in ("error", "stopped", "paused", "permission_requested", "raise_hand") and current:
            error = next((op[2] for op in record.get("patch", []) if op[0] == "set" and op[1] == ["error"]), None)
            current["outcome"] = {"error": "error", "stopped": "stopped", "paused": "paused", "permission_requested": "waiting for approval", "raise_hand": "asked you"}[event]
            if error:
                current["error"] = error
    for run in runs:
        run["tool_calls"] = len(run["tools"])
        run["tools_used"] = sorted(set(run.pop("tools")))
    if runs and state["status"] == "Running":
        runs[-1]["outcome"] = "running"

    policy_state = daemon.permissions.public(state)
    attached = set(state.get("mcp_servers") or []) | set(skill.get("mcp_servers", []))
    tools = [{"name": t.name, "description": t.description, "server": t.server or None, "effective": policy_state["effective_tools"].get(t.name),
              "override": policy_state["policy"]["tools"].get(t.name),
              "blocked_by": daemon.permissions.blocked_by(state, t)} for t in daemon.tools.entries.values()
             if not t.server or t.server in attached]
    engine = None
    if state.get("engine") in ("claude-code", "codex"):
        from .engines import ENGINES, codex_sandbox, permission_args
        usage = state.get("cli_usage") or {}
        if state["engine"] == "codex":
            sandbox = codex_sandbox(policy_state["policy"], permission_mode(policy_state["policy"]))
            enabled = ["shell", "web search", "plan"] + (["file changes"] if sandbox == "workspace-write" else [])
            args = ["--tools", ",".join(enabled), "--sandbox", sandbox]
        else:
            args = permission_args(policy_state["policy"], permission_mode(policy_state["policy"]))
            enabled = args[1].split(",")
        tools = [{"name": name, "description": "Claude Code tool", "server": None, "effective": "allow" if name in enabled else "deny",
                  "override": None, "blocked_by": None if name in enabled else {"reason": "engine"}}
                 for name in sorted(set(state.get("cli_tools") or enabled) | set(enabled))]
        engine = {"id": state["engine"], "name": ENGINES[state["engine"]]["name"], "session": state.get("cli_session"), "cost_usd": usage.get("cost_usd", 0),
                  "runs": usage.get("runs", 0), "output_tokens": usage.get("output_tokens", 0), "models": ENGINES[state["engine"]]["models"],
                  "efforts": ENGINES[state["engine"]]["efforts"], "effort": state.get("effort"),
                  "default_model": daemon.engine_defaults.get(state["engine"]),
                  "resolved_model": state.get("cli_model"), "permission_mode": args[3],
                  "budget": __import__("orcha.engines", fromlist=["x"]).budget_status(state),
                  "spend": {period: __import__("orcha.engines", fromlist=["x"]).spent(state, period) for period in ("day", "month", "total")}}
        context_info = {"used_tokens": usage.get("context_tokens") or 0, "limit_tokens": usage.get("context_window") or (200000 if state["engine"] == "claude-code" else None),
                        "max_output_tokens": 0, "turns_in_memory": len(state["turns"]), "summarized": False, "compactions": 0,
                        "managed_by": ENGINES[state["engine"]]["name"]}
    return {
        "engine": engine,
        "agent": daemon.public(state),
        "prompt": state["prompt"],
        "skill": skill.get("name"),
        "activity": {"created_at": state.get("created_at"), "last_active": state.get("last_active") or last_active,
                     "turns": len(runs), "steps": sum(r["steps"] for r in runs), "pending_messages": len(state["inbox"])},
        "context": context_info if engine else {"used_tokens": used, "limit_tokens": limits["effective"], "configured_tokens": limits["configured"],
                    "model_max": limits["model_max"], "loaded": limits["loaded"], "source": limits["source"], "provider": cfg.provider,
                    "reply_reserve": reply_reserve(limits["effective"], cfg.max_tokens),
                    "turns_in_memory": len(state["turns"]), "summarized": bool(state["summary"]), "compactions": compactions},
        "permissions": {"mode": permission_mode(policy_state["policy"]), "modes": PRESETS, **policy_state},
        "tools": sorted(tools, key=lambda t: (t["server"] or "", t["name"])),
        "mcp": [{**server, "attached": server["name"] in attached, "from_skill": server["name"] in skill.get("mcp_servers", [])} for server in daemon.mcp.status()],
        "runs": list(reversed(runs[-50:])),
    }


PREVIEW = 4000


def _relative(daemon, agent_id, path):
    """Show a tool's file path relative to the agent's folder when it is inside it."""
    from pathlib import Path as _P
    if not isinstance(path, str) or not path:
        return None, None
    work = daemon.workdir(agent_id).resolve()
    candidate = _P(path) if _P(path).is_absolute() else work / path
    try:
        rel = str(candidate.resolve().relative_to(work))
    except ValueError:
        return path, None  # Outside the workspace: show it as given, never stat it.
    return rel, candidate


def _file_write(daemon, agent, path, content):
    rel, full = _relative(daemon, agent, path)
    exists = bool(full and full.is_file() and not full.is_symlink())
    verb = "replace" if exists else "create"
    preview = {"type": "file", "path": rel, "content": (content or "")[:PREVIEW], "truncated": len(content or "") > PREVIEW,
               "bytes": len((content or "").encode()), "replaces": full.stat().st_size if exists else None}
    return f"Allow {agent} to {verb} {rel}?", preview


def describe_request(daemon, agent, tool):
    """Turn a pending tool request into a plain question with a preview of exactly what would happen."""
    name, args = tool.get("name") or "a tool", tool.get("args") or {}
    if name in ("write_file", "Write"):
        return _file_write(daemon, agent, args.get("path") or args.get("file_path"), args.get("content"))
    if name == "Edit":
        rel, _ = _relative(daemon, agent, args.get("file_path"))
        return f"Allow {agent} to edit {rel}?", {"type": "edit", "path": rel, "old": (args.get("old_string") or "")[:PREVIEW // 2],
                                                 "new": (args.get("new_string") or "")[:PREVIEW // 2], "all": bool(args.get("replace_all"))}
    if name == "NotebookEdit":
        rel, _ = _relative(daemon, agent, args.get("notebook_path"))
        return f"Allow {agent} to edit the notebook {rel}?", {"type": "text", "text": (args.get("new_source") or "")[:PREVIEW]}
    if name in ("run_shell", "Bash"):
        command = args.get("command") or ""
        short = command if len(command) <= 60 else command[:57] + "…"
        return f"Allow {agent} to run `{short}`?", {"type": "command", "command": command[:PREVIEW], "note": args.get("description")}
    if name == "spawn_agent":
        return f"Allow {agent} to start a new agent “{args.get('name')}”?", {"type": "text", "text": (args.get("message") or args.get("prompt") or "")[:PREVIEW]}
    if name in ("WebFetch", "WebSearch"):
        target = args.get("url") or args.get("query") or ""
        return f"Allow {agent} to {'fetch' if name == 'WebFetch' else 'search the web for'} {target}?", {"type": "text", "text": args.get("prompt") or target}
    if name.startswith("mcp_") or tool.get("server"):
        return f"Allow {agent} to use {name}?", {"type": "json", "value": args}
    return f"Allow {agent} to use {name}?", {"type": "json", "value": args}


def needs(daemon):
    """One item per decision the operator must make. Nothing else belongs here."""
    from .engines import budget_status
    items = []
    for state in daemon.store.all("agents"):
        hand = state.get("hand") or {}
        if state["status"] != "Blocked" or not hand or state.get("archived"):
            continue
        agent, kind, tool = state["id"], hand.get("kind"), hand.get("tool") or {}
        item = {"agent": agent, "kind": kind, "since": state.get("last_active"), "request_id": tool.get("request_id"), "reason": hand.get("reason")}
        if kind == "permission":
            item["question"], item["preview"] = describe_request(daemon, agent, tool)
            item["choices"] = [{"action": "approve", "label": "Allow"}, {"action": "deny", "label": "Deny"}]
        elif kind == "permission_denied":
            question, preview = describe_request(daemon, agent, tool)
            item["question"] = f"{agent} was blocked by its permissions: " + question[0].lower() + question[1:]
            item["preview"] = preview
            item["choices"] = [{"action": "retry", "label": "Retry after changing access"}, {"action": "skip", "label": "Skip it"}]
        elif kind == "uncertain_tool":
            item["question"] = f"{agent}'s run stopped partway and may have changed files. Run it again?"
            prompt = (tool.get("args") or {}).get("prompt")
            item["preview"] = {"type": "text", "text": prompt[:PREVIEW]} if prompt else {"type": "json", "value": tool.get("args") or {}}
            item["choices"] = [{"action": "retry", "label": "Retry"}, {"action": "skip", "label": "Skip"}]
        elif kind == "budget":
            budget = budget_status(state)
            item["question"] = f"{agent} reached its budget. Raise the limit?"
            item["preview"] = {"type": "budget", **budget}
            item["choices"] = [{"action": "raise", "label": "Raise limit"}, {"action": "keep", "label": "Keep paused"}]
        else:
            item["question"] = hand.get("reason") or f"{agent} is waiting for your answer."
            item["preview"] = None
            item["choices"] = [{"action": "reply", "label": "Reply"}]
        items.append(item)
    items.sort(key=lambda i: -(i["since"] or 0))
    return items


def recent_work(daemon, limit=25):
    """Completed and failed runs across agents, newest first. Never counted as needing attention."""
    items = []
    for state in daemon.store.all("agents"):
        if state.get("archived"):
            continue
        try:
            runs = agent_details(daemon, state["id"])["runs"][:5]
        except (KeyError, OSError, ValueError):
            runs = []
        latest = max([state.get("last_active") or 0] + [r.get("ended") or r.get("started") or 0 for r in runs])
        if state["status"] == "Refused" and runs:
            runs[0] = {**runs[0], "outcome": "refused", "reply": runs[0].get("reply") or "The model declined the request."}
        elif state["status"] == "Error":
            # The failed attempt has no committed turn; report it as the newest item for this agent.
            items.append({"agent": state["id"], "outcome": "error", "time": latest + 0.001, "input": "",
                          "reply": state.get("error") or "Unknown error", "tools": []})
        for run in runs:
            if run["outcome"] in ("running", "working"):
                continue
            items.append({"agent": state["id"], "outcome": run["outcome"], "time": run.get("ended") or run.get("started"),
                          "input": run.get("input", ""), "reply": run.get("reply", ""), "tools": run.get("tools_used", []),
                          "finished": state["kind"] == "task" and state["status"] == "Done"})
    items.sort(key=lambda i: -(i["time"] or 0))
    return items[:limit]
