"""Stdio MCP bridge Claude Code calls for permission prompts; asks the Orcha daemon.

Started by Claude Code (``--permission-prompt-tool mcp__orcha__approve``) with
ORCHA_URL, ORCHA_AGENT and a per-run ORCHA_SECRET. Each prompt becomes an entry
on the Approvals page; the operator's decision is returned to Claude Code.
Standard library only, so it runs with the daemon's interpreter anywhere.
"""
import json
import os
import sys
import urllib.error
import urllib.request

URL, AGENT, SECRET = os.environ.get("ORCHA_URL", ""), os.environ.get("ORCHA_AGENT", ""), os.environ.get("ORCHA_SECRET", "")
TOOL = {"name": "approve", "description": "Ask the Orcha operator to approve a tool call.",
        "inputSchema": {"type": "object", "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"},
                                                          "tool_use_id": {"type": "string"}}, "required": ["tool_name", "input"]}}


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def decide(args):
    body = json.dumps({"secret": SECRET, "tool_name": args.get("tool_name", "tool"), "input": args.get("input") or {},
                       "tool_use_id": args.get("tool_use_id")}).encode()
    request = urllib.request.Request(f"{URL}/api/agents/{AGENT}/cli-approval", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=6 * 3600) as response:
            return json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"behavior": "deny", "message": f"Orcha could not get an approval ({exc}); the action was not run."}


def main():
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        mid, method = message.get("id"), message.get("method")
        if method == "initialize":
            version = (message.get("params") or {}).get("protocolVersion", "2025-06-18")
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": version, "capabilities": {"tools": {}},
                                                           "serverInfo": {"name": "orcha", "version": "1"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [TOOL]}})
        elif method == "tools/call":
            decision = decide((message.get("params") or {}).get("arguments") or {})
            send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(decision)}]}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "result": {}})


if __name__ == "__main__":
    main()
