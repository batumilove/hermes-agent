"""Native Windows commit outcome behavior, isolated within the existing per-file deadline."""

from __future__ import annotations

from pathlib import Path
import time
import pytest
from tests.scripts.desktop_update import windows_commit_outcome_support
from tests.scripts.desktop_update.windows_commit_outcome_support import _handoff


@pytest.mark.platforms("windows")
def test_verify_failure_after_a_committed_update_is_ok_with_warnings(
    tmp_path: Path,
) -> None:
    code, out, argv, result, _ = _handoff(tmp_path, verify="raise SystemExit(3)\n")
    assert code == 0, out
    assert (result["ok"], result["exit_code"], result["manual"]) == (True, 0, True), (
        result
    )
    assert [w.split(":")[0] for w in result["warnings"]] == ["verify"], result
    assert result["message"].startswith("Hermes was updated, but"), result
    assert "previous version" not in result["message"]
    # The fleet the Desktop stopped is still brought back.
    assert argv[-1] == ["gateway", "start", "--all"], argv


@pytest.mark.platforms("windows")
def test_result_is_atomic_json_carrying_started_at_and_warnings(tmp_path: Path) -> None:
    started = int(time.time()) - 5
    code, out, _, result, home = _handoff(
        tmp_path, HERMES_UPDATE_STARTED_AT=str(started)
    )
    assert code == 0, out
    assert (result["ok"], result["started_at"], result["warnings"]) == (
        True,
        started,
        [],
    ), result
    assert not list(home.glob(".hermes-update-result.json.*.tmp"))


@pytest.mark.platforms("windows")
def test_a_result_that_cannot_be_published_leaves_no_tmp_file(tmp_path: Path) -> None:
    # Write-Result's Move/Replace fail (the result path is a directory): its <result>.<pid>.tmp
    # must not be left beside it, one per hand-off, forever.
    code, out, _, result, home = _handoff(
        tmp_path,
        "-NoGateway",
        prepare=lambda home, _install: (home / ".hermes-update-result.json").mkdir(),
    )
    assert code == 0, out
    assert result is None
    assert not list(home.glob(".hermes-update-result.json.*.tmp")), list(home.iterdir())


RECEIPT_CLI = """
import ctypes, json, os, subprocess, sys, time
from pathlib import Path
def main():
    if '--version' in sys.argv:
        print('Install directory: ' + str(Path(__file__).resolve().parents[1])); return 0
    if '--help' in sys.argv:
        if os.environ.get('HANDOFF_HELP_HANG'):
            time.sleep(600)
        print('--keep-stash'); return 0
    with Path(os.environ['HANDOFF_CALLS']).open('a') as stream:
        stream.write(json.dumps(sys.argv[1:]) + '\\n')
    if sys.argv[1:2] != ['update']:
        return 0
    busy = float(os.environ.get('HANDOFF_BUSY_SECONDS', '0'))
    end = time.monotonic() + busy
    while time.monotonic() < end:   # pipe-silent, CPU-busy (download/extract shape)
        pass
    if os.environ.get('HANDOFF_DELEGATE'):
        # Leave a live process running under the claim, named on line 4.
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        Path(os.environ['HANDOFF_DELEGATE']).write_text(str(child.pid))
        # update_lock's delegate line: pid + creation time (GetProcessTimes, limited rights).
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(k32.OpenProcess(0x1000, False, child.pid))
        times = [ctypes.c_ulonglong() for _ in range(4)]
        k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times])
        k32.CloseHandle(handle)
        ct = times[0].value / 1e7 - 11644473600
        marker = Path(os.environ['HERMES_HOME']) / '.hermes-update-in-progress'
        head = marker.read_bytes().decode().split('\\n')[:3]
        marker.write_bytes(('\\n'.join(head) + '\\ndelegate:%d ct:%.3f\\n' % (child.pid, ct)).encode())
    if os.environ.get('HANDOFF_HANG'):
        print(os.environ['HANDOFF_HANG'], flush=True)
        time.sleep(300)
    receipt = os.environ.get('HANDOFF_RECEIPT')   # this run's finalized receipt: outcome[,correlation]
    if receipt:
        outcome, correlation = (receipt.split(',') + [''])[:2]
        receipt_dir = Path(os.environ['HERMES_HOME']) / 'logs' / 'update_receipts'
        receipt_dir.mkdir(parents=True, exist_ok=True)
        record = json.dumps({'correlation_id': correlation or os.environ.get('HERMES_UPDATE_CORRELATION_ID'),
                             'outcome': outcome, 'finished_at': '2026-10-05T12:00:00+00:00'}, indent=2)
        if os.environ.get('HANDOFF_PM_OVERWRITES_LATEST'):
            (receipt_dir / 'latest-update.json').write_text(record, encoding='utf-8')
            (receipt_dir / 'latest.json').write_text(
                json.dumps({'kind': 'sync', 'outcome': 'ok', 'finished_at': '2026-10-05T12:00:01+00:00'}, indent=2),
                encoding='utf-8',
            )
        elif os.environ.get('HANDOFF_OLD_PARENT_CLOSED'):   # new child left it open; a pre-PMF-01 parent closed it
            open_copy = json.loads(record)
            open_copy.update(outcome='running', finished_at=None)
            (receipt_dir / 'latest-update.json').write_text(json.dumps(open_copy, indent=2), encoding='utf-8')
            (receipt_dir / 'latest.json').write_text(record, encoding='utf-8')
        else:
            (receipt_dir / 'latest.json').write_text(record, encoding='utf-8')
        return int(os.environ.get('HANDOFF_EXIT', '0'))
    if os.environ.get('HANDOFF_OUTPUT'):   # a run that stops before its commit point
        print(os.environ['HANDOFF_OUTPUT'], flush=True)
        return int(os.environ.get('HANDOFF_EXIT', '0'))
    print('Update complete!', flush=True)
    return 0
if __name__ == '__main__':
    sys.exit(main())
"""


@pytest.mark.platforms('windows')
def test_verify_failure_after_a_committed_update_is_ok_with_warnings(tmp_path: Path) -> None:
    code, out, argv, result, _ = _handoff(tmp_path, verify='raise SystemExit(3)\n')
    assert code == 0, out
    assert (result['ok'], result['exit_code'], result['manual']) == (True, 0, True), result
    assert [w.split(':')[0] for w in result['warnings']] == ['verify'], result
    assert result['message'].startswith('Hermes was updated, but'), result
    assert 'previous version' not in result['message']
    # The fleet the Desktop stopped is still brought back.
    assert argv[-1] == ['gateway', 'start', '--all'], argv


@pytest.mark.platforms('windows')
def test_result_is_atomic_json_carrying_started_at_and_warnings(tmp_path: Path) -> None:
    started = int(time.time()) - 5
    code, out, _, result, home = _handoff(tmp_path, HERMES_UPDATE_STARTED_AT=str(started))
    assert code == 0, out
    assert (result['ok'], result['started_at'], result['warnings']) == (True, started, []), result
    assert not list(home.glob('.hermes-update-result.json.*.tmp'))


@pytest.mark.platforms('windows')
def test_a_result_that_cannot_be_published_leaves_no_tmp_file(tmp_path: Path) -> None:
    # Write-Result's Move/Replace fail (the result path is a directory): its <result>.<pid>.tmp
    # must not be left beside it, one per hand-off, forever.
    code, out, _, result, home = _handoff(
        tmp_path, '-NoGateway', prepare=lambda home, _install: (home / '.hermes-update-result.json').mkdir())
    assert code == 0, out
    assert result is None
    assert not list(home.glob('.hermes-update-result.json.*.tmp')), list(home.iterdir())


@pytest.mark.platforms('windows')
@pytest.mark.parametrize(('receipt', 'ok'), [('interrupted', True), ('partial', True), ('interrupted,another-run', False),
                                             ('failed', False)])
def test_nonzero_exit_after_the_commit_point_is_installed_with_a_followup(tmp_path: Path, receipt: str, ok: bool) -> None:
    # Contract C3: `hermes update` exits 130 / 1 AFTER its commit point (Ctrl-C after the code
    # moved, a parked autostash). Its own receipt (matched by the correlation id) says so: the
    # result must report the update installed with an owed follow-up, never "update failed".
    code, out, argv, result, _ = _handoff(tmp_path, HANDOFF_RECEIPT=receipt, HANDOFF_EXIT='130')
    if ok:
        assert code == 0, out
        assert (result['ok'], result['exit_code'], result['manual']) == (True, 0, True), result
        assert result['message'].startswith('Hermes was updated, but'), result
        assert [w.split(':')[0] for w in result['warnings']] == ['update'], result
        assert argv[-1] == ['gateway', 'start', '--all'], argv   # the post-commit steps still run
    else:
        assert code == 130, out
        assert (result['ok'], result['exit_code']) == (False, 130), result


@pytest.mark.platforms('windows')
def test_unanswered_github_is_named_instead_of_the_exit_code(tmp_path: Path) -> None:
    """The line ``hermes update`` really prints for an unanswered fetch reaches the update window."""
    from hermes_cli.update_cmd_git import GITHUB_UNREACHABLE_NOTICE
    code, out, _, result, _ = _handoff(tmp_path, HANDOFF_OUTPUT=GITHUB_UNREACHABLE_NOTICE, HANDOFF_EXIT='1')
    assert code == 1, out
    assert (result['ok'], result['exit_code']) == (False, 1), result
    assert result['message'].startswith("Update failed: GitHub couldn't be reached."), result


@pytest.mark.platforms('windows')
def test_committed_receipt_survives_intervening_pm_sync_in_latest_json(tmp_path: Path) -> None:
    """PMF-01: a PM sync overwriting ``latest.json`` must not blind ``windows.ps1`` to a committed
    update recorded in ``latest-update.json``."""
    monkeypatch.setattr(windows_commit_outcome_support, "CLI", RECEIPT_CLI)
    code, out, argv, result, _ = _handoff(
        tmp_path, HANDOFF_RECEIPT='interrupted', HANDOFF_EXIT='130', HANDOFF_PM_OVERWRITES_LATEST='1',
    )
    assert code == 0, out
    assert (result['ok'], result['exit_code'], result['manual']) == (True, 0, True), result
    assert result['message'].startswith('Hermes was updated, but'), result
    assert argv[-1] == ['gateway', 'start', '--all'], argv


@pytest.mark.platforms('windows')
def test_run_left_open_in_latest_update_but_closed_by_pre_pmf01_parent_is_committed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Updating FROM a pre-PMF-01 release: the new completion child's open copy stays in
    ``latest-update.json`` when the old parent, Ctrl-C'd after the commit point, closes the run
    in ``latest.json`` only. The hand-off still sees the commit."""
    monkeypatch.setattr(windows_commit_outcome_support, "CLI", RECEIPT_CLI)
    code, out, argv, result, _ = _handoff(
        tmp_path, HANDOFF_RECEIPT='interrupted', HANDOFF_EXIT='130', HANDOFF_OLD_PARENT_CLOSED='1',
    )
    assert code == 0, out
    assert (result['ok'], result['exit_code'], result['manual']) == (True, 0, True), result
    assert result['message'].startswith('Hermes was updated, but'), result
    assert argv[-1] == ['gateway', 'start', '--all'], argv
