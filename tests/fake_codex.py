#!/usr/bin/env python3
"""Stand-in for `codex exec --json`: prints JSONL events like the real CLI."""
import json
import os
import sys
import uuid

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 9.9.9")
    sys.exit(0)
if os.environ.get("FAKE_CODEX_LOG"):
    fd = os.open(os.environ["FAKE_CODEX_LOG"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.write(fd, (json.dumps(args) + "\n").encode())
    os.close(fd)
prompt = args[-1]
thread = args[-2] if args[1] == "resume" else str(uuid.uuid4())
emit = lambda e: print(json.dumps(e), flush=True)
if "START_THEN_DIE" in prompt or "NO_COMPLETION" in prompt:
    # Partial work, a progress message, then no turn.completed (and a crash exit for START_THEN_DIE).
    with open("side-effect.txt", "a") as f:
        f.write("written\n")
    emit({"type": "thread.started", "thread_id": thread})
    emit({"type": "turn.started"})
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "Starting work"}})
    sys.exit(1 if "START_THEN_DIE" in prompt else 0)
if "WRITE_THEN_FAIL" in prompt:
    with open("side-effect.txt", "a") as f:
        f.write("written\n")
    emit({"type": "thread.started", "thread_id": thread})
    emit({"type": "turn.failed", "error": {"message": "crashed after writing"}})
    sys.exit(1)
if "FAIL" in prompt:
    emit({"type": "turn.failed", "error": {"message": "quota exceeded"}})
    sys.exit(1)
emit({"type": "thread.started", "thread_id": thread})
emit({"type": "turn.started"})
emit({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "On it."}})
with open("codex-note.txt", "w") as f:
    f.write(prompt)
emit({"type": "item.completed", "item": {"id": "item_1", "type": "command_execution", "command": "printf hi > codex-note.txt", "aggregated_output": "", "exit_code": 0, "status": "completed"}})
emit({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "Finished: " + prompt[-20:]}})
emit({"type": "turn.completed", "usage": {"input_tokens": 4200, "output_tokens": 30}})
