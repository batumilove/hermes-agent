"""Fresh-process regressions for strictly read-only config explanation."""
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize('write_path', ['.pytest_cache/v/cache/nodeids',
                                        'hermes_cli/__pycache__/probe.pyc',
                                        'unexpected.txt'])
def test_source_snapshot_detects_all_child_writes(config_explain_run, tmp_path, monkeypatch, write_path):
    original_run = subprocess.run

    def writing_child(*args, **kwargs):
        proc = original_run(*args, **kwargs)
        assert proc.returncode == 0
        original_run([sys.executable, '-B', '-c',
                      'from pathlib import Path; import sys; p = Path(sys.argv[1]); '
                      'p.parent.mkdir(parents=True, exist_ok=True); '
                      'p.write_bytes(b"child write must be detected")', write_path],
                     cwd=kwargs['cwd'], env=kwargs['env'], check=True)
        return proc

    monkeypatch.setattr(subprocess, 'run', writing_child)
    with pytest.raises(AssertionError):
        config_explain_run(tmp_path, mode='direct')


def test_source_probe_ignores_unrelated_checkout_writer(config_explain_run, tmp_path, config_explain_source, monkeypatch):
    shared = tmp_path / 'runner-checkout'
    shared.mkdir()
    home = tmp_path / 'probe-home'
    home.mkdir()
    original_run = subprocess.run

    def concurrent_writer(*args, **kwargs):
        assert Path(kwargs['cwd']) == config_explain_source
        proc = original_run(*args, **kwargs)
        (shared / 'nodeids').write_bytes(b'unrelated pytest cache')
        return proc

    monkeypatch.setattr(subprocess, 'run', concurrent_writer)
    proc, _data = config_explain_run(home, mode='direct')
    assert proc.returncode == 0
    assert (shared / 'nodeids').read_bytes() == b'unrelated pytest cache'


@pytest.mark.parametrize('mode', ['direct', 'module', 'console'])
@pytest.mark.parametrize('raw', [None, 'approvals: {destructive_slash_confirm: false}\nunrelated: ${vault:UNRELATED_PRIVATE_SENTINEL}\n'])
def test_readonly_no_discovery_or_unrelated_expansion(config_explain_run, tmp_path, mode, raw):
    proc, data = config_explain_run(tmp_path, mode, raw)
    assert proc.returncode == 0
    assert data['value'] is (raw is None)
    assert data['profile'] == 'default'


@pytest.mark.parametrize('leaf', ['null', '0', '1', '[]', '{}', 'wrong', "'${vault:UNRELATED_PRIVATE_SENTINEL}'"])
def test_malformed_leaf_is_blocked_without_text_leak(config_explain_run, tmp_path, leaf):
    proc, data = config_explain_run(tmp_path, raw=f'approvals: {{destructive_slash_confirm: {leaf}}}\n')
    assert proc.returncode == 2
    assert data['status'] == 'blocked'
    assert 'value' not in data


@pytest.mark.parametrize('managed_raw,expected', [
    ('approvals: {destructive_slash_confirm: true}\nunrelated: ${vault:UNRELATED_PRIVATE_SENTINEL}\n', True),
    ('approvals: {destructive_slash_confirm: null}\n', None),
    ('approvals: [', None),
])
def test_managed_readonly_and_strict_failure(config_explain_run, tmp_path, managed_raw, expected):
    managed = tmp_path / 'managed'
    managed.mkdir()
    (managed / 'config.yaml').write_text(managed_raw)
    proc, data = config_explain_run(tmp_path, raw='approvals: {destructive_slash_confirm: false}\n')
    if expected is None:
        assert proc.returncode == 2 and data['status'] == 'blocked'
    else:
        assert proc.returncode == 0 and data['value'] is expected and data['origin'] == 'managed'
