import argparse
import json
import os
import sys

import httpx
import uvicorn

from .api import create_app
from .config import Config


def main():
    parser = argparse.ArgumentParser(prog="orcha", description="Local persistent-agent daemon and operator CLI")
    parser.add_argument("--url", default="http://127.0.0.1:7331")
    parser.add_argument("--token", default=os.environ.get("ORCHA_TOKEN", ""))
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--config")
    serve.add_argument("--data-dir")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    commands.add_parser("who")
    commands.add_parser("queue")
    commands.add_parser("workflows")
    commands.add_parser("permissions", help="Show permission defaults and sandbox availability")
    commands.add_parser("sandbox-refresh", help="Recheck Docker and the configured local image")
    permissions = commands.add_parser("set-permissions", help="Set operator-owned per-agent permissions")
    permissions.add_argument("agent")
    permissions.add_argument("file", help="JSON permission policy file")
    workflow = commands.add_parser("workflow-create")
    workflow.add_argument("file", help="JSON workflow definition")
    decide = commands.add_parser("workflow-decide")
    decide.add_argument("workflow")
    decide.add_argument("step")
    decide.add_argument("decision", choices=["accept", "decline", "done", "retry_gate"])
    decide.add_argument("--reason", default="")
    kill = commands.add_parser("workflow-kill")
    kill.add_argument("workflow")
    spawn = commands.add_parser("spawn")
    spawn.add_argument("name")
    spawn.add_argument("--prompt", default="")
    spawn.add_argument("--message", default="")
    spawn.add_argument("--kind", choices=["named", "task"], default="named")
    spawn.add_argument("--skill")
    spawn.add_argument("--permissions", help="JSON permission policy file")
    spawn.add_argument("--model", help="Per-agent model name (same provider)")
    spawn.add_argument("--model-config", help="JSON per-agent provider/base_url/api_key/model override")
    for command in ("message", "answer", "wake", "stop"):
        sub = commands.add_parser(command)
        sub.add_argument("agent")
        if command in ("message", "answer"):
            sub.add_argument("text")
        if command == "answer":
            sub.add_argument("--action", choices=["retry", "skip", "approve", "deny"])
            sub.add_argument("--request-id", help="Exact hand.tool.request_id for a permission decision")
    args = parser.parse_args()
    try:
        if args.command == "serve":
            config = Config.load(args.config)
            for field in ("data_dir", "host", "port"):
                if getattr(args, field) is not None:
                    setattr(config, field, getattr(args, field))
            if args.token:
                config.token = args.token
            uvicorn.run(create_app(config), host=config.host, port=config.port, proxy_headers=False)
            return
        path, method, body = "/api/agents", "GET", None
        if args.command == "queue":
            path = "/api/queue"
        elif args.command == "workflows":
            path = "/api/workflows"
        elif args.command == "permissions":
            path = "/api/permissions"
        elif args.command == "sandbox-refresh":
            method, path, body = "POST", "/api/sandbox/refresh", {}
        elif args.command == "set-permissions":
            from pathlib import Path
            from .store import identifier
            method, path, body = "POST", f"/api/agents/{identifier(args.agent)}/permissions", {"permissions": json.loads(Path(args.file).read_text())}
        elif args.command == "workflow-create":
            from pathlib import Path
            method, path, body = "POST", "/api/workflows", json.loads(Path(args.file).read_text())
        elif args.command in ("workflow-decide", "workflow-kill"):
            from .store import identifier
            method = "POST"
            path = f"/api/workflows/{identifier(args.workflow)}"
            if args.command == "workflow-kill":
                path += "/kill"
            else:
                path += f"/steps/{identifier(args.step)}"
                body = {"decision": args.decision, "reason": args.reason}
        elif args.command == "spawn":
            method = "POST"
            model = json.loads(args.model_config) if args.model_config else {}
            if args.model:
                model["model"] = args.model
            body = {"name": args.name, "prompt": args.prompt, "message": args.message, "kind": args.kind, "skill": args.skill, "model": model}
            if args.permissions:
                from pathlib import Path
                body["permissions"] = json.loads(Path(args.permissions).read_text())
        elif args.command in ("message", "answer", "wake", "stop"):
            from .store import identifier
            path = f"/api/agents/{identifier(args.agent)}/{args.command}"
            method = "POST"
            if args.command in ("message", "answer"):
                body = {"text": args.text}
                if args.command == "answer":
                    body["action"] = args.action
                    body["request_id"] = args.request_id
        with httpx.Client(timeout=30, trust_env=False) as client:
            response = client.request(method, args.url.rstrip("/") + path, json=body,
                                      headers={"Authorization": "Bearer " + args.token} if args.token else {})
            if response.is_error:
                raise ValueError(f"HTTP {response.status_code}: {response.text}")
            print(json.dumps(response.json(), indent=2))
    except (ValueError, OSError, httpx.HTTPError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
