"""Real messaging ingress and authenticated WS must share one warm agent."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from tests.fixtures.child_env import hermes_child_env


def test_messaging_then_authenticated_ws_reuses_live_agent(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    # A fresh interpreter keeps import-time profile caches and background workers
    # away from both the user's state and pytest's process-global fixtures.
    env = hermes_child_env(("PATH", "SYSTEMROOT", "LANG", "TZ"))
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state),
               PYTHONPATH=str(repo), PYTHONUNBUFFERED="1")
    result = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "fixtures" / "shared_authority_peer.py")],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=100, check=False
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    receipt = json.loads((state / "receipt.json").read_text())
    print(json.dumps(receipt, indent=2))
    assert receipt["messaging_completed"], receipt
    assert receipt["unauthenticated_rejected"], receipt
    assert receipt["ws_completed"], receipt
    assert receipt["same_agent"], receipt


@pytest.mark.platforms("linux")
# off/write: checkpoint resumption does not take the lost turn back (resume gated off; a mutation
# disqualifies it), so #164405's settlement owns it — the turn settles interrupted, never re-runs,
# and the safe row plus the lost turn's follower reach the model. model/read: resumption requeues
# the turn and the fixture replays it from its verified evidence (read adds one tool call).
@pytest.mark.parametrize("resume,expected", [("off", 2), ("model", 3), ("read", 4), ("write", 2)])
def test_native_queue_survives_owner_kill_without_replaying_unknown(tmp_path, resume, expected):
    repo = Path(__file__).resolve().parents[2]
    home, state = tmp_path / 'home', tmp_path / 'state'
    home.mkdir()
    state.mkdir()
    env = hermes_child_env(('PATH', 'LANG', 'TZ'))
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state),
               PYTHONPATH=str(repo), PYTHONUNBUFFERED='1', AUTHORITY_PROBE_MODE='crash',
               HERMES_UNATTENDED_RESUME='0' if resume == 'off' else '1', RESUME_CASE=resume)
    command = [sys.executable, str(Path(__file__).parent / 'fixtures' / 'shared_authority_peer.py')]
    with (state / 'owner.log').open('w+') as log:
        child = subprocess.Popen(command, cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 90
            while not (state / 'crash-ready.json').exists():
                if child.poll() is not None or time.monotonic() > deadline:
                    log.seek(0)
                    pytest.fail(log.read())
                time.sleep(0.05)
            child.kill()
            assert child.wait(timeout=10) < 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    if resume == 'read':
        (state / 'inventory.txt').write_text('SECOND_READ_SHOULD_NOT_HAPPEN')
    if resume == 'write':
        assert (state / 'result.txt').read_text().strip() == 'WRITTEN_ONCE'
    env['AUTHORITY_PROBE_MODE'] = 'recover'
    for expected_calls in (expected, 0):
        result = subprocess.run(command, cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=70, check=False)
        assert result.returncode == 0, result.stdout + '\n' + result.stderr
        receipt = json.loads((state / 'recovery-receipt.json').read_text())
        assert receipt['model_calls'] == expected_calls, receipt
        print(json.dumps(receipt, indent=2))


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("case", ["silent", "unavailable", "cron", "stop"])
def test_live_watchdog_retires_failed_request_and_settles_once(tmp_path, case):
    home, state = tmp_path / "home", tmp_path / "state"
    home.mkdir()
    state.mkdir()
    env = hermes_child_env(("PATH", "LANG", "TZ"))
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state),
               PYTHONPATH=str(Path(__file__).resolve().parents[2]), PYTHONUNBUFFERED="1",
               HERMES_UNATTENDED_RESUME="1", WATCHDOG_CASE=case)
    result = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "fixtures" / "shared_authority_peer.py")],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=85, check=False)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
