"""Behavior of held local-only tasks and the optional VM worker handoff."""
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    kb.init_db()
    conn = kbc.connect()
    try:
        yield conn
    finally:
        conn.close()


def test_held_card_requires_unchanged_identity_and_an_idle_worker(board):
    tid = kb.create_task(board, title="held", assignee="default", completion_contract="local-only")
    task = kb.claim_task(board, tid)
    assert kb.schedule_task(board, tid, expected_run_id=task.current_run_id)
    row = board.execute(
        "SELECT id,title,body,assignee,created_at,workspace_kind,workspace_path,model_override,"
        "provider_override,max_runtime_seconds,completion_contract,skills,goal_mode,goal_max_turns,"
        "reasoning_effort,workflow_template_id,current_step_key FROM tasks WHERE id=?", (tid,),
    ).fetchone()
    fields = dict(row)
    options = dict(result="delivered", expected_fields=fields, complete_scheduled=True)
    assert not kb.complete_task(board, tid, **options)
    options["metadata"] = {"parent_owned_delivery": True}
    board.execute("UPDATE tasks SET worker_started_at='boot:42' WHERE id=?", (tid,))
    board.commit()
    assert not kb.complete_task(board, tid, **options)
    clear = dict(expected_fields=fields, expected_worker_started_at="boot:42", reason="closed")
    assert not kb.clear_scheduled_worker_start(board, tid, **clear, expected_closed_run_id=task.current_run_id + 1)
    assert kb.clear_scheduled_worker_start(board, tid, **clear, expected_closed_run_id=task.current_run_id)
    assert not kb.complete_task(board, tid, **{**options, "expected_fields": dict(fields, title="changed")})
    assert kb.get_task(board, tid).status == "scheduled"
    assert kb.complete_task(board, tid, **options)
    assert kb.get_task(board, tid).status == "done"
    assert board.execute("SELECT count(*) FROM task_events WHERE kind='scheduled_worker_start_cleared'").fetchone()[0] == 1


def test_worker_handoff_obeys_policy_cutover_and_claim(board, tmp_path, monkeypatch):
    from hermes_cli import kanban_worker_backend as backend

    tid = kb.create_task(board, title="route", assignee="default")
    task = kb.claim_task(board, tid)
    params = dict(task_id=tid, run_id=task.current_run_id, claim_lock=task.claim_lock)
    db = kb.kanban_db_path()
    config = tmp_path / "backend.json"
    assert backend.route(params, db, policy_path=config) is None
    handler = tmp_path / "handler.py"
    handler.write_text("import sys,json\nreq=json.load(sys.stdin)\nsys.exit(17 if req['schema']==1 else 1)\n")
    policy = dict(schema=1, handler=str(handler), created_after=task.created_at + 1,
                  board_roots=[str(tmp_path.resolve())], databases=[str(db.resolve())])
    config.write_text(json.dumps(policy))
    with pytest.raises(ValueError):
        backend.route(params, db, policy_path=config)
    monkeypatch.setattr(backend, "trusted", lambda path: Path(path).read_bytes())
    assert backend.route(params, db, policy_path=config) is None
    policy["created_after"] = task.created_at
    config.write_text(json.dumps(policy))
    with pytest.raises(ValueError, match="claim mismatch"):
        backend.route(dict(params, claim_lock="stale"), db, policy_path=config)
    assert backend.route(params, db, policy_path=config) == 17
    board.execute("INSERT INTO task_events(task_id,kind,created_at) VALUES (?, 'owner_admitted', 1)", (tid,))
    board.commit()
    assert backend.route(params, db, policy_path=config) is None


def test_backend_failure_does_not_fall_back_to_native_owner(board, monkeypatch):
    from hermes_cli import kanban_worker_backend, kanban_worker_client

    tid = kb.create_task(board, title="managed", assignee="default")
    task = kb.claim_task(board, tid)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(task.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", task.claim_lock)
    monkeypatch.setattr(kanban_worker_backend, "route", lambda params, db: 17)
    monkeypatch.setattr(kanban_worker_client, "run", lambda *args: pytest.fail("native owner invoked"))
    assert kanban_worker_client.main() == 17
