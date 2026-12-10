"""Read-only profile selection and startup failure behavior for config explain."""
import json
import os
import subprocess
import sys

import pytest

from tests.hermes_cli.config_explain.fixtures import (
    KEY,
    snapshot,
)


@pytest.mark.parametrize('flags,sticky,profile,basis,value', [
    ((), None, 'default', 'environment', True),
    ((), 'work', 'work', 'sticky', False),
    (('-p', 'default'), 'work', 'default', 'explicit', True),
    (('--profile=WORK',), 'work', 'work', 'explicit', False),
])
def test_profile_selection(config_explain_run, tmp_path, flags, sticky, profile, basis, value):
    proc, data = config_explain_run(tmp_path, flags=flags, sticky=sticky)
    assert proc.returncode == 0
    assert data['profile'] == profile
    assert data['profile_selection'] == basis
    assert data['value'] is value


@pytest.mark.parametrize('error_type', [OSError, RuntimeError, ImportError])
def test_profile_resolution_failure_keeps_startup_without_exception_text(tmp_path, monkeypatch, capsys, error_type):
    from hermes_cli import profile_selection, profiles

    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(sys, 'argv', ['hermes', '-p', 'work', 'chat'])

    def fail(_name):
        raise error_type('UNRELATED_PRIVATE_SENTINEL')

    monkeypatch.setattr(profiles, 'resolve_profile_env', fail)
    profile_selection._apply_profile_override()
    assert os.environ['HERMES_HOME'] == str(home)
    assert sys.argv == ['hermes', '-p', 'work', 'chat']
    assert profile_selection.explicit_cli_profile() is None
    output = capsys.readouterr()
    assert output.out == ''
    assert output.err == 'Warning: profile override failed, using default\n'


def test_platform_default_identity(config_explain_run, tmp_path):
    proc, data = config_explain_run(tmp_path, env_home=False)
    assert proc.returncode == 0
    assert data['profile'] == 'default'
    assert data['profile_selection'] == 'default'


def test_missing_managed_scope_and_custom_home_identity(tmp_path, config_explain_source):
    home = tmp_path / 'custom-home'
    home.mkdir()
    (home / '.env').write_text('HERMES_HOME=/must-not-be-loaded\n')
    env = {'PATH': os.environ['PATH'], 'HOME': str(tmp_path), 'HERMES_HOME': str(home),
           'HERMES_MANAGED_DIR': str(tmp_path / 'missing'), 'PYTHONDONTWRITEBYTECODE': '1'}
    before = snapshot(tmp_path)
    proc = subprocess.run([sys.executable, '-B', '-m', 'hermes_cli.main', 'config', 'explain', KEY, '--json'],
                          check=False, cwd=config_explain_source, env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and proc.stderr == ''
    data = json.loads(proc.stdout)
    assert data['home'] == str(home)
    # The canonical home primitive, not a basename heuristic, owns the identity.
    assert data['profile'] == 'default'
    assert data['managed_key_present'] is False
    assert snapshot(tmp_path) == before
