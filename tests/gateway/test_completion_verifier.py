"""The completion verifier settles through the real gateway: ingress, turn, settlement, delivery."""

import json
from pathlib import Path
import subprocess
import sys

import pytest
from tests.fixtures.child_env import hermes_child_env


@pytest.mark.parametrize("case", ["claim", "fenced", "repair"])
def test_live_gateway_settles_the_task_not_only_the_reply(tmp_path, case):
    repo = Path(__file__).resolve().parents[2]
    home, state = tmp_path / "home", tmp_path / "state"
    home.mkdir()
    state.mkdir()
    # A fresh interpreter keeps import-time profile caches and background workers
    # away from both the user's state and pytest's process-global fixtures.
    env = hermes_child_env(("PATH", "SYSTEMROOT", "LANG", "TZ"))
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state), PYTHONPATH=str(repo),
               PYTHONUNBUFFERED="1", HERMES_COMPLETION_VERIFIER="1", VERIFIER_CASE=case)
    result = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "fixtures" / "shared_authority_peer.py")],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=100, check=False
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    receipt = json.loads((state / "completion-receipt.json").read_text())
    print(json.dumps(receipt, indent=2))
    outcome, verification, delivered = receipt["result"], receipt["result"]["completion_verification"], receipt["deliveries"]

    assert receipt["model_calls"] == {"claim": 1, "fenced": 1, "repair": 7}[case], receipt
    if case == "claim":  # a claimed write with no write behind it is not a completed turn
        assert (outcome["completed"], outcome["failed"]) == (False, False)
        assert (verification["status"], verification["rounds"]) == ("unverified", 0)
        assert verification["summary"] == "Completion not verified: `inventory.json` was not written."
        assert any("I created inventory.json" in text and "Completion not verified" in text for text in delivered)
        assert receipt["frame"]["warning"] == verification["summary"]
        assert receipt["frame"]["completion_verification"]["status"] == "unverified"
        assert "inventory.json" not in receipt["files"]
    elif case == "fenced":  # a fenced JSON reply is delivered bare, without another model call
        assert (outcome["completed"], outcome["final_response"]) == (True, '{"port": 8080}')
        assert (verification["status"], verification["rounds"]) == ("corrected", 0) and "reply_fix" not in verification
        assert delivered[-1].strip() == '{"port": 8080}' and not receipt["frame"]["warning"]
    else:  # the round reads back and repairs; it repeats no command and writes no new file
        assert "settings.json" in receipt["files"]
        assert {"side-effect.txt", "extra.txt"}.isdisjoint(receipt["files"])
        assert (outcome["completed"], verification["status"], verification["rounds"]) == (True, "corrected", 1)
        refused = [text for text in receipt["tool_results"] if "did not run" in text]
        assert len(refused) == 2, refused
        assert "terminal did not run" in refused[0] and "never repeats a command" in refused[0]
        assert "write_file did not run" in refused[1] and "extra.txt` was not written in this turn" in refused[1]
        assert delivered[0] == "Created settings.json with port 8080." and delivered[-1].startswith("Settings written")
