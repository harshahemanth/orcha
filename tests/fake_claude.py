#!/usr/bin/env python3
"""Stand-in for the `claude` CLI: emits stream-json like `claude -p --output-format stream-json`."""
import json
import os
import sys
import uuid

args = sys.argv[1:]
if args == ["--version"]:
    print("9.9.9 (Claude Code)")
    sys.exit(0)
log = os.environ.get("FAKE_CLAUDE_LOG")
if log:
    # One write() on an O_APPEND fd: concurrent runs never interleave their lines.
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.write(fd, (json.dumps(args) + "\n").encode())
    os.close(fd)
prompt = args[args.index("-p") + 1]
session = args[args.index("--resume") + 1] if "--resume" in args else args[args.index("--session-id") + 1]
model = args[args.index("--model") + 1] if "--model" in args else "claude-sonnet-5-5"
if "WRITE_THEN_FAIL" in prompt:
    with open("side-effect.txt", "a") as f:
        f.write("written\n")
    print(json.dumps({"type": "system", "subtype": "init", "session_id": session, "model": model, "tools": ["Write"]}), flush=True)
    print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "crashed after writing", "session_id": session}), flush=True)
    sys.exit(1)
if "FAIL" in prompt:
    print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom", "session_id": session}))
    sys.exit(1)
emit = lambda e: print(json.dumps(e), flush=True)
emit({"type": "system", "subtype": "init", "session_id": session, "model": model, "tools": ["Read", "Write", "Bash"]})
emit({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Working"}}})
tid = "toolu_" + uuid.uuid4().hex[:8]
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "Writing a file."}, {"type": "tool_use", "id": tid, "name": "Write", "input": {"file_path": "note.md", "content": prompt[-40:]}}]}})
with open("note.md", "w") as f:
    f.write(prompt)
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": "File created"}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": f"Done: {prompt[-30:]}", "session_id": session,
      "total_cost_usd": 0.0125, "num_turns": 2, "usage": {"input_tokens": 10, "cache_read_input_tokens": 1000, "output_tokens": 50},
      "modelUsage": {model: {"contextWindow": 1000000}}})
