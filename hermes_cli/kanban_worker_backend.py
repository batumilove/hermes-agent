"""Root-selected external Kanban worker handoff, before local owner admission.

A missing policy retains native dispatch. A present invalid policy refuses; backend
failure never falls through to local inference. Existing tasks precede the cutover.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys

POLICY = Path('/etc/hermes-kanban-worker/backend.json')


def trusted(path):
    """Read root-held regular files without trusting a writable ancestor or alias."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('backend path must be absolute')
    for component in (*reversed(path.parents), path):
        info = component.lstat()
        if component.is_symlink() or info.st_uid != 0 or info.st_gid != 0 or info.st_mode & 0o022:
            raise ValueError('backend custody refused')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('backend file refused')
    with path.open('rb') as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError('backend file identity changed')
        raw = handle.read(65537)
    if len(raw) > 65536:
        raise ValueError('backend file too large')
    return raw


def policy(path):
    try:
        Path(path).lstat()
    except FileNotFoundError:
        return None
    # An existing but inaccessible/aliased/invalid policy must never select
    # local inference. Check absence before POSIX custody for unconfigured hosts.
    raw = trusted(path)
    value = json.loads(raw)
    if type(value) is not dict or set(value) != {'schema', 'created_after', 'handler', 'board_roots', 'databases'}:
        raise ValueError('invalid backend policy')
    if type(value['schema']) is not int or value['schema'] != 1:
        raise ValueError('invalid backend schema')
    if type(value['created_after']) is not int or value['created_after'] < 0:
        raise ValueError('invalid backend cutover')
    roots = value['board_roots']
    if type(roots) is not list or not 0 < len(roots) <= 8 or any(
            type(root) is not str or not Path(root).is_absolute() or '..' in Path(root).parts
            for root in roots):
        raise ValueError('invalid backend board roots')
    databases = value['databases']
    if type(databases) is not list or len(databases) > 8 or any(
            type(p) is not str or not Path(p).is_absolute() or '..' in Path(p).parts
            for p in databases):
        raise ValueError('invalid backend database scope')
    if type(value['handler']) is not str:
        raise ValueError('invalid backend command')
    trusted(value['handler'])
    return value


def route(params, board_db, *, policy_path=POLICY):
    """Return backend exit status, or None for a task outside the installed cutover."""
    selected = policy(policy_path)
    if selected is None:
        return None
    db_path = Path(board_db).resolve(strict=True)
    if str(db_path) not in selected['databases'] and (db_path.name != 'kanban.db' or str(db_path.parent.parent) not in selected['board_roots']):
        return None
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            'SELECT id,created_at,status,current_run_id,claim_lock FROM tasks WHERE id=?',
            (params['task_id'],),
        ).fetchone()
        admitted = connection.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='owner_admitted' LIMIT 1",
            (params['task_id'],),
        ).fetchone()
    if row is None:
        raise ValueError('backend task missing')
    if row['created_at'] < selected['created_after'] or admitted is not None:
        return None
    if (row['status'], row['current_run_id'], row['claim_lock']) != (
            'running', params['run_id'], params['claim_lock']):
        raise ValueError('backend claim mismatch')
    from hermes_constants import get_hermes_home
    profile_home = str(get_hermes_home())
    request = dict(params, schema=1, db=str(db_path), created_at=row['created_at'],
                   profile_home=profile_home)
    # The child uses the parent's interpreter, then canonical PM activation for
    # its assigned profile. Project paths and provider secrets are not forwarded.
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'TZ') if key in os.environ}
    env['HERMES_HOME'] = profile_home
    result = subprocess.run(
        [sys.executable, '-I', '-B', selected['handler']],
        input=json.dumps(request), encoding="utf-8", env=env, check=False, timeout=4200,
    )
    return result.returncode
