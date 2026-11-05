import asyncio

import pytest

from orcha.tools import Files, run_process


def test_files_confine_traversal_absolute_paths_and_symlinks(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    files = Files(root)
    files.write("nested/hello.txt", "hello world")
    assert files.read("nested/hello.txt")["text"] == "hello world"
    assert files.search("world")["matches"][0]["line"] == 1
    (root / "escape").symlink_to(tmp_path, target_is_directory=True)
    (root / "link").symlink_to(root / "nested/hello.txt")
    for path in ("../secret", str(tmp_path / "secret"), "escape/secret", "link"):
        with pytest.raises((PermissionError, OSError)):
            files.read(path)
        with pytest.raises((PermissionError, OSError)):
            files.write(path, "bad")
    assert files.read("nested/hello.txt")["text"] == "hello world"


async def test_shell_output_bound_and_timeout(tmp_path):
    result = await run_process("printf hello", tmp_path)
    assert result["stdout"]["text"] == "hello"
    with pytest.raises(asyncio.TimeoutError):
        await run_process("sleep 30", tmp_path, timeout=0.1)
