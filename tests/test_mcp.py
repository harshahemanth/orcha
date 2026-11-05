import sys
from pathlib import Path

import pytest

from orcha.config import Config
from orcha.daemon import Daemon
from orcha.mcp import MCPError, StdioClient


def server_config(timeout=2):
    return {"command": sys.executable, "args": [str(Path(__file__).with_name("mcp_server.py"))], "timeout": timeout, "trusted": True}


async def test_real_stdio_initialize_list_call_and_timeout():
    client = StdioClient(server_config(0.1))
    try:
        assert (await client.start())[0]["name"] == "echo"
        result = await client.request("tools/call", {"name": "echo", "arguments": {"text": "hello"}})
        assert result["content"][0]["text"] == "hello"
        with pytest.raises(MCPError, match="timed out"):
            await client.request("tools/call", {"name": "echo", "arguments": {"text": "stall"}})
    finally:
        await client.close()


async def test_skill_allowlist_controls_mcp_visibility(tmp_path):
    daemon = Daemon(Config(data_dir=str(tmp_path), mcp_servers={"demo": server_config()}, skills={"reader": {"system_prompt": "Read", "mcp_servers": ["demo"], "allowed_tools": ["mcp_demo_echo"]}}))
    await daemon.start()
    try:
        daemon.spawn("a", skill="reader")
        daemon.spawn("b")
        assert [s["function"]["name"] for s in daemon.tools.schemas(daemon.store.get("agents", "a"))] == ["mcp_demo_echo"]
        with pytest.raises(PermissionError):
            await daemon.tools.call("b", "mcp_demo_echo", {"text": "no"}, "b1")
        from orcha.permissions import ApprovalRequired
        with pytest.raises(ApprovalRequired):
            await daemon.tools.call("a", "mcp_demo_echo", {"text": "yes"}, "a1")
        daemon.set_permissions("a", {"tools": {"mcp_demo_echo": "allow"}})
        result = await daemon.tools.call("a", "mcp_demo_echo", {"text": "yes"}, "a1")
        assert result["content"][0]["text"] == "yes"
    finally:
        await daemon.close()
