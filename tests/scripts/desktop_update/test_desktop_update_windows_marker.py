"""Native Windows marker behavior, isolated within the existing per-file deadline."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time
import pytest
from tests.scripts.desktop_update.windows_marker_support import MARKER
from tests.scripts.desktop_update.windows_marker_support import _creation_time
from tests.installation_launcher_fixture import publish_fixture_launcher
from tests.scripts.desktop_update.windows_handoff_support import _dead_pid, _wait_for_log
from tests.scripts.desktop_update.windows_marker_support import HOLD_CLI, SCRIPT, _marker_lines
from tests.waiting import wait_until
from tests.scripts.desktop_update.windows_marker_support import _run

pytest_plugins = ["tests.scripts.desktop_update.windows_marker_support"]


@pytest.mark.platforms("windows")
def test_claim_is_the_first_action_and_writes_a_v2_body(tmp_path: Path) -> None:
    pid, code, out = _run(tmp_path, "-SelfTestMarker", "-NoMarkerCleanup")
    assert code == 0, out
    lines = (tmp_path / MARKER).read_bytes().decode().split("\n")
    assert lines[0] == str(pid)
    assert lines[2].startswith("ct:") and len(lines[2].split(".")[-1]) == 3, lines
    log = (
        (tmp_path / "logs/desktop-update-handoff.log")
        .read_text(encoding="utf-8-sig")
        .splitlines()
    )
    # Nothing (UI, Add-Type'd console helpers, probes) logs before the claim.
    assert "claimed update marker" in log[0], log


@pytest.mark.platforms("windows")
@pytest.mark.parametrize("ct_matches", [True, False])
def test_live_foreign_owner_refuses_and_reused_pid_is_reclaimed(
    tmp_path: Path,
    sleeper: subprocess.Popen,
    ct_matches: bool,
) -> None:
    ct = (
        _creation_time(sleeper.pid) if ct_matches else "1000.000"
    )  # wrong ct = pid reuse
    body = f"{sleeper.pid}\n{int(time.time())}\nct:{ct}\n".encode()
    (tmp_path / MARKER).write_bytes(body)
    pid, code, out = _run(tmp_path, "-SelfTestMarker", "-NoMarkerCleanup")
    if ct_matches:
        assert code == 2, out
        assert (tmp_path / MARKER).read_bytes() == body
        # A refused run changed nothing and owns no result (A4): the other update reports.
        assert not (tmp_path / ".hermes-update-result.json").exists()
    else:
        assert code == 0, out
        lines = (tmp_path / MARKER).read_bytes().decode().split("\n")
        assert lines[0] == str(pid) and lines[2].startswith("ct:"), lines


@pytest.mark.platforms("windows")
def test_dead_owner_marker_is_reclaimed_and_released(tmp_path: Path) -> None:
    (tmp_path / MARKER).write_bytes(
        f"{_dead_pid()}\n{int(time.time())}\nct:5.000\n".encode()
    )
    pid, code, out = _run(tmp_path, "-SelfTestMarker")
    assert code == 0, out
    assert not (tmp_path / MARKER).exists()
    log = (tmp_path / "logs/desktop-update-handoff.log").read_text(encoding="utf-8-sig")
    assert f"claimed update marker (pid {pid})" in log
    assert "removed update marker (owned)" in log


def _take_freed_pid(pid: int, done) -> subprocess.Popen | None:
    """Start suspended processes until Windows hands one of them ``pid`` (it reuses a freed pid
    within a second) and keep that one; None once ``done()`` holds or the budget runs out."""
    for _ in range(3000):
        if done():
            return None
        proc = subprocess.Popen(['cmd', '/c', 'exit'], creationflags=0x4)   # CREATE_SUSPENDED
        if proc.pid == pid:
            return proc
        proc.kill()
        proc.wait()
    return None


@pytest.mark.platforms('windows')
def test_custodian_releases_the_marker_when_another_process_reuses_the_update_pid(tmp_path: Path) -> None:
    """The custodian of a killed hand-off waits on the update process itself, not on its pid. Once
    the update exits, Windows gives that pid to the next process it starts; that process must
    not keep the marker live, nor be handed the marker as if it were still the update."""
    install = tmp_path / 'checkout'
    publish_fixture_launcher(install, HOLD_CLI)
    home = tmp_path / 'home'; home.mkdir()
    hold = tmp_path / 'release-update'
    marker = home / MARKER
    script = subprocess.Popen(
        ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(SCRIPT),
         '-InstallRoot', str(install), '-NoUi'],
        cwd=tmp_path, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={**os.environ, 'HERMES_HOME': str(home), 'HERMES_RUNTIME_DIR': str(tmp_path / 'empty-store'),
             'HANDOFF_HOLD': str(hold)},
    )
    squatter = None
    try:
        # The pid file is written by the resumed update itself, so the delegate is running (the
        # delegate line is published while it is still suspended).
        wait_until(lambda: Path(str(hold) + '.pid').exists() or script.poll() is not None, timeout=120,
                   what='the update child to start')
        assert script.poll() is None, 'update child never started'
        delegates = [line for line in _marker_lines(marker) if line.startswith('delegate:')]
        assert delegates, _marker_lines(marker)
        delegate = int(delegates[0].split()[0].split(':')[1])
        subprocess.run(['taskkill', '/F', '/PID', str(script.pid)], capture_output=True, check=True)
        script.wait(timeout=30)
        _wait_for_log(home, f'update hand-off pid {script.pid} is gone')   # the custodian took over

        hold.touch()   # the update exits; its pid is free for the next process unless still held
        squatter = _take_freed_pid(delegate, lambda: not marker.exists())
        wait_until(lambda: not marker.exists(), timeout=30, interval=0.2,
                   what=f'the custodian to release the marker (pid {delegate} reused: {squatter is not None})')
    finally:
        hold.touch()
        if squatter is not None:
            squatter.kill()
            squatter.wait()
        if script.poll() is None:
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(script.pid)], capture_output=True, check=False)
            script.wait()
