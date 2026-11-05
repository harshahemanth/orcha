# Agent sandboxing and permissions

Orcha treats model output, tool results, and inter-agent messages as untrusted input. Permissions are checked by the daemon immediately before execution. A prompt cannot grant access, approve a call, choose a host shell, or change the sandbox configuration.

The trusted boundary includes the operator, the daemon's Python code and installed plugins, the local Docker engine/image, and any explicitly trusted MCP server. This is a small local orchestrator, not a tenant-isolation service.

## Defaults

| Capability | Default | Enforced by |
| --- | --- | --- |
| Read/search files | Agent workspace only | Directory FDs, `O_NOFOLLOW`, regular-file checks; hard links rejected |
| Write files | Agent workspace only | Same confinement, atomic replacement, 1 MiB per write |
| Shell | Isolated local Docker container | No host fallback, no networking, only the agent workspace mounted |
| MCP calls | Ask for each call | Skill server allowlist plus an exact-action operator approval |
| New plugin tools | Ask for each call | Registry execution boundary; no reliance on tool annotations |
| Child agents | Allowed, with inherited restrictions | Parent chain checked at execution time |
| Peer messages | Equal or narrower authority | Tool, file and peer scopes checked before delivery |
| Agent count | 32 retained identities | Configurable ceiling, maximum 256 |
| Inbox | 256 pending messages / 4 MiB | All delivery paths use the same daemon method |

Core coordination tools and confined file tools are available by default; skills and per-agent rules can narrow them. File reads and each stdout/stderr stream are bounded at 64 KiB. Search returns bounded results and scans at most 10,000 file entries. Tool arguments are validated against JSON Schema, including nested objects, and limited to 2 MiB. Non-finite numbers and remote schema references are rejected.

## Operator controls

Select an agent and click **Permissions**. Set workspace files to read only or read/write; enable isolated shell or disable it; require MCP approval or disable MCP; control child spawning and permitted peers. **Individual tools** provides exact-name `allow`, `ask`, and `deny` overrides. No wildcard grants or unrestricted-host mode exist.

A tool override controls that tool, not every way to produce the same effect. To prevent all shell/file writes to the workspace, use **Read only**: `write_file` is denied and the shell's workspace mount becomes read only. Setting only `write_file` to Ask still permits writes through an otherwise allowed writable shell. MCP has a separate, explicitly trusted host boundary.

Only the operator REST/CLI interfaces can change policy. Stop the agent and running descendants first; unresolved tool effects and running workflow gates also prevent changes. Child settings cannot override restrictions from their ancestors or skill allowlists. Changing parent policy changes descendants' effective permissions.

The CLI accepts a policy JSON file:

```json
{
  "files": "read-only",
  "shell": "deny",
  "mcp": "deny",
  "spawn": false,
  "peers": [],
  "tools": {}
}
```

```sh
orcha permissions
orcha spawn reader --permissions reader-policy.json
orcha set-permissions reader reader-policy.json
orcha sandbox-refresh
```

`peers: null` permits equal/narrower peers; an empty list permits none. For the UI field, blank means all eligible peers and `none` means no peers. The UI and API expose effective tool decisions as well as the agent's own policy.

## Approval lifecycle and crash recovery

An Ask decision checkpoints the exact tool, normalized arguments, operation ID, permission scope fingerprint, and a fresh request ID. The agent becomes **Blocked**, with **Approve once** and **Deny** in the attention panel. No effect has started. Ordinary operator text, agent messages, and Wake do not approve it.

Approval is bound to that agent, operation, arguments, schema, permission ancestry, sandbox configuration and MCP server configuration. It expires after ten minutes if unused. The daemon rejects stale request IDs and changed scope, and consumes a valid grant once at the execution boundary. There is no "approve all future requests" button; deliberate persistent grants require editing the relevant exact tool rule.

```sh
# Copy the request ID from `orcha queue` → hand.tool.request_id.
orcha answer worker 'Approved this exact call.' --action approve --request-id REQUEST_ID
orcha answer worker 'Do not run it.' --action deny --request-id REQUEST_ID
```

A policy denial is displayed separately from a request for approval. The operator can change the policy/setup and retry, or skip the call. A denied call is not an uncertain tool effect. If execution has started and is interrupted, the existing **uncertain tool** workflow still requires explicit retry/skip. An interrupted approved call is never silently replayed with its consumed grant.

Policies, requests, decisions and permission-use events use the same fsynced append-only journal and atomic snapshots as agent state. Their hashes establish argument/scope identity, not cryptographic protection against the trusted local operator. The full archive remains sensitive because it contains original prompts, arguments and tool results. Newly migrated legacy agents receive the configured default policy once; earlier versions did not record parent lineage, so legacy agents are treated as roots.

## Shell isolation

Start Docker and install a trusted image containing `/bin/sh`. Set `sandbox.image` in daemon config. Orcha never pulls an image automatically. The example uses `python:3.12-alpine`; use an immutable digest/ID for deployments. This machine is configured with its already-installed Ubuntu image pinned by SHA-256 ID. No additional image was downloaded for verification.

Each command gets a disposable container with:

- An inspected immutable image ID, overridden entrypoint, and image health checks disabled.
- `--network=none`, a read-only root filesystem, and a single workspace bind mount (read-only when policy requires it).
- No Docker socket, host home directory, daemon state, credentials, or other agents' workspaces mounted.
- Non-root UID/GID, all Linux capabilities dropped, no-new-privileges, Docker's default seccomp, and private default process isolation.
- Defaults of 256 MiB memory with no additional swap, one CPU, 64 processes, 256 file descriptors, a 64 MiB temporary directory, and a 60-second command timeout. Configuration has bounded limits.
- A cleaned launcher environment and an empty Docker client config, so host API keys, shell startup hooks, proxy settings and Docker proxy credentials are not injected into the container.

Orcha accepts only a local Unix-socket Docker context, never a remote engine. It inspects workspaces before mounting and rejects hard links, device files, FIFOs and Unix sockets that could alias host data or services. A single agent cannot run overlapping shell commands.

Timeout and cancellation explicitly remove the container; killing only the Docker CLI is insufficient. On daemon startup, containers carrying this data directory's instance label are removed before agent recovery. Unrelated containers are not removed. If setup or cleanup fails, subsequent shell execution is unavailable rather than falling back to the host.

Writable workspace mounts have no aggregate disk quota in v1. Use a dedicated quota-controlled filesystem/volume when disk exhaustion is a concern. Container isolation relies on the host kernel/VM and Docker; it is not a proof against kernel exploits. A hard-killed daemon cannot reap a container until it restarts, and cannot undo already-written files. A local process running as the same host user remains outside this isolation boundary.

## MCP, workflows, and delegation

A configured stdio MCP server must include `"trusted": true` before it starts. This is an operator acknowledgement that the server is a **host process**, with whatever local/network access its implementation has. Tool-call approval does not sandbox server startup or prevent independent server behavior. Use reviewed servers, pin their versions, and run them inside a separately managed container/account if they are not trusted.

MCP processes receive a reduced environment. Required credentials must be passed deliberately through server `env` configuration; avoid placing them in prompts or tool arguments. Server tool descriptions/annotations cannot mark themselves safe. An agent must have the server in its skill's `mcp_servers` list, satisfy skill/per-agent/ancestor allowlists, and receive approval (or an operator's explicit exact-tool Allow rule).

Agents may select a model name when spawning children, but cannot redirect a child to a different provider, endpoint, or credential. Children inherit their parent's model configuration and permission ceiling. Direct messages, channels and workflow offers cannot route restricted work to a more privileged agent. A coordinator whose skill excludes file/shell tools therefore cannot create more capable file/shell workers; the operator must provision suitable workers or give the coordinator a suitable delegated scope.

Workflow gates execute through the same permission boundary as agent tools. An Ask-only or denied gate parks the branch with a reason; it never bypasses approval. To proceed, the operator may preauthorize that exact tool and explicitly Retry gate, or perform the action through an agent's approval flow and use an allowed read-only gate to inspect the result. Workflow-spawned tasks inherit the owner's restrictions.

Shell networking is disabled; model requests still go to the configured provider, and trusted MCP servers may use networking. Data intentionally given to a remote model or approved MCP tool leaves the machine. This v1 does not implement a domain proxy, automatic data-loss prevention, or separate human accounts.

## Research basis and verification

The design follows [OWASP's AI Agent Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html) on least privilege, independent execution checks, exact-action approval, bounded access and audit trails. It applies the [MCP tools specification's security considerations](https://modelcontextprotocol.io/specification/2025-11-25/server/tools#security-considerations), including untrusted annotations and tool-input previews. Container controls are based on [Docker's run reference](https://docs.docker.com/reference/cli/docker/container/run/), [security model](https://docs.docker.com/engine/security/) and [seccomp guidance](https://docs.docker.com/engine/security/seccomp/). Schema reference handling follows [jsonschema's explicit referencing model](https://python-jsonschema.readthedocs.io/en/stable/referencing/).

Tests cover permissions across restarts, one-use/expired/stale approvals, policy changes, denial without execution, inherited restrictions, workflow and peer bypass attempts, schema validation, environment filtering, special-file rejection and operator APIs. Opt-in live Docker tests check host/workspace confinement, blocked outbound and loopback connections, read-only mounts, zero capabilities, no-new-privileges, seccomp, cancellation/timeouts and orphan cleanup after SIGKILL:

```sh
python -m pytest -q
ORCHA_TEST_DOCKER_IMAGE=ubuntu:latest python -m pytest -q tests/test_sandbox.py
```

The Docker tests require an already-installed local image. See [verification record](verification.md) for results.
