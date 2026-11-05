"""Opt-in live-model SIGKILL proof. Leaves its evidence directory intact.

Run with the project's Python: python scripts/prove_ollama_restart.py --model MODEL
Only loopback model URLs are accepted. No tool execution is enabled in this proof.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

import httpx
import websockets


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="An already installed Ollama model")
    parser.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    parser.add_argument("--data-dir", help="New, empty evidence directory")
    args = parser.parse_args()
    if urlsplit(args.base_url).hostname not in ("localhost", "127.0.0.1", "::1"):
        parser.error("This proof only runs against a local model")
    root = Path(args.data_dir or tempfile.mkdtemp(prefix="orcha-ollama-proof-")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if list(root.iterdir()):
        parser.error("Evidence directory must be empty")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = {"data_dir": str(root / "data"), "port": port,
              "model": {"provider": "ollama", "base_url": args.base_url, "model": args.model,
                        "max_tokens": 8192, "stall_seconds": 90, "total_seconds": 600},
              "skills": {"proof": {"system_prompt": "Follow simple text requests.", "allowed_tools": [], "mcp_servers": []}}}
    config_path = root / "config.json"
    config_path.write_text(json.dumps(config, indent=2))
    url = f"http://127.0.0.1:{port}"
    process = None
    log = (root / "daemon.log").open("a")
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        async def start():
            nonlocal process
            process = subprocess.Popen([sys.executable, "-m", "orcha", "serve", "--config", str(config_path)], stdout=log, stderr=log, cwd=Path(__file__).resolve().parents[1])
            for _ in range(150):
                if process.poll() is not None:
                    raise RuntimeError("Daemon failed; inspect " + str(root / "daemon.log"))
                try:
                    response = await client.get(url + "/api/agents")
                    response.raise_for_status()
                    return
                except httpx.TransportError:
                    await asyncio.sleep(0.1)
            raise TimeoutError("Daemon startup timed out")
        async def settled():
            for _ in range(6000):
                state = (await client.get(url + "/api/agents")).json()[0]
                if state["status"] in ("Sleeping", "Error", "Refused", "Blocked"):
                    if state["status"] != "Sleeping":
                        raise RuntimeError("Model did not complete: " + json.dumps(state))
                    return
                await asyncio.sleep(0.1)
            raise TimeoutError("Model turn did not finish")
        try:
            print("Evidence: " + str(root), flush=True)
            await start()
            response = await client.post(url + "/api/agents", json={"name": "proof", "skill": "proof", "message": "Reply with exactly CHECKPOINT_ONE."})
            response.raise_for_status()
            await settled()
            state_path = root / "data/agents/proof/state.json"
            before = json.loads(state_path.read_text())
            assert len(before["turns"]) == 1 and "CHECKPOINT_ONE" in before["turns"][0][-1]["content"]
            print("First turn checkpointed. Starting kill target…", flush=True)
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
                await ws.send("{}")
                await ws.recv()  # initial snapshot
                response = await client.post(url + "/api/agents/proof/message", json={"text": "Write 120 numbered short sentences about resilient software. Finish all 120. Do not call tools."})
                response.raise_for_status()
                async def kill_on_token():
                    while True:
                        event = json.loads(await ws.recv())
                        if event.get("agent") == "proof" and event["event"] == "token":
                            os.kill(process.pid, signal.SIGKILL)
                            return
                await asyncio.wait_for(kill_on_token(), 180)
                await asyncio.to_thread(process.wait, 10)
            interrupted = json.loads(state_path.read_text())
            assert len(interrupted["turns"]) == 1 and interrupted["pending"]
            interrupted_id = interrupted["pending"]["id"]
            print("Killed during streamed output. Restarting from disk…", flush=True)
            await start()
            await settled()
            after = json.loads(state_path.read_text())
            assert len(after["turns"]) == 2 and after["pending"] is None
            assert after["turns"][0] == before["turns"][0]
            archive = root / "data/agents/proof/archive.jsonl"
            turns = [r for r in map(json.loads, archive.read_text().splitlines()) if r["event"] == "turn"]
            assert len(turns) == 2 and turns[-1]["data"]["turn_id"] == interrupted_id
            evidence = {"passed": True, "model": args.model, "signal": "SIGKILL", "completed_turns": 2,
                        "resumed_turn_id": interrupted_id, "archive": str(archive), "time": time.time()}
            (root / "proof.json").write_text(json.dumps(evidence, indent=2))
            print(json.dumps(evidence, indent=2))
        finally:
            if process and process.poll() is None:
                process.terminate()
                try:
                    await asyncio.to_thread(process.wait, 10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    await asyncio.to_thread(process.wait)
            log.close()


if __name__ == "__main__":
    asyncio.run(main())
