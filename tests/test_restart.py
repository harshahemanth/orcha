import json
import subprocess
import sys


def test_sigkill_mid_turn_resumes_last_checkpoint(tmp_path):
    worker = [sys.executable, "-m", "tests.restart_worker", str(tmp_path)]
    process = subprocess.Popen(worker + ["kill"], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "MID_TURN"
        process.kill()
        process.wait(timeout=5)
        state = json.loads((tmp_path / "agents/worker/state.json").read_text())
        assert len(state["turns"]) == 1
        assert state["pending"]["inputs"][0]["content"] == "[human] second durable message"
        resumed = subprocess.run(worker + ["resume"], capture_output=True, text=True, timeout=10)
        assert resumed.returncode == 0, resumed.stderr
        assert "RESUMED" in resumed.stdout
        state = json.loads((tmp_path / "agents/worker/state.json").read_text())
        assert [turn[-1]["content"] for turn in state["turns"]] == ["first checkpoint", "recovered second durable message"]
        assert state["pending"] is None
        assert state["status"] == "Sleeping"
        records = [json.loads(line) for line in (tmp_path / "agents/worker/archive.jsonl").read_text().splitlines()]
        assert len([r for r in records if r["event"] == "turn"]) == 2
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
