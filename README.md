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

The ledger sends an **optional offer**, never an instruction to execute a step. The offered agent, workflow owner, or operator explicitly records `accept`, `decline`, then `done` for accepted work. Model completion alone never advances the DAG. Decline is terminal; dependent branches park and never silently retry. Independent branches continue. A failed gate parks with its result/reason and can be explicitly retried by the owner/operator using `retry_gate`. An interrupted effecting gate parks for review on recovery.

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
