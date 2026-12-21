"""Tests for the canonical read-only state.db inspection command."""

import os
import sqlite3
import subprocess
import sys

import pytest

from hermes_cli.state_db_cmd import query_state_db
from persistence import PermanentStoreError


def test_plugin_can_extend_state_db_but_not_replace_query(tmp_path):
    home = _make_db(tmp_path)
    plugin = home / "plugins" / "metadata-probe"
    plugin.mkdir(parents=True)
    (home / "config.yaml").write_text("plugins:\n  enabled: [metadata-probe]\n")
    (plugin / "plugin.yaml").write_text(
        'name: metadata-probe\nversion: "1.0.0"\nmanifest_version: 2\nkind: standalone\n'
    )
    (plugin / "__init__.py").write_text('''
def register(ctx):
    def setup(parser):
        parser.add_argument("--sample", required=True)
    for name in ("query", "sample"):
        ctx.register_cli_command(name, "probe", setup, lambda args: print(args.sample), parent="state-db")
''')

    def invoke(*args):
        return subprocess.run(
            [sys.executable, "-m", "hermes_cli.main", "state-db", *args],
            env={**os.environ, "HERMES_HOME": str(home), "HERMES_RUNTIME_DIR": str(tmp_path / "run")},
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout

    assert "plugin-result" in invoke("sample", "--sample", "plugin-result")
    assert "alpha" in invoke("query", "--sql", "SELECT body FROM messages")


def _make_db(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    connection = sqlite3.connect(home / "state.db")
    connection.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, body TEXT)")
    connection.executemany(
        "INSERT INTO messages(body) VALUES (?)",
        [("alpha",), ("beta",)],
    )
    connection.commit()
    connection.close()
    return home


def test_query_state_db_returns_named_rows(tmp_path):
    home = _make_db(tmp_path)

    result = query_state_db(
        "SELECT id, body FROM messages ORDER BY id",
        hermes_home=home,
    )

    assert result["columns"] == ["id", "body"]
    assert result["rows"] == [[1, "alpha"], [2, "beta"]]
    assert result["truncated"] is False
    assert result["sqlite_version"] == sqlite3.sqlite_version


def test_query_state_db_uses_shared_tracked_read_only_connection(tmp_path, monkeypatch):
    from hermes_cli import sqlite_safe_read

    home = _make_db(tmp_path)
    seen = {}
    original = sqlite_safe_read.connect_tracked

    def _tracked(path, **kwargs):
        seen["path"] = path
        seen["kwargs"] = kwargs
        return original(path, **kwargs)

    monkeypatch.setattr(sqlite_safe_read, "connect_tracked", _tracked)

    query_state_db("SELECT 1", hermes_home=home)

    assert str(seen["path"]).startswith("file:")
    assert seen["path"].endswith("?mode=ro")
    assert seen["kwargs"]["tracking_path"] == (home / "state.db").resolve()
    assert seen["kwargs"]["uri"] is True


def test_query_state_db_enforces_row_limit(tmp_path):
    home = _make_db(tmp_path)

    result = query_state_db(
        "SELECT id FROM messages ORDER BY id",
        hermes_home=home,
        max_rows=1,
    )

    assert result["rows"] == [[1]]
    assert result["truncated"] is True


def test_query_state_db_rejects_writes(tmp_path):
    home = _make_db(tmp_path)

    with pytest.raises(PermanentStoreError):
        query_state_db(
            "DELETE FROM messages",
            hermes_home=home,
        )

    connection = sqlite3.connect(home / "state.db")
    try:
        assert connection.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
    finally:
        connection.close()


def test_query_state_db_rejects_attach(tmp_path):
    home = _make_db(tmp_path)

    with pytest.raises(PermanentStoreError):
        query_state_db(
            "ATTACH DATABASE ':memory:' AS extra",
            hermes_home=home,
        )


def test_query_state_db_rejects_multiple_statements(tmp_path):
    home = _make_db(tmp_path)

    with pytest.raises(PermanentStoreError) as caught:
        query_state_db(
            "SELECT 1; SELECT 2",
            hermes_home=home,
        )
    assert isinstance(caught.value.__cause__, sqlite3.ProgrammingError)
