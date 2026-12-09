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


def test_artifact_listing_skips_symlinks_and_temp_files(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    files = Files(root)
    files.write("report.md", "# Report")
    files.write("out/data.csv", "a,b\n1,2\n")
    (root / ".orcha-inprogress").write_text("partial")
    (tmp_path / "secret").write_text("host secret")
    (root / "leak").symlink_to(tmp_path / "secret")
    (root / "dirlink").symlink_to(tmp_path, target_is_directory=True)
    paths = {a["path"] for a in files.listing()["artifacts"]}
    assert paths == {"report.md", "out/data.csv"}
    assert files.raw("out/data.csv") == b"a,b\n1,2\n"
    for path in ("leak", "../secret", "dirlink/secret"):
        with pytest.raises((PermissionError, OSError)):
            files.raw(path)
    with pytest.raises(ValueError):
        files.raw("report.md", limit=3)
