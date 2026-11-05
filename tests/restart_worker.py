"""Subprocess fixture: runs the real AgentRunner, no network dependency."""
import asyncio
import sys
from types import SimpleNamespace

from orcha.config import Config
from orcha.runner import AgentRunner, new_agent
from orcha.store import Store


class Client:
    async def complete(self, messages, tools, emit):
        if any("second durable message" in (m.get("content") or "") for m in messages):
            if sys.argv[2] == "kill":
                await emit("token", {"text": "in flight"})
                print("MID_TURN", flush=True)
                await asyncio.Event().wait()
            text = "recovered second durable message"
        else:
            text = "first checkpoint"
        return {"message": {"role": "assistant", "content": text}, "refused": False}


async def main():
    store = Store(sys.argv[1])
    if not store.all("agents"):
        state = new_agent("worker", "Keep continuity")
        state.update(status="Running", inbox=[{"sender": "human", "text": "first message"}])
        store.commit("agents", "worker", state, "spawn")
    daemon = SimpleNamespace(store=store, config=Config(), client_factory=lambda _: Client(),
                             tools=SimpleNamespace(schemas=lambda _: []), publish=lambda *args: None,
                             public=lambda s: s)
    runner = AgentRunner(daemon, "worker")
    task = asyncio.create_task(runner.run())
    if sys.argv[2] == "kill":
        while len(runner.state()["turns"]) < 1:
            await asyncio.sleep(0.01)
        runner.update("message", lambda s: s.update(status="Running", inbox=[{"sender": "human", "text": "second durable message"}]))
        runner.wake.set()
        await task
    else:
        while len(runner.state()["turns"]) < 2:
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        store.close()
        print("RESUMED", flush=True)


asyncio.run(main())
