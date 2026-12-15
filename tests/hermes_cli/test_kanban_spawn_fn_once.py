"""The dispatcher calls ``spawn_fn(task, workspace, board=board)`` exactly once per claim, through the real
kanban store and dispatcher with the assignee a real profile. ``spawn_fn`` is the dispatcher's own injection
point for starting a worker; legacy callbacks accept only the task and workspace."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.profiles import create_profile


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    create_profile("worker", no_alias=True, no_skills=True, seed_model=False)
    kb.init_db()
    return home


@pytest.mark.parametrize("error", [ValueError("task has no assignee"), TypeError("bad goal_max_turns")])
def test_an_error_inside_spawn_is_not_retried_without_the_board(kanban_home, error):
    """A ``ValueError``/``TypeError`` raised INSIDE ``spawn_fn`` is a spawn failure, never a cue to call
    it again without ``board`` (which would place the worker on the default board instead of the one
    the task was claimed from)."""
    boards = []

    def spawn_refuses(task, workspace, board=None):
        boards.append(board)
        raise error

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        kbd.dispatch_once(conn, spawn_fn=spawn_refuses, failure_limit=5)
        outcomes = [r["outcome"] for r in conn.execute("SELECT outcome FROM task_runs WHERE task_id = ?", (tid,))]
    assert len(boards) == 1, f"spawn_fn ran {len(boards)} times"
    assert outcomes == ["spawn_failed"]


def test_legacy_spawn_receives_the_claim_once(kanban_home):
    claims = []

    def spawn(task, workspace):
        claims.append((task.id, task.current_run_id))

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="legacy", assignee="worker")
        kbd.dispatch_once(conn, spawn_fn=spawn)
        run_ids = conn.execute("SELECT id FROM task_runs WHERE task_id = ?", (tid,)).fetchall()
    assert len(run_ids) == 1
    assert claims == [(tid, run_ids[0]["id"])]
