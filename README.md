# Orcha

A small local daemon for persistent agents. The browser is a disposable operator console; agents run and recover independently of it. Python 3.9+, FastAPI, plain JavaScript, no database, no cloud login.

## Run

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e '.[test]'
cp config.example.json config.json
# Set model in config.json to an installed model shown by ollama list.
.venv/bin/python -m orcha serve --config config.json
```

Open [the local console](http://127.0.0.1:7331). `serve` is a foreground daemon process: run it under launchd, systemd, or another supervisor to start on login/boot. Closing the browser has no effect. Closing the daemon process pauses execution until it restarts.

Supervisor templates are included in `examples/local.orcha.plist` (macOS) and `examples/orcha.service` (Linux). Replace their paths and configure model-key environment variables before installing them. They are templates, not installed services.

```sh
.venv/bin/python -m orcha spawn researcher --prompt 'Investigate local project files.' --message 'Introduce yourself and wait for work.'
.venv/bin/python -m orcha message researcher 'Inspect the files in your working directory.'
.venv/bin/python -m orcha who
.venv/bin/python -m orcha queue
.venv/bin/python -m orcha answer researcher 'Use approach A.'
.venv/bin/python -m orcha stop researcher
.venv/bin/python -m orcha wake researcher
```

The CLI can also be installed as `orcha`. Use `--url` before the subcommand to connect elsewhere. Default agents have confined file tools, coordination tools, and isolated shell; skills and per-agent permissions can narrow access. MCP and new plugin tools require approval by default. `--kind task` creates an agent that reaches Done after its final response. A named agent sleeps instead. A prompt defines its role; `--message` supplies initial work.

## Disk is authoritative

```text
.orcha/
  daemon.lock                    one writer per data directory
  agents/<name>/
    archive.jsonl                checksummed append-only journal, full turns
    state.json                   atomically replaced working checkpoint
    work/                        default file-tool and shell working directory
  workflows/<id>/{archive.jsonl,state.json}
  channels/<name>/{archive.jsonl,state.json}
```

Every accepted inbox delivery, turn phase, tool intent/receipt, status, schedule, and workflow transition is journaled and fsynced. The snapshot is written to a temporary file, fsynced, replaced, then its directory is fsynced. Journal patches append growing arrays without rewriting their entire history into every record. Working context is compacted; archived turn data never is.

On startup the daemon validates checksums and sequence numbers and reconstructs snapshots from the journals. A final incomplete line is removed; corruption of a complete record fails startup. A missing or damaged snapshot is rebuilt. The data directory has an exclusive process lock. A storage failure poisons further writes until restart rather than allowing a second commit after an uncertain write.

An interrupted completion is regenerated from its durable pending turn. Once a completion has been checkpointed, its tool calls and completed receipts are reused. Inbox messages that arrive mid-turn remain pending for the following turn. This covers at most one in-flight turn per agent.

**Local side effects cannot be exactly-once.** `run_shell`, `write_file`, and external MCP calls have durable intents. If interrupted, or if they fail after starting, they require an explicit operator resolution before continuation:

```sh
.venv/bin/python -m orcha answer researcher 'The file was already written.' --action skip
# Or, after checking the effect:
.venv/bin/python -m orcha answer researcher 'Safe to execute again.' --action retry
```

Shell containers are removed on timeout, cancellation, and orderly daemon shutdown. After a hard kill, containers belonging to this data directory are reaped before agents resume. MCP descendants or remote operations can outlive a crash; inspect uncertain effects before retrying. Message delivery, channel fanout, spawn, and workflow decisions use durable idempotency keys.

## Model access

All v1 providers use the same streamed `/v1/chat/completions` adapter. `base_url` includes `/v1` (OpenRouter uses `/api/v1`); the client appends `/chat/completions`.

| Provider | Example base URL | API key |
| --- | --- | --- |
| `ollama` | `http://127.0.0.1:11434/v1` | empty |
| `llamacpp` | `http://127.0.0.1:8080/v1` | as configured |
| `openrouter` | `https://openrouter.ai/api/v1` | `env:OPENROUTER_API_KEY` |
| `anthropic` | `https://api.anthropic.com/v1` | `env:ANTHROPIC_API_KEY` |
| `openai-compatible` / `gateway` | your compatible endpoint | `env:ORG_API_KEY` |

Use API key environment references to keep secrets out of snapshots. The provider switch deliberately selects one compatible wire adapter; this is not native Anthropic Messages support. Provider-specific extensions are outside v1. See [Ollama compatibility](https://docs.ollama.com/api/openai-compatibility) and [Anthropic's compatibility layer and limitations](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk).

```sh
.venv/bin/python -m orcha spawn orchestrator --skill orchestrator --model-config '{"provider":"openrouter","base_url":"https://openrouter.ai/api/v1","api_key":"env:OPENROUTER_API_KEY","model":"YOUR_STRONG_MODEL"}' --message 'Coordinate the team.'
```

`stall_seconds` measures silence in meaningful stream progress, including tool-argument and reasoning deltas. SSE heartbeat comments do not reset it. `total_seconds` bounds each attempt, even if the provider continually emits tokens. Interrupted, stalled, truncated, and retryable HTTP responses retry up to `retries`; an exhausted stream becomes Error. A retry starts a fresh provisional UI stream. No partial tool call is executed. Output-limit exhaustion is surfaced instead of treating truncated arguments as a finished turn.

Set `context_tokens` to the actual model context window. The implementation conservatively budgets UTF-8 bytes as tokens, reserves output space, and summarizes oldest whole turns into one historical message. Summarization inputs are chunked too. This is portable but less space-efficient than a model-specific tokenizer. Explicit model refusal fields/content filtering become Refused; ordinary prose cannot reliably identify a refusal.

## Coordination and human attention

`who`, `spawn_agent`, `send_message`, `subscribe_channel`, and `post_channel` are regular registry tools. Recipients get messages as next-turn context. Sleeping agents wake; Done/Error/Refused/Blocked agents retain messages until an operator wakes or engages them. Named identities and channel membership are rebuilt from disk. `sleep_until({seconds})` records a durable one-time schedule.

`raise_hand({reason})` sets Blocked with a decision signal. An operator message/answer clears it automatically. An uncertain tool has a separate hand kind and needs retry/skip. The attention queue distinctly shows Blocked, Error, Done, and Refused. Running and Sleeping agents keep their loops alive between turns.

The console uses a neutral dark theme with colored status circles: green **Active**, blue **Sleeping**, hollow gray **Inactive**, amber **Needs you**, and red **Needs wake**. Sleeping agents wake automatically on messages or schedules; the **Wake** and **Answer** buttons let the operator resume an agent or respond to its raised hand. A disconnected console shows **Offline** until it receives fresh daemon state.

Choose **Model ▾** on an agent to change its model, or select one in **New agent**. The picker lists models from that agent's configured provider (`/models`); Ollama shows locally installed models. **Custom model…** allows manual entry when discovery is unavailable. The choice is journaled per agent, survives restarts, and applies to its next turn; a running turn finishes with its current model. Provider, endpoint, and API-key overrides remain configurable through the CLI/config.

## Tools, confinement, MCP, and skills

Add a `Tool(name, description, parameters, handler, replay_safe)` to `daemon.tools`; the agent loop does not change. Replay-safe means safely repeatable after a crash, not merely read-only in normal use.

**Theme.** System, Light or Dark from the switch in the top bar; the choice is remembered in the browser.

**Attachments.** Attach files to a message with the paperclip, drag and drop, or paste (up to 10 files, 10 MiB each). They are saved in the agent's working directory under `uploads/` (never overwriting an existing file) and the message lists their paths, so the agent reads them with `read_file` or the shell. Agents use text-only model APIs, so images and PDFs are available as files, not seen as pictures. Uploads show on the Artifacts page marked *Uploaded*. API: `POST /api/agents/{id}/attachments?name=…` with the raw file bytes.

**Claude Code agents.** If [Claude Code](https://claude.com/claude-code) is installed, **New agent → Claude Code** creates an agent that runs your own `claude` CLI headless (`claude -p`) in the agent's working directory, under your Claude Code login, as one continuous session (resumed on every message). Its streamed text, tool calls and results appear in the chat; files it writes appear in Artifacts; runs, cost and context-window use show in the agent panel; schedules, search, pause/archive and approvals work as for any agent. Pick Fable, Opus, Sonnet or Haiku (or any model name) and switch between runs. It runs with `--restricted` (file tools confined to the workspace, your personal Claude Code settings and MCP servers ignored). Permission modes map to Claude Code's: *Auto* accepts edits and simple file commands in the workspace and sends other commands and web requests to **Needs you**; *Ask before changes* sends every edit and command to Needs you; *Read only* removes edit and shell tools. Approvals travel over a small stdio MCP bridge (`orcha/approval_mcp.py`) to the local daemon with a per-run secret. Unlike Orcha's built-in shell, Claude Code's commands run on this computer as you, not in the Docker sandbox. A run that fails after the CLI started, or is interrupted by a daemon restart, may already have changed files, so it is never replayed by **Wake**: the agent waits for you to choose **Retry** or **Skip** (the same flow as any interrupted tool). Failures before the CLI starts, such as a missing install, are ordinary errors. Set a custom CLI path with `"engines": {"claude-code": {"command": "/path/to/claude"}}` in config.json.

**Codex agents.** Likewise, **New agent → Codex** runs your installed Codex CLI headless (`codex exec --json`, then `codex exec resume <thread>` for each new message) in the agent's working directory with your Codex login, ignoring your personal `config.toml`. Codex enforces its own OS sandbox: *Auto* uses `workspace-write` (edits and commands only inside the agent's folder, no network); *Read only* uses `read-only`. Headless Codex cannot pause for approval, so *Ask before changes* also runs it `read-only`, and `approval_policy` is `never` (anything outside the sandbox is refused rather than escalated). A Codex turn is committed only when Codex exits cleanly and reports `turn.completed`; progress messages followed by a crash or a missing completion go to Retry / Skip like any interrupted run. Token use is shown per run; subscription use has no per-run cost. Custom path: `"engines": {"codex": {"command": "/path/to/codex"}}`.

**Budgets.** Claude Code and Codex agents have a **Budget** section in the agent panel: a limit per month, per day or in total — dollars for Claude Code (from its reported cost) and tokens for Codex (which reports tokens, not cost). Before each run Orcha checks the period's spend; at the limit the agent pauses with a "Budget reached" notice instead of running, and it continues on its own when you raise or remove the limit. Claude Code runs are also passed `--max-budget-usd` for what's left, so one run can't overshoot (minimum $0.01). A notification warns once per period at 80%. API: `POST /api/agents/{id}/budget` with `{"limit": 5, "period": "month"}` (`limit: null` removes it).

**Agent panel.** Selecting an agent opens its details on the right:

- **Controls:** **Pause** (stop now; new messages queue until **Resume**), **End session** (stop current work; memory is kept and the agent can be woken), and **Archive**.
- **Activity:** idle/working/paused, created, last active, run and step counts, queued messages.
- **Model:** the current model with **Change**, and a context-window meter (an estimate of tokens in memory against the model's window, and whether older work has been summarized).
- **Permission mode:** *Auto*, *Ask before changes* (asks before `write_file`, `run_shell` and `spawn_agent`) or *Read only*. Custom rules show as *Custom*. **Advanced** opens the full permissions editor.
- **Tools:** every tool with a per-tool *Allow* / *Ask first* / *Off* rule.
- **MCP servers:** attach or detach servers for this agent, or **+ Add** one: *Quick add* official servers (filesystem, memory, sequential-thinking, fetch, git, time), *Paste config* (the standard `mcpServers` JSON from a server's README, VS Code `servers`, or a command line such as `npx -y @modelcontextprotocol/server-memory`), or *Manual*. Launchers like `npx` and `uvx` are found on your own PATH (including nvm), and a missing one gets an install hint. Remote (URL) servers are not supported yet. Adding starts a host process, so it is accepted only from this computer (not over a remote token) and requires confirming you trust it. Added servers are saved in the data directory and reconnect on restart. Child agents inherit their parent's attached servers.
- **Run history:** each run with its trigger, outcome, steps, tools used and reply.

Access changes need the agent to be paused or idle, so a running turn never changes permissions partway through.

**Archive.** Archiving stops the agent, pauses its schedules, hides it from the agent list, and refuses new messages (including from other agents and schedules). The **Archive** page lists archived agents with **Restore** and **View history**.

**Sidebar sections.** The bottom of the left sidebar opens full pages:

- **Schedules** – run a task on a timetable, like cron. Pick an agent, write the task, and choose *once at a date/time*, *every N minutes*, *hourly*, *daily*, *weekdays*, *weekly on chosen days*, *monthly*, or a custom 5-field cron expression. The form previews the next run times. Each run is delivered to the agent's inbox with a deterministic message ID (never twice for the same due time). A run missed while the daemon was off is delivered once on startup. Times use the daemon host's local clock. Pause, resume, edit, delete or *Run now*.
- **Notifications** – only what needs you: tool approvals, agent questions, permission blocks, errors and failed schedule runs. Ordinary replies and successful runs do not notify. Unread counts, filters and optional desktop alerts.
- **Needs you** – one card per decision an agent is waiting on, phrased as a question ("Allow Writer to create review.md?") with a preview of exactly what would happen (the file's contents, an edit as removed/added lines, or the command) and the choices beside it. The sidebar badge counts only these decisions. Below them, **Recent work** lists finished and failed runs (never counted as needing you), and **Past decisions** keeps the history.
- **Models** – a catalog of the provider's models (size, parameters and quantization for Ollama) with a check mark on the default. *Set as default* is saved in the data directory (config.json is not edited); agents following the default switch with it. Each agent's model can be changed here or from its panel at any time, taking effect from its next step.
- **Workflows** – multi-agent ledgers (also shown on the right when no agent panel is open).
- **Archive** – archived agents, ready to restore.
- **Search** – case-insensitive search across every agent's full journal (messages, replies and tool results from all past sessions, not only what is on screen) and the contents of their artifact files.

API: `GET/POST /api/schedules`, `POST /api/schedules/{id}` (update), `/run`, `/delete`, `GET /api/schedules/preview?cron=…`; `GET /api/notifications`, `POST /api/notifications/read`, `/clear`; `GET /api/approvals`; `GET /api/search?q=…&agent=…&files=true`; `GET /api/models/overview`; `GET /api/agents/{id}/details`, `POST /api/agents/{id}/pause`, `/resume`, `/archive`, `/unarchive`, `/permission-mode`, `/mcp`; `GET/POST /api/mcp`, `POST /api/mcp/{name}/delete`.

**Artifacts.** Every file an agent creates in its `work/` directory, whether through `write_file` or the shell, is collected on the **Artifacts** page. Open it from the **Artifacts** button at the bottom of the left sidebar (or `/#artifacts`). It shows every agent's files as cards, newest first, with a filter by agent, and refreshes as agents work. Click a card to open the file: text and common image formats (PNG, JPEG, GIF, WebP) preview inline, and any file can be downloaded. Artifacts are always served as inert downloads (`Content-Disposition: attachment`, sandbox CSP), so agent-written HTML or SVG never runs in the dashboard's origin. API: `GET /api/artifacts` (all agents), `GET /api/agents/{id}/artifacts` and `GET /api/agents/{id}/artifacts/content?path=…`.

`read_file`, `write_file`, and `search_files` are rooted at the agent's `work/` directory. Parent traversal, outside absolute paths, and symlinks are rejected. Parent directories are traversed with directory file descriptors and `O_NOFOLLOW`. File reads are bounded at 64 KiB, writes at 1 MiB; search is bounded. `run_shell` executes only in a local Docker sandbox with networking disabled, a read-only root filesystem, non-root UID, dropped capabilities, resource limits, and only that workspace mounted. It never falls back to a host shell. **Permissions** in the agent panel controls file access, shell, MCP, child spawning, peers, and individual tool rules. See [sandboxing and permission rules](docs/security.md) for setup, approval behavior, threat boundaries and research sources.

MCP uses [stdio JSON-RPC](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports): initialize, initialized notification, paginated tools/list, tools/call, response IDs, bounded waits, stderr draining, and process cleanup. External tools are named `mcp_<server>_<tool>`. Dynamic tool-list changes require a daemon restart. Unsupported server-to-client requests receive Method not found; sampling/elicitation are not implemented.

Example config additions (install/configure the server separately):

```json
{
  "mcp_servers": {
    "files": {"trusted": true, "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/absolute/approved/path"], "timeout": 30}
  },
  "skills": {
    "external-reader": {
      "system_prompt": "Read approved external files.",
      "mcp_servers": ["files"],
      "allowed_tools": ["mcp_files_read_file", "raise_hand"]
    }
  }
}
```

Skills are copied into agent state at spawn, preserving the bundle across restarts. MCP server connection settings live in daemon config. Startup connection errors and registered names are available at `/api/runtime`. Servers require `trusted: true` and run as shared host subprocesses with a reduced environment. The registry checks skill, agent and ancestor permissions for every invocation; each MCP call requires approval unless the operator has explicitly allowed its exact tool name. MCP server startup itself is not container-sandboxed.

## Workflow ledger

Create a workflow through `workflow_create` or `orcha workflow-create examples/workflow.json`. Its owner must already exist and have permission to use every gate tool. For the example, create an agent named `orchestrator` with `read_file` allowed and `researcher`, and place `ready.txt` inside the **owner's** working directory.

Steps target either an existing `agent` or a `task` bundle. Edges are `[source, target]` pairs; cycles are rejected. A step is eligible only when all predecessors are explicitly done. Its gate runs as the workflow owner, with that owner's tool permissions and working directory. Supported predicates are `truthy`, `equals`, `contains`, `gte`, and `lte`, with a dotted `path` into the result.

The ledger sends an **optional offer**, never an instruction to execute a step. The offered agent, workflow owner, or operator explicitly records `accept`, `decline`, then `done` for accepted work. Model completion alone never advances the DAG. Decline is terminal; dependent branches park and never silently retry. Independent branches continue. A failed gate parks with its result/reason and can be explicitly retried by the owner/operator using `retry_gate`. If an offer can't be delivered (for example the agent is archived, unknown, or outside the owner's permitted peers), only that step parks — with its reason and as retryable — along with the steps that depend on it; independent branches keep going. Restore the agent, then retry the step with `retry_gate`: a failed delivery resumes at the offer and reuses the recorded gate result rather than running the gate again (a failed *gate* does run again). An interrupted effecting gate parks for review on recovery.

```sh
.venv/bin/python -m orcha workflows
.venv/bin/python -m orcha workflow-decide review investigate accept
.venv/bin/python -m orcha workflow-decide review investigate done
.venv/bin/python -m orcha workflow-kill review
```

Workflow states are `active | parked | done | killed`. Killing a ledger stops further offers; it never stops its agents or undoes an already delivered offer. Prepared offers and task spawns recover idempotently after a crash.

## UI and authentication

The PWA caches only the static application shell. It stores no agents, conversation history, bearer tokens, schedules, or workflow state in browser storage. WebSocket reconnection receives a backend snapshot and recent output. Client queues are bounded; slow clients resynchronize without blocking agents. Streamed output is provisional until the turn checkpoint; committed history is reconstructed from disk after daemon restart.

Loopback connections are open. A non-loopback bind requires one shared `ORCHA_TOKEN` (or config `token`); remote REST requests use `Authorization: Bearer …`. Browser WebSockets authenticate in the first frame, keeping tokens out of URLs. Origin/Host checks prevent cross-origin drive-by access and DNS rebinding. Forwarded client headers are not trusted. For access beyond a trusted LAN, put the daemon behind TLS with WebSocket forwarding. One trusted operator, no accounts or SSO.

## Verification

```sh
.venv/bin/python -m pytest -q
# Opt-in proof against an already installed local Ollama model:
.venv/bin/python scripts/prove_ollama_restart.py --model YOUR_INSTALLED_MODEL
```

The live proof completes one turn, streams a second, sends **SIGKILL** to the daemon on a token, restarts against the same directory, and checks that the first turn is unchanged and the interrupted turn is committed exactly once. It leaves `proof.json`, daemon logs, and journals for inspection.

The automated suite includes real subprocess kill tests with a deterministic model fixture and real stdio MCP process tests. The live SIGKILL/restart proof also passed against the installed `qwen2.5:7b-instruct` Ollama model on 2026-09-08. See [verification notes](docs/verification.md).
