"""A store's post-response action table comes back on its one declared shape, whatever older shape it had.

The shape repair runs on every writable open whatever the schema version says: an interrupted rollout can
leave the early fork table (no terminal ``blocked`` state, no private lineage payload) under a current
version. The rebuilt table and its indexes are the declared DDL, the rows survive, and a store already on
that shape is left untouched.
"""

import sqlite3

import pytest

from persistence.sqlite._holder import StoreHolder

ACTIONS = "gateway_post_response_actions"
LEGACY_COLUMNS = (
    "obligation_id", "ordinal", "action_key", "action_kind", "session_key_hash", "session_lineage_hash",
    "session_identifier_payload", "payload_json", "state", "owner_pid", "owner_started_at", "attempts",
    "created_at", "updated_at", "next_retry_at", "last_error",
)
# The table as an early fork builds declared it: the state CHECK has no ``blocked``.
EARLY_ACTIONS = """CREATE TABLE gateway_post_response_actions (
    obligation_id TEXT NOT NULL REFERENCES delivery_obligations(obligation_id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0), action_key TEXT NOT NULL UNIQUE,
    action_kind TEXT NOT NULL CHECK (length(action_kind) > 0),
    session_key_hash TEXT NOT NULL, session_lineage_hash TEXT NOT NULL,
    session_identifier_payload TEXT NOT NULL, {lineage_column} payload_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'done', 'failed')),
    owner_pid INTEGER, owner_started_at INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    next_retry_at REAL, last_error TEXT, PRIMARY KEY (obligation_id, ordinal)
)"""
NOW = 1_800_000_000.0


def _shape(holder):
    """The action table's columns, index names and table SQL."""
    info = holder._conn.execute(f"PRAGMA table_info({ACTIONS})").fetchall()
    indexes = [row[0] for row in holder._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? ORDER BY name", (ACTIONS,))]
    sql = holder._conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (ACTIONS,)).fetchone()[0]
    return [tuple(row) for row in info], indexes, sql


def _write_receipt(holder):
    holder.create_final_delivery_and_barrier(
        obligation_id="receipt", session_key="session", session_lineage="lineage", platform="telegram",
        chat_id="1", thread_id=None, content="final", actions=[{"action_kind": "after_response", "payload": {}}])


def _replace_with_early_table(path, *, keep_lineage_payload):
    """Swap the declared table for the early one, keeping its rows (the payload column only when asked)."""
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(f"ALTER TABLE {ACTIONS} RENAME TO actions_current")
        conn.execute(EARLY_ACTIONS.format(
            lineage_column="session_lineage_payload TEXT NOT NULL DEFAULT ''," if keep_lineage_payload else ""))
        columns = LEGACY_COLUMNS
        if keep_lineage_payload:
            columns = (*columns[:7], "session_lineage_payload", *columns[7:])
        conn.execute(f"INSERT INTO {ACTIONS} ({', '.join(columns)}) SELECT {', '.join(columns)} FROM actions_current")
        conn.execute("DROP TABLE actions_current")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("keep_lineage_payload", [False, True])
def test_early_action_table_is_rebuilt_to_the_declared_shape_and_keeps_its_rows(tmp_path, keep_lineage_payload):
    path, reference = tmp_path / "state.db", tmp_path / "reference.db"
    with StoreHolder(path) as db:
        _write_receipt(db)
    _replace_with_early_table(path, keep_lineage_payload=keep_lineage_payload)

    with StoreHolder(reference) as fresh:
        declared = _shape(fresh)
    with StoreHolder(path) as healed:
        assert _shape(healed) == declared
        assert healed._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert healed._conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert healed._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='gateway_post_response_actions_legacy'").fetchone() is None
        with healed._read_ctx() as conn:
            # A row that predates the private lineage payload gets the declared default; a kept one keeps its value.
            assert conn.execute("SELECT session_lineage_payload FROM gateway_post_response_actions").fetchone()[0] == (
                "lineage" if keep_lineage_payload else "")
        # The widened CHECK admits the terminal state the retry budget converges to.
        claimed, = healed.claim_ready_post_response_actions(now=NOW)
        assert healed.fail_post_response_action(claimed.action_key, claimed_attempt=claimed.claim_attempt,
                                                max_attempts=1, error="terminal", now=NOW)
        assert healed.get_post_response_barrier_diagnostics("receipt")[0]["state"] == "blocked"
        # The rebuilt child still cascades from its receipt.
        healed._execute_write(lambda conn: conn.execute("DELETE FROM delivery_obligations WHERE obligation_id='receipt'"))
        assert healed.get_post_response_barrier_diagnostics("receipt") == []


def test_store_on_the_declared_shape_is_left_untouched_on_reopen(tmp_path):
    path = tmp_path / "state.db"
    with StoreHolder(path) as db:
        _write_receipt(db)
        before = _shape(db)
        rootpage = db._conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE type='table' AND name=?", (ACTIONS,)).fetchone()[0]
    with StoreHolder(path) as reopened:
        assert _shape(reopened) == before
        assert reopened._conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE type='table' AND name=?", (ACTIONS,)).fetchone()[0] == rootpage
        assert reopened.has_post_response_barrier("session", "lineage")
