"""Evidence and exact source-field guards for native completion transactions."""
from __future__ import annotations

import sqlite3
from typing import Optional


def expected_task_matches(conn: sqlite3.Connection, task_id: str, fields: dict) -> bool:
    """Called inside the caller's write transaction; never opens or nests one.

    Values are exact raw SQLite values. Field names are dictionary selectors,
    not SQL; unknown/empty mappings refuse rather than silently weaken a CAS.
    """
    if type(fields) is not dict or not fields or any(type(key) is not str for key in fields):
        raise ValueError('expected completion fields must be a nonempty mapping')
    cursor = conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,))
    row = cursor.fetchone()
    if row is None:
        return False
    actual = dict(zip([column[0] for column in cursor.description], row))
    if not set(fields).issubset(actual):
        raise ValueError('unknown expected completion field')
    return all(type(actual[key]) is type(value) and actual[key] == value for key, value in fields.items())


def gate_empty_completion(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    result: Optional[str],
    summary: Optional[str],
) -> None:
    """Refuse a completion that would leave the card with no evidence.

    Review approvals are exempt: a human vouches for the card and
    ``_REVIEW_APPROVED_NOTE`` is the documented record.
    """
    from hermes_cli import kanban_db as kb
    row = conn.execute(
        "SELECT status, result FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return
    if row["status"] == "review":
        return
    stored = row["result"]
    if kb._substantive_text(result) or kb._substantive_text(summary) or kb._substantive_text(stored):
        return
    with kb.write_txn(conn):
        kb._append_event(
            conn, task_id, "completion_blocked_empty_result",
            {
                "result_preview": kb._first_line(result, 200) or None,
                "summary_preview": kb._first_line(summary, 200) or None,
            },
        )
    raise kb.EmptyCompletionError(task_id)

HELD_FIELDS = frozenset({
    "id", "title", "body", "assignee", "created_at", "workspace_kind", "workspace_path",
    "model_override", "provider_override", "max_runtime_seconds", "completion_contract",
    "skills", "goal_mode", "goal_max_turns", "reasoning_effort", "workflow_template_id",
    "current_step_key",
})


def held_identity(fields, task_id: str) -> bool:
    return (type(fields) is dict and fields.keys() == HELD_FIELDS
            and fields["id"] == task_id and fields["completion_contract"] == "local-only")


def allows_completion(task_id, scheduled, fields, metadata, force, run_id) -> bool:
    if type(scheduled) is not bool:
        return False
    if not scheduled:
        return True
    return (not force and run_id is None and held_identity(fields, task_id)
            and isinstance(metadata, dict) and metadata.get("parent_owned_delivery") is True)


def clear_scheduled_worker_start(
    conn: sqlite3.Connection, task_id: str, *, expected_fields: dict,
    expected_worker_started_at: str, expected_closed_run_id: int, reason: str,
) -> bool:
    """Clear one exact inactive held-worker hint without changing task status.

    This maintenance operation is not exposed by agent tools. It requires the
    complete raw card identity and a caller-selected closed scheduled run.
    The prior hint is retained in an audit event; run history is not rewritten.
    """
    from hermes_cli import kanban_db as kb

    if (not held_identity(expected_fields, task_id)
            or type(expected_worker_started_at) is not str
            or not 0 < len(expected_worker_started_at) <= 512
            or type(expected_closed_run_id) is not int or expected_closed_run_id <= 0
            or type(reason) is not str or not 0 < len(reason.strip()) <= 512):
        return False
    with kb.write_txn(conn):
        if not expected_task_matches(conn, task_id, expected_fields):
            return False
        if not kb._parents_satisfied(conn, task_id):
            return False
        latest = conn.execute(
            "SELECT id, status, outcome, ended_at FROM task_runs "
            "WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,),
        ).fetchone()
        if (latest is None or latest['id'] != expected_closed_run_id
                or latest['status'] != 'scheduled' or latest['outcome'] != 'scheduled'
                or latest['ended_at'] is None):
            return False
        if conn.execute(
            "SELECT count(*) FROM task_runs WHERE task_id = ? "
            "AND (ended_at IS NULL OR status = 'running')", (task_id,),
        ).fetchone()[0]:
            return False
        changed = conn.execute(
            "UPDATE tasks SET worker_started_at = NULL "
            "WHERE id = ? AND status = 'scheduled' "
            "AND completion_contract = 'local-only' AND current_run_id IS NULL "
            "AND claim_lock IS NULL AND worker_pid IS NULL "
            "AND worker_started_at = ?", (task_id, expected_worker_started_at),
        ).rowcount
        if changed != 1:
            return False
        kb._append_event(conn, task_id, 'scheduled_worker_start_cleared',
                      {'reason': reason.strip(),
                       'prior_worker_started_at': expected_worker_started_at,
                       'closed_run_id': expected_closed_run_id},
                      run_id=expected_closed_run_id)
    return True
