"""Real CLI discovery of the ``batumi-insights`` plugin's ``hermes state-db`` actions.

``insights-validate`` and ``insights-refresh-stage`` are not built in: core ``hermes state-db`` offers
``query`` alone, and the two actions exist only where the opt-in plugin is installed and loads
in-process. Each test runs the real CLI (``python -m hermes_cli.main``) in a child process against a
temporary ``HERMES_HOME`` holding the plugin exactly as ``.github/batumi-components.lock.yaml`` pins
it, copied from the sibling ``hermes-extensions`` checkout (never fetched). The actions' own behaviour
is the plugin's test suite; this file proves the wiring that replaced the built-ins.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = "batumi-insights"
NOT_A_COMMAND = "is not a `hermes state-db` command"
_MESSAGES = (
    "id,session_id,role,tool_name,timestamp,token_count,finish_reason,active,compacted,content,"
    "tool_calls"
)
_SESSIONS = tuple(
    "id,source,user_id,model,parent_session_id,started_at,ended_at,end_reason,"
    "message_count,tool_call_count,input_tokens,output_tokens,cache_read_tokens,"
    "cache_write_tokens,reasoning_tokens,title,billing_provider,billing_mode,"
    "estimated_cost_usd,actual_cost_usd,cost_status,cost_source,api_call_count,cwd,"
    "git_branch,git_repo_root,session_key,chat_id,chat_type,thread_id,display_name,"
    "archived,rewind_count".split(",")
)
_COUNTERS = tuple(
    "message_count,tool_call_count,input_tokens,output_tokens,cache_read_tokens,"
    "cache_write_tokens,reasoning_tokens,api_call_count,archived,rewind_count".split(
        ","
    )
)


def _git(checkout: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(checkout), *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.strip()


@pytest.fixture(scope="module")
def pinned_plugin() -> Path:
    """``plugins/batumi-insights`` of a sibling checkout whose plugin tree is the locked commit's.

    The sibling may sit ahead of the lock because other components move independently; what must
    match is this plugin's tree, unmodified in the working tree.
    """
    checkout = ROOT.parent / "hermes-extensions"
    path = f"plugins/{PLUGIN}"
    if not (checkout / path / "plugin.yaml").is_file():
        pytest.skip(f"no sibling hermes-extensions checkout carrying {path}")
    lock = yaml.safe_load(
        (ROOT / ".github" / "batumi-components.lock.yaml").read_text(
            encoding="utf-8-sig"
        )
    )
    commit = next(
        c["commit"] for c in lock["components"] if c["id"] == "hermes-extensions"
    )
    try:
        pinned_tree = _git(checkout, "rev-parse", f"{commit}:{path}")
        head_tree = _git(checkout, "rev-parse", f"HEAD:{path}")
        dirty = _git(checkout, "status", "--porcelain", "--", path)
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"cannot read the sibling hermes-extensions checkout: {exc}")
    if pinned_tree != head_tree or dirty:
        pytest.skip(
            f"sibling hermes-extensions does not hold {path} as locked at {commit[:12]}"
        )
    return checkout / path


@pytest.fixture
def home(tmp_path) -> Path:
    """A private ``HERMES_HOME`` whose WAL ``state.db`` carries the projection's tables."""
    hermes_home = tmp_path / "home"
    hermes_home.mkdir(mode=0o700)
    source = sqlite3.connect(hermes_home / "state.db")
    source.execute("pragma journal_mode=wal")
    source.execute("create table sessions (" + ",".join(_SESSIONS) + ")")
    source.execute("create table messages (" + _MESSAGES + ")")
    session = dict.fromkeys(_SESSIONS)
    session.update(
        dict.fromkeys(_COUNTERS, 0), id="s", source="cli", started_at=1, message_count=2
    )
    source.execute(
        "insert into sessions ("
        + ",".join(_SESSIONS)
        + ") values ("
        + ",".join("?" for _ in _SESSIONS)
        + ")",
        tuple(session[column] for column in _SESSIONS),
    )
    source.executemany(
        "insert into messages values (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, "s", "user", None, 1, 2, None, None, None, "PRIVATE", None),
            (9, "s", "assistant", None, 2, 3, "stop", 1, 0, "SECRET", "[]"),
        ],
    )
    source.commit()
    source.close()
    return hermes_home


def _schema_pin(db: Path) -> str:
    """The source-schema fingerprint both actions require, computed as the producer does."""
    source = sqlite3.connect(db)
    try:
        schema = list(
            source.execute(
                "select type,name,tbl_name,sql from sqlite_master "
                "where type in ('table','index') order by type,name"
            )
        )
    finally:
        source.close()
    objects = json.dumps(
        {"user_version": 0, "objects": schema}, separators=(",", ":"), default=str
    )
    return hashlib.sha256(objects.encode()).hexdigest()


def _install(home: Path, plugin: Path) -> None:
    """What ``hermes-extensions/install.sh`` does for this plugin: copy it under ``plugins/``."""
    shutil.copytree(
        plugin, home / "plugins" / PLUGIN, ignore=shutil.ignore_patterns("__pycache__")
    )


def _enable(home: Path, isolation: str | None = None) -> None:
    config = "plugins:\n  enabled: [batumi-insights]\n"
    if isolation:
        config += f"  isolation: {isolation}\n"
    (home / "config.yaml").write_text(config)


def _invoke(home: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", *argv],
        env={
            **os.environ,
            "HERMES_HOME": str(home),
            "HERMES_RUNTIME_DIR": str(home.parent / "runtime"),
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _actions(help_text: str) -> set[str]:
    listed = re.search(r"\{([^}]+)\}", help_text)
    assert listed, help_text
    return set(listed.group(1).split(","))


def test_core_state_db_keeps_query_without_insights_plugin(home):
    listed = _invoke(home, "state-db", "--help")
    assert listed.returncode == 0, listed.stderr
    actions = _actions(listed.stdout)
    assert "query" in actions
    assert actions.isdisjoint({"insights-validate", "insights-refresh-stage"})


def test_installed_plugin_needs_opt_in(tmp_path, home, pinned_plugin):
    _install(home, pinned_plugin)
    stage = tmp_path / "stage"
    refused = _invoke(
        home,
        "state-db",
        "insights-refresh-stage",
        "--stage-dir",
        str(stage),
        "--schema-sha256",
        "0" * 64,
    )
    assert refused.returncode == 2
    assert NOT_A_COMMAND in refused.stderr
    assert not stage.exists()


@pytest.mark.platforms("posix")
def test_enabled_plugin_answers_both_actions(home, pinned_plugin):
    _install(home, pinned_plugin)
    _enable(home)
    pin = _schema_pin(home / "state.db")
    listed = _invoke(home, "state-db", "--help")
    assert listed.returncode == 0, listed.stderr
    assert {"query", "insights-validate", "insights-refresh-stage"} <= _actions(listed.stdout)

    stage = home / "stage"
    refreshed = _invoke(
        home,
        "state-db",
        "insights-refresh-stage",
        "--stage-dir",
        str(stage),
        "--schema-sha256",
        pin,
    )
    assert refreshed.returncode == 0, refreshed.stderr
    receipt = json.loads(refreshed.stdout)
    assert receipt["complete"] is True
    assert (
        receipt["sessions"],
        receipt["messages"],
        receipt["message_high_water"],
    ) == (1, 2, 9)
    assert stat.S_IMODE(stage.stat().st_mode) == 0o700
    artifact = stage / "metadata-summary.db"
    assert stat.S_IMODE(artifact.stat().st_mode) == 0o600

    validated = _invoke(
        home,
        "state-db",
        "insights-validate",
        "--summary",
        str(artifact),
        "--schema-sha256",
        pin,
    )
    assert validated.returncode == 0, validated.stderr
    assert json.loads(validated.stdout)["complete"] is True
    assert "PRIVATE" not in refreshed.stdout + validated.stdout
    assert "SECRET" not in refreshed.stdout + validated.stdout

    assert _invoke(home, "insights", "--help").returncode == 0


@pytest.mark.platforms("posix")
def test_cli_refusal_is_generic_and_keeps_an_existing_stage(home, pinned_plugin):
    _install(home, pinned_plugin)
    _enable(home)
    stage = home / "occupied"
    stage.mkdir()
    marker = stage / "metadata-summary.db"
    marker.write_bytes(b"KEEP")
    refused = _invoke(
        home,
        "state-db",
        "insights-refresh-stage",
        "--stage-dir",
        str(stage),
        "--schema-sha256",
        _schema_pin(home / "state.db"),
    )
    assert refused.returncode == 1
    assert refused.stdout == ""
    assert refused.stderr.strip() == "Insights private stage refresh refused"
    assert marker.read_bytes() == b"KEEP"


def test_host_isolated_plugin_cannot_register_cli_actions(home, pinned_plugin):
    _install(home, pinned_plugin)
    _enable(home, isolation="host")
    refused = _invoke(
        home,
        "state-db",
        "insights-validate",
        "--summary",
        str(home / "state.db"),
        "--schema-sha256",
        "0" * 64,
    )
    assert refused.returncode == 2
    assert NOT_A_COMMAND in refused.stderr
