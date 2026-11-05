import json
import os
import signal
import subprocess
import sys
import time

import pytest

from orcha.store import Store


def test_journal_recovers_missing_snapshot_and_torn_tail(tmp_path):
    store = Store(tmp_path)
    store.commit("agents", "a", {"status": "Running", "inbox": ["keep me"]}, "message")
    path = tmp_path / "agents/a"
    (path / "state.json").write_text("broken")
    with (path / "archive.jsonl").open("ab") as stream:
        stream.write(b'{"seq":2')
    store.close()
    store = Store(tmp_path)
    assert store.get("agents", "a")["inbox"] == ["keep me"]
    assert len((path / "archive.jsonl").read_text().splitlines()) == 1
    store.close()


def test_corrupt_complete_record_is_never_silently_discarded(tmp_path):
    store = Store(tmp_path)
    store.commit("agents", "a", {"value": 1}, "created")
    store.close()
    path = tmp_path / "agents/a/archive.jsonl"
    path.write_text(path.read_text().replace('["value"],1', '["value"],2'))
    with pytest.raises(RuntimeError, match="Corrupt journal"):
        Store(tmp_path)


def test_single_writer(tmp_path):
    store = Store(tmp_path)
    with pytest.raises(RuntimeError, match="Another daemon"):
        Store(tmp_path)
    store.close()


def test_snapshot_failure_prevents_further_commits_until_recovery(tmp_path, monkeypatch):
    import orcha.store as module
    store = Store(tmp_path)
    store.commit("agents", "a", {"value": 1}, "created")
    original = module.atomic_json
    def fail(*args):
        raise OSError("Simulated disk error")
    monkeypatch.setattr(module, "atomic_json", fail)
    with pytest.raises(OSError):
        store.commit("agents", "a", {"value": 2}, "checkpoint")
    with pytest.raises(RuntimeError, match="restart required"):
        store.commit("agents", "a", {"value": 3}, "invalid-followup")
    store.close()
    monkeypatch.setattr(module, "atomic_json", original)
    store = Store(tmp_path)
    assert store.get("agents", "a")["value"] == 2
    store.close()


def test_sigkill_between_journal_and_snapshot(tmp_path):
    script = '''
import time, sys
import orcha.store as module
s = module.Store(sys.argv[1])
s.commit("agents", "a", {"value": 1}, "created")
def crash_window(*args):
    print("DURABLE", flush=True)
    time.sleep(60)
module.atomic_json = crash_window
s.commit("agents", "a", {"value": 2}, "checkpoint")
'''
    process = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "DURABLE"
        process.kill()
        process.wait(timeout=5)
        store = Store(tmp_path)
        assert store.get("agents", "a")["value"] == 2
        store.close()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
