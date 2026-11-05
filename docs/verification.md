# Verification record

Final full automated run on 2026-09-08: **54 passed**, including the opt-in Docker tests, on Python 3.9.6. Python compilation and `pip check` passed. The backend contains about 2,300 lines of Python, plus the plain HTML/CSS/JavaScript console and tests.

Implemented in delivery order: journal + runner and process-kill proof; confined local tools; daemon/CLI/WebSocket console; messaging/attention; stdio MCP; workflow ledger.

Executed locally with the project virtual environment:

- Real SIGKILL during AgentRunner generation with a deterministic model fixture: first completed turn preserved, second pending message recovered, interrupted turn committed once.
- Real SIGKILL after journal fsync and before snapshot replacement: new state recovered from the journal.
- Missing/corrupt snapshot reconstruction, incomplete-tail repair, complete-record corruption rejection, exclusive writer lock.
- Confined read/write/search, traversal and symlink rejection, bounded shell output/time.
- WebSocket disconnect independence and reconnect backlog, REST controls, remote bearer/origin checks.
- Durable messaging deduplication, human hand lowering, channel fanout, scheduled wake, registry rebuild.
- Real subprocess MCP initialization/discovery/calls, timeout, skill allowlists.
- DAG cycle rejection, owner-context gates, explicit gate retry, optional offers, decline branch parking, task spawn, explicit completion, kill without commanding agents.
- Partial streaming tool arguments, silent and heartbeat-only stalls, truncated stream retries and bounded failure.
- Interrupted side effect blocks without replay until operator skip/retry; mid-turn inbox delivery survives checkpoint; context compacts while archive retains history; Error and Refused remain distinct.
- Agent names cannot impersonate human authority; operator-named agents cannot lower hands or decide unrelated workflows. Refused responses never execute attached tools.
- Prepared offer/task delivery and scheduled wakes recover across daemon restarts; replaying a hand tool cannot re-block after an operator answer.
- Reconnecting during more than 1000 stream fragments retains previous committed output; history is bounded by lines; endpoint overrides do not inherit another endpoint's API key.
- Browser smoke checks on an isolated deterministic daemon: spawn, live streaming, hand raise, answer/auto-lower, reload mid-turn, stop, and mobile layout. Editable package installation and installed CLI against the test daemon also verified.
- Model discovery uses the configured endpoint/auth without exposing credentials and supports manual entry on failure. API tests verify per-agent choices survive restart and that changing a model during generation leaves that turn intact while the next turn uses the new model.
- Live console checks against Ollama: sidebar status circle and Wake control, installed-model discovery in both model dialogs, custom-entry toggle, and saving an existing agent's model through the UI followed by reload. The agent remained Done throughout the model change.
- Permission checks: durable exact-action approvals, expiry, one-use consumption, stale request rejection, policy-change invalidation, denial without execution, and rejection of approval by ordinary messages or agent identities.
- Restricted children cannot broaden parent authority or redirect model endpoints. Direct messages, channels and workflow offers cannot delegate to broader peers. Workflow tasks and gates cannot bypass spawn permissions or tool approvals.
- Recursive JSON Schema validation, rejected remote references/non-finite numbers, explicit MCP host trust, reduced subprocess environments, hard-link/special-file rejection, bounded agent count/inboxes, and persisted operator policy changes.
- Real Docker tests with the already-installed Ubuntu image: workspace writes, read-only mounts, absent host files/socket, no outbound route, failed external and loopback connections, no inherited bearer token, zero effective capabilities, no-new-privileges, and active seccomp. Timeout, cancellation and SIGKILL/restart cleanup removed the corresponding test containers.
- Browser permission checks on the isolated test daemon: spawn preset, individual tool rule save, reload, exact write-file approval preview, reconnect while blocked, Approve once, and resumed tool execution. A read-only agent's attempted write was blocked, and Skip recorded a denial without executing it. The live main daemon was restarted with the pinned image; its Permissions dialog reports the sandbox ready. No browser warnings or errors were reported.

Live Ollama: **passed** on 2026-09-08 with `qwen2.5:7b-instruct` (7.6B, Q4_K_M). The test completed one turn, sent SIGKILL during the second streamed response, restarted the same daemon data directory, and verified that the first turn was unchanged and the interrupted turn was committed exactly once. Final status: Sleeping, two completed turns, no pending turn. Evidence is retained in `.orcha/proofs/ollama-20260908/proof.json` alongside the daemon log and full journals. Resumed turn ID: `e90ddd1a184d4eada1f59670d3bfd182`.

Live tool calling also passed: the `ollama-check` task used `write_file` followed by `read_file`, wrote and read exactly `ORCHA_OLLAMA_TOOLS_OK`, and finished Done with no pending turn or tool error. Its evidence is in `.orcha/proofs/ollama-20260908/tools-proof.json`, and the full agent archive remains in `.orcha/agents/ollama-check/`. The main console now runs using `config.json` with the installed Ollama model.

Power-loss behavior relies on the filesystem honoring fsync and atomic rename. The tests establish process-crash recovery and failure-injection boundaries; they do not simulate hardware power loss or validate network filesystems. Use a local filesystem, keep backups of the data directory, and inspect uncertain shell/MCP effects before replay.
