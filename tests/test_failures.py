import asyncio
import json

import pytest

from orcha.config import Config, ModelConfig
from orcha.daemon import Daemon
from orcha.runner import AgentRunner
from orcha.tools import Tool, schema
from tests.test_daemon import Echo, until


class CallThenEcho(Echo):
    async def complete(self, messages, tools, emit):
        if any(m["role"] == "tool" for m in messages):
            return await super().complete(messages, tools, emit)
        return {"message": {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "effect", "arguments": "{}"}}]}, "refused": False}


async def test_interrupted_effect_requires_resolution_and_is_not_replayed(tmp_path):
    started = asyncio.Event()
    calls = []
    async def effect(agent, op):
        calls.append(op)
        (tmp_path / "effect-happened").write_text("yes")
        started.set()
        await asyncio.Event().wait()
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: CallThenEcho())
    daemon.tools.add(Tool("effect", "External effect", schema(), effect, False))
    await daemon.start()
    daemon.spawn("a", message="act", permissions={"tools": {"effect": "allow"}})
    await asyncio.wait_for(started.wait(), 2)
    await daemon.close()
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: CallThenEcho())
    daemon.tools.add(Tool("effect", "External effect", schema(), effect, False))
    await daemon.start()
    try:
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Blocked")
        assert len(calls) == 1
        assert daemon.queue()[0]["hand"]["kind"] == "uncertain_tool"
        with pytest.raises(ValueError, match="action=retry or action=skip"):
            daemon.answer("a", "Continue")
        daemon.answer("a", "The effect already happened", "skip")
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Sleeping")
        assert len(calls) == 1
        records = [json.loads(l) for l in (tmp_path / "agents/a/archive.jsonl").read_text().splitlines()]
        assert any(r["event"] == "tool_resolved" for r in records)
    finally:
        await daemon.close()


async def test_inbox_arriving_mid_turn_is_not_overwritten(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    class Slow(Echo):
        async def complete(self, messages, tools, emit):
            started.set()
            await release.wait()
            return await super().complete(messages, tools, emit)
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Slow())
    await daemon.start()
    try:
        daemon.spawn("a", message="first")
        await started.wait()
        daemon.message("a", "second")
        release.set()
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Sleeping")
        assert len(daemon.store.get("agents", "a")["turns"]) == 2
        assert "second" in daemon.store.get("agents", "a")["turns"][1][0]["content"]
    finally:
        await daemon.close()


async def test_context_compacts_whole_turns_but_archive_keeps_history(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("a")
        runner = daemon.runners["a"]
        # ~6 × 700 tokens: more than a 2,048-token window holds, so older turns must be summarized.
        old = [[{"role": "user", "content": "historical " + "x" * 2100}, {"role": "assistant", "content": "a"}] for _ in range(6)]
        runner.update("turn", lambda s: s.update(turns=old, pending={"inputs": [{"role": "user", "content": "current"}]}), {"messages": [m for t in old for m in t]})
        cfg = ModelConfig(context_tokens=2048, max_tokens=128)
        messages = await runner.compact(Echo(), runner.state(), "system", [], cfg)
        assert len(runner.state()["turns"]) < len(old)
        assert runner.state()["summary"] == "durable answer"
        assert messages[-1]["content"] == "current"
        archive = (tmp_path / "agents/a/archive.jsonl").read_text()
        assert "historical " + "x" * 2100 in archive
    finally:
        await daemon.close()


async def test_errors_and_refusals_are_recent_work_not_decisions(tmp_path):
    class Failure:
        async def complete(self, *args):
            raise RuntimeError("test failure")
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Failure())
    await daemon.start()
    try:
        daemon.spawn("a", message="work")
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Error")
        # A failure is not a decision: it is reported as recent work, and "Needs you" stays empty.
        from orcha import insights
        assert daemon.queue() == [] and insights.needs(daemon) == []
        recent = insights.recent_work(daemon)
        assert recent[0]["outcome"] == "error" and "test failure" in recent[0]["reply"]
        class Refusal:
            async def complete(self, *args):
                return {"message": {"role": "assistant", "content": "Declined"}, "refused": True}
        daemon.client_factory = lambda _: Refusal()
        daemon.wake_agent("a")
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Refused")
        assert daemon.queue() == [] and insights.recent_work(daemon)[0]["outcome"] == "refused"
    finally:
        await daemon.close()


async def test_refusal_never_executes_attached_tool_calls(tmp_path):
    calls = []
    class RefusedCall(CallThenEcho):
        async def complete(self, *args):
            response = await super().complete(*args)
            response["refused"] = True
            return response
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: RefusedCall())
    daemon.tools.add(Tool("effect", "Effect", schema(), lambda *args: calls.append(1), False))
    await daemon.start()
    try:
        daemon.spawn("a", message="work")
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Refused")
        assert calls == []
    finally:
        await daemon.close()
