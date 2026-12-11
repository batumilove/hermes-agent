"""Private full-source copies and filesystem/content probes for config explain."""
import hashlib
import json
import os
from functools import partial
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
KEY = 'approvals.destructive_slash_confirm'


@pytest.fixture(scope='module')
def config_explain_source(tmp_path_factory):
    # Copy every tracked input, not just today's import closure. Other canonical
    # test-file workers may write caches in ROOT, but never in this private tree.
    source = tmp_path_factory.mktemp('explain-source')
    tracked = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT, check=True,
                             capture_output=True).stdout.decode().split('\0')
    copied_directories = set()
    for name in filter(None, tracked):
        original, copied = ROOT / name, source / name
        if copied.parent not in copied_directories:
            copied.parent.mkdir(parents=True, exist_ok=True)
            copied_directories.add(copied.parent)
        if original.is_symlink():
            copied.symlink_to(os.readlink(original))
        else:
            shutil.copyfile(original, copied)
    return source


def snapshot(root):
    # DirEntry caches file types: avoid restatting all tracked files for every
    # before/after probe, while still hashing every file's complete contents.
    result = {}
    pending = [(root, Path())]
    while pending:
        directory, relative = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name == '.git':
                    continue
                key = relative / entry.name
                if entry.is_dir():
                    result[str(key)] = 'dir'
                    if not entry.is_symlink():
                        pending.append((entry.path, key))
                else:
                    with open(entry.path, 'rb') as contents:
                        result[str(key)] = hashlib.sha256(contents.read()).hexdigest()
    return result


def _run(source, tmp_path, mode='module', raw=None, flags=(), sticky=None, env_home=True):
    home = tmp_path / '.hermes'
    home.mkdir(exist_ok=True)
    managed = tmp_path / 'managed'
    managed.mkdir(exist_ok=True)
    if raw is not None:
        (home / 'config.yaml').write_text(raw)
    if sticky:
        named = home / 'profiles' / sticky
        named.mkdir(parents=True, exist_ok=True)
        (named / 'config.yaml').write_text('approvals: {destructive_slash_confirm: false}\n')
        (home / 'active_profile').write_text(sticky)
    env = {'PATH': os.environ['PATH'], 'HOME': str(tmp_path),
           'HERMES_MANAGED_DIR': str(managed), 'PYTHONDONTWRITEBYTECODE': '1'}
    if env_home:
        env['HERMES_HOME'] = str(home)
    args = [*flags, 'config', 'explain', KEY, '--json']
    if mode == 'direct':
        cmd = [sys.executable, '-B', '-c',
               'import json,sys; from hermes_cli.config_explain import explain_config; '
               f'print(json.dumps(explain_config({KEY!r}))); '
               'assert "hermes_cli.config" not in sys.modules; '
               'assert "hermes_cli.providers" not in sys.modules; '
               'assert "hermes_bootstrap" not in sys.modules']
    elif mode == 'console':
        cmd = [sys.executable, '-B', '-c', 'from hermes_cli.main import main; main()', *args]
    else:
        cmd = [sys.executable, '-B', '-m', 'hermes_cli.main', *args]
    before, source_before = snapshot(tmp_path), snapshot(source)
    proc = subprocess.run(cmd, check=False, cwd=source, env=env, text=True, capture_output=True, timeout=30)
    assert snapshot(tmp_path) == before
    assert snapshot(source) == source_before
    assert proc.stderr == '', proc.stderr
    assert 'UNRELATED_PRIVATE_SENTINEL' not in proc.stdout + proc.stderr
    return proc, json.loads(proc.stdout)


@pytest.fixture
def config_explain_run(config_explain_source):
    return partial(_run, config_explain_source)
