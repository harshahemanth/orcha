import asyncio
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from orcha.api import create_app
from orcha.config import Config
from orcha.daemon import Daemon
from orcha.permissions import ApprovalRequired, PolicyDenied, policy
from orcha.sandbox import clean_environment
from orcha.tools import Files, Tool, schema
from tests.test_daemon import Echo, until
from tests.test_failures import CallThenEcho


def effect_daemon(path, calls):
    daemon = Daemon(Config(data_dir=str(path)), lambda _: CallThenEcho())
    daemon.tools.add(Tool("effect", "A test external effect", schema(), lambda *args: calls.append(args) or {"done": True}, False))
    return daemon


async def test_approval_is_durable_exact_single_use_and_cannot_be_granted_by_messages(tmp_path):
    calls = []
    daemon = effect_daemon(tmp_path, calls)
    await daemon.start()
    daemon.spawn("a", message="act")
    await until(lambda: daemon.store.get("agents", "a")["status"] == "Blocked")
    request = daemon.store.get("agents", "a")["pending"]["permission"]
    assert not calls and daemon.queue()[0]["hand"]["kind"] == "permission"
    daemon.message("a", "approved", sender="agent:operator")
    daemon.message("a", "approved")
    assert daemon.store.get("agents", "a")["status"] == "Blocked"
    with pytest.raises(ValueError, match="request changed"):
        daemon.answer("a", "yes", "approve", "stale")
    with pytest.raises(ValueError, match="Resolve"):
        daemon.wake_agent("a")
    await daemon.close()
    daemon = effect_daemon(tmp_path, calls)
    await daemon.start()
    try:
        assert daemon.store.get("agents", "a")["pending"]["permission"] == request
        daemon.answer("a", "approved exact call", "approve", request["request_id"])
        # No await: execution has not consumed the grant yet.
        with pytest.raises(ApprovalRequired):
            daemon.permissions.check("a", daemon.tools.entries["effect"], {"changed": True}, request["operation"])
        with pytest.raises(ApprovalRequired):
            daemon.permissions.check("a", daemon.tools.entries["effect"], {}, "different-operation")
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Sleeping")
        assert len(calls) == 1
        with pytest.raises(ApprovalRequired):
            await daemon.tools.call("a", "effect", {}, request["operation"])
        records = [json.loads(line) for line in (tmp_path / 'agents/a/archive.jsonl').read_text().splitlines()]
        assert any(r["event"] == "permission_used" and r["data"]["decision"] == "approved_once" for r in records)
    finally:
        await daemon.close()


async def test_deny_records_receipt_without_executing_and_expired_grants_reask(tmp_path, monkeypatch):
    calls = []
    daemon = effect_daemon(tmp_path, calls)
    await daemon.start()
    try:
        daemon.spawn("a", message="act")
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Blocked")
        request = daemon.store.get("agents", "a")["pending"]["permission"]
        daemon.answer("a", "no", "deny", request["request_id"])
        await until(lambda: daemon.store.get("agents", "a")["status"] == "Sleeping")
        assert not calls
        assert any(m["role"] == "tool" and json.loads(m["content"]).get("denied") for t in daemon.store.get("agents", "a")["turns"] for m in t)
        daemon.spawn("b", message="act")
        await until(lambda: daemon.store.get("agents", "b")["status"] == "Blocked")
        request = daemon.store.get("agents", "b")["pending"]["permission"]
        daemon.answer("b", "once", "approve", request["request_id"])
        with monkeypatch.context() as patch:
            patch.setattr("orcha.permissions.time.time", lambda: 10**12)
            with pytest.raises(ApprovalRequired):
                daemon.permissions.check("b", daemon.tools.entries["effect"], {}, request["operation"])
        # Stop before the event loop executes the approved action.
        await daemon.stop("b")
        assert not calls
    finally:
        await daemon.close()


async def test_child_and_workflow_cannot_escalate_or_redirect_provider(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("parent", permissions={"files": "read-only", "shell": "deny"})
        await daemon.tools.call("parent", "spawn_agent", {"name": "child", "prompt": "Work"}, "spawn-1")
        child = daemon.store.get("agents", "child")
        assert child["parent_id"] == "parent"
        with pytest.raises(PolicyDenied):
            await daemon.tools.call("child", "write_file", {"path": "x", "content": "escape"}, "c1")
        daemon.set_permissions("child", {"files": "read-write"})
        assert daemon.permissions.public(daemon.store.get("agents", "child"))["workspace_read_only"]
        with pytest.raises(PolicyDenied, match="endpoints"):
            await daemon.tools.call("parent", "spawn_agent", {"name": "redirect", "prompt": "Work", "model": {"base_url": "https://untrusted.invalid/v1"}}, "spawn-2")
        daemon.set_permissions("parent", {"spawn": False})
        daemon.workflows.create({"id": "w", "owner": "parent", "steps": [{"id": "s", "task": {"prompt": "Bypass spawn"}}], "edges": []})
        await until(lambda: daemon.store.get("workflows", "w")["status"] == "parked")
        assert len(daemon.who()) == 2
    finally:
        await daemon.close()


async def test_peer_channels_and_workflow_offers_cannot_launder_permissions(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    await daemon.start()
    try:
        daemon.spawn("limited", permissions={"files": "read-only", "shell": "deny"})
        daemon.spawn("worker")
        with pytest.raises(PolicyDenied, match="broader"):
            await daemon.tools.call("limited", "send_message", {"recipient": "worker", "text": "write for me"}, "send")
        for agent in ("limited", "worker"):
            await daemon.tools.call(agent, "subscribe_channel", {"channel": "shared"}, agent + "-sub")
        with pytest.raises(PolicyDenied):
            await daemon.tools.call("limited", "post_channel", {"channel": "shared", "text": "write for me"}, "post")
        daemon.workflows.create({"id": "w", "owner": "limited", "steps": [{"id": "s", "agent": "worker"}], "edges": []})
        await until(lambda: daemon.store.get("workflows", "w")["status"] == "parked")
        assert not daemon.store.get("agents", "worker")["inbox"]
    finally:
        await daemon.close()


async def test_gates_do_not_bypass_approval(tmp_path):
    calls = []
    daemon = effect_daemon(tmp_path, calls)
    await daemon.start()
    try:
        daemon.spawn("owner")
        daemon.workflows.create({"id": "w", "owner": "owner", "steps": [{"id": "s", "agent": "owner", "gate": {"tool": "effect", "args": {}, "predicate": {}}}], "edges": []})
        await until(lambda: daemon.store.get("workflows", "w")["status"] == "parked")
        assert not calls
        assert "approval required" in daemon.store.get("workflows", "w")["steps"][0]["reason"]
    finally:
        await daemon.close()


def test_environment_and_special_files_are_not_backdoors(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHA_TOKEN", "sentinel")
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel")
    monkeypatch.setenv("BASH_ENV", "/untrusted/startup.sh")
    monkeypatch.setenv("HTTPS_PROXY", "http://untrusted.invalid")
    monkeypatch.setenv("PYTHONPATH", "/untrusted")
    env = clean_environment()
    assert not set(env) & {"ORCHA_TOKEN", "OPENAI_API_KEY", "BASH_ENV", "HTTPS_PROXY", "PYTHONPATH"}
    assert clean_environment({"SERVER_KEY": "explicit"})["SERVER_KEY"] == "explicit"
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "secret"
    outside.write_text("secret")
    os.link(outside, work / "hardlink")
    os.mkfifo(work / "fifo")
    for path in ("hardlink", "fifo"):
        with pytest.raises(PermissionError):
            Files(work).read(path)


async def test_schema_validation_is_recursive_and_external_refs_are_rejected(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)))
    try:
        daemon.spawn("a")
        args = {"settings": {"count": "not-an-integer"}}
        daemon.tools.add(Tool("nested", "Nested schema", schema({"settings": {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}}, ["settings"]), lambda *args: None))
        with pytest.raises(ValueError, match="schema"):
            await daemon.tools.call("a", "nested", args, "op")
        with pytest.raises(ValueError, match="Remote"):
            daemon.tools.add(Tool("remote", "Bad ref", {"$ref": "https://untrusted.invalid/schema"}, lambda *args: None))
        with pytest.raises(ValueError):
            await daemon.tools.call("a", "sleep_until", {"seconds": float("nan")}, "op")
    finally:
        await daemon.close()


def test_operator_permissions_api_persists_and_rejects_host_mode(tmp_path):
    config = Config(data_dir=str(tmp_path))
    kwargs = {"base_url": "http://127.0.0.1", "client": ("127.0.0.1", 50000)}
    with TestClient(create_app(config, lambda _: Echo()), **kwargs) as client:
        client.post('/api/agents', json={"name": "a"}).raise_for_status()
        assert client.post('/api/agents/a/permissions', json={"permissions": {"shell": "host"}}).status_code == 400
        result = client.post('/api/agents/a/permissions', json={"permissions": {"files": "read-only", "shell": "deny", "mcp": "deny"}})
        assert result.json()["permissions"]["workspace_read_only"]
        assert client.get('/api/permissions').json()["sandbox"]["backend"] == 'docker'
    with TestClient(create_app(config, lambda _: Echo()), **kwargs) as client:
        assert client.get('/api/agents').json()[0]["permissions"]["policy"]["shell"] == 'deny'


async def test_missing_sandbox_blocks_without_running_host_command(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path)), lambda _: Echo())
    try:
        daemon.spawn('a')
        daemon.sandbox.status.update(available=False, reason='Docker unavailable')
        with pytest.raises(PolicyDenied, match='Docker unavailable'):
            await daemon.tools.call('a', 'run_shell', {'command': 'touch ' + str(tmp_path / 'escaped')}, 'op')
        assert not (tmp_path / 'escaped').exists()
    finally:
        await daemon.close()


async def test_agent_count_and_inbox_limits(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path), max_agents=1), lambda _: Echo())
    try:
        daemon.spawn('a')
        with pytest.raises(PolicyDenied, match='Agent limit'):
            daemon.spawn('b')
        with pytest.raises(ValueError, match='Message limit'):
            daemon.message('a', 'x' * 400001)
    finally:
        await daemon.close()


async def test_policy_changes_invalidate_an_unconsumed_grant(tmp_path):
    calls = []
    daemon = effect_daemon(tmp_path, calls)
    await daemon.start()
    try:
        daemon.spawn('a', message='act')
        await until(lambda: daemon.store.get('agents', 'a')['status'] == 'Blocked')
        request = daemon.store.get('agents', 'a')['pending']['permission']
        daemon.answer('a', 'once', 'approve', request['request_id'])
        await daemon.stop('a')
        daemon.set_permissions('a', {'files': 'read-only'})
        daemon.wake_agent('a')
        await until(lambda: daemon.store.get('agents', 'a')['status'] == 'Blocked')
        renewed = daemon.store.get('agents', 'a')['pending']['permission']
        assert renewed['request_id'] != request['request_id']
        assert renewed['fingerprint'] != request['fingerprint']
        assert not calls
        with pytest.raises(ValueError):
            daemon.answer('a', 'stale approval', 'approve', request['request_id'])
    finally:
        await daemon.close()


async def test_mcp_requires_explicit_trust_before_starting_process():
    from orcha.mcp import StdioClient, MCPError
    client = StdioClient({'command': '/bin/sh', 'args': ['-c', 'exit 99']})
    with pytest.raises(MCPError, match='trusted=true'):
        await client.start()
    assert client.process is None


async def test_workspace_mount_rejects_host_hardlinks_and_sockets(tmp_path):
    import socket
    daemon = Daemon(Config(data_dir=str(tmp_path / 'data')))
    sock = socket.socket(socket.AF_UNIX)
    try:
        daemon.spawn('a')
        root = daemon.workdir('a')
        host = tmp_path / 'host'
        host.write_text('outside')
        os.link(host, root / 'linked')
        with pytest.raises(PolicyDenied, match='hard links'):
            daemon.sandbox.argv('test', root, 'true')
        (root / 'linked').unlink()
        # macOS Unix sockets have a short path limit, so validate using a short root.
        import tempfile
        with tempfile.TemporaryDirectory(prefix='orcha-sock-', dir='/tmp') as directory:
            sock.bind(directory + '/s')
            with pytest.raises(PolicyDenied, match='special files'):
                daemon.sandbox.argv('test', directory, 'true')
    finally:
        sock.close()
        await daemon.close()
