"""A crash-left turn must not re-ledger a reply its own live receipt already owes (thread 236641, 2026-12-13).

The live path ledgers ``text + footer`` (``FooteredReply``) under a receipt that carries the turn's active-turn
token; the boot path re-ledgers the transcript ``text`` without the footer under a different obligation id.
The dedupe is exact: the same turn token, or the same content with or without the one-line footer.
"""

from __future__ import annotations

import time

import pytest

from gateway import delivery_ledger as dl
from gateway.run import GatewayRunner
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.test_delivery_ledger import _fresh_db  # noqa: F401  (isolated ledger store per test)
from tests.gateway.test_delivery_ledger import _holder, _row
from tests.gateway.test_post_response_delivery import (
    FinalResponseHandoff,
    _close_runner,
    _entry,
    _event,
    _runner,
    _source,
    phase2_env as _shared_phase2_env,
)

TEXT = "Here is the answer you asked for."
FOOTER = "gpt-6.3-astra · 12% · ~/.hermes"
KEY = "agent:main:telegram:dm:42:236641"
SINCE = time.time() - 60


@pytest.fixture(name="phase2_env")
def _phase2_env(tmp_path, monkeypatch):
    return _shared_phase2_env.__wrapped__(tmp_path, monkeypatch)


def _live_receipt(token, content, session_key=KEY, oid="live-1"):
    """What ``_prepare_final_response_handoff`` leaves behind: a pending row owned by this process."""
    with dl._store() as store:
        store.coordination.create_final_delivery_and_barrier(
            obligation_id=oid, session_key=session_key, platform="telegram", chat_id="42",
            thread_id="236641", content=content, actions=[], turn_token=token)
        store.coordination.mark_final_delivery_attempting(oid)
        store.coordination.settle_final_delivery(oid, delivered=True)


def _crash(content, token, session_key=KEY, oid="crash-1", since=SINCE):
    dl.record_crash_left_reply(obligation_id=oid, session_key=session_key, platform="telegram", chat_id="42",
                               thread_id="236641", content=content, since=since, turn_token=token)


def _count():
    with _holder()._read_ctx() as conn:
        return conn.execute("SELECT COUNT(*) FROM delivery_obligations").fetchone()[0]


# ── the incident: delivered live row has the footer, the crash-left text does not ───────────────────────

def test_footer_mismatch_same_turn_is_not_reledgered():
    _live_receipt("turn-1", f"{TEXT}\n\n{FOOTER}")
    _crash(TEXT, "turn-1")
    assert _count() == 1 and _row("crash-1") is None and _row("live-1")["state"] == "delivered"


def test_footer_mismatch_without_turn_token_is_not_reledgered():
    """A live receipt written before the token was recorded (the incident's own rows)."""
    _live_receipt(None, f"{TEXT}\n\n{FOOTER}")
    _crash(TEXT, "turn-1")
    assert _count() == 1 and _row("crash-1") is None


def test_same_turn_token_suppresses_whatever_text_the_live_receipt_holds():
    _live_receipt("turn-1", f"{TEXT}\n\nsecond paragraph\n\n{FOOTER}")
    _crash(TEXT, "turn-1")
    assert _count() == 1


def test_different_known_turns_do_not_coalesce_during_overlap():
    _live_receipt("turn-1", TEXT)
    _crash(TEXT, "turn-2")
    assert _count() == 2


def test_legacy_plain_paragraph_is_not_a_footer():
    _live_receipt(None, f"{TEXT}\n\nUnrelated paragraph")
    _crash(TEXT, "turn-2")
    assert _count() == 2


def test_exact_content_dedupe_still_holds_without_any_token():
    _live_receipt(None, TEXT)
    _crash(TEXT, None)
    assert _count() == 1


def test_undelivered_live_receipt_is_not_duplicated_and_still_owed():
    """Suppression never loses the reply: the live row stays owed, so the boot sweep sends that one."""
    with dl._store() as store:
        store.coordination.create_final_delivery_and_barrier(
            obligation_id="live-1", session_key=KEY, platform="telegram", chat_id="42", thread_id="236641",
            content=f"{TEXT}\n\n{FOOTER}", actions=[], turn_token="turn-1")
    _crash(TEXT, "turn-1")
    assert _count() == 1 and _row("live-1")["state"] == "pending"


# ── nothing broader than the same turn ──────────────────────────────────────────────────────────────────

def test_new_turn_with_identical_reply_is_owed():
    """A genuine new reply identical to an earlier one. The earlier receipt was ledgered before this turn
    began (``since`` is the new turn's start), so neither its token nor its content can stand for it."""
    _live_receipt("turn-0", f"{TEXT}\n\n{FOOTER}")
    _crash(TEXT, "turn-1", oid="crash-new", since=time.time() + 1)
    assert _row("crash-new") is not None and _row("crash-new")["state"] == "attempting"


def test_new_turn_with_identical_footerless_reply_is_owed():
    _live_receipt("turn-0", TEXT)
    _crash(TEXT, "turn-1", oid="crash-new", since=time.time() + 1)
    assert _row("crash-new") is not None


def test_other_session_route_is_never_deduped():
    """Same text and token on another chat / topic (session key carries the route)."""
    _live_receipt("turn-1", f"{TEXT}\n\n{FOOTER}")
    _crash(TEXT, "turn-1", session_key="agent:main:telegram:dm:42:236642", oid="crash-other")
    _crash(TEXT, "turn-1", session_key="agent:main:telegram:dm:43:236641", oid="crash-other-chat")
    assert _count() == 3 and _row("crash-other")["state"] == "attempting"


def test_a_multi_line_difference_is_another_reply():
    _live_receipt(None, f"{TEXT}\n\nfirst\nsecond")
    _crash(TEXT, None)
    assert _row("crash-1") is not None


def test_a_single_newline_difference_is_another_reply():
    _live_receipt(None, f"{TEXT}\n{FOOTER}")
    _crash(TEXT, None)
    assert _row("crash-1") is not None


def test_a_changed_reply_is_owed_without_token():
    _live_receipt(None, f"{TEXT} edited.\n\n{FOOTER}")
    _crash(TEXT, None)
    assert _row("crash-1") is not None


# ── wiring: the live receipt carries the turn token, the boot path looks it up by it ────────────────────

def test_final_response_handoff_stores_the_turn_token(phase2_env):
    runner = None
    source = _source("C-crash-dedupe", "T-crash-dedupe")
    try:
        runner = _runner(phase2_env, __import__("tests.gateway.test_post_response_delivery", fromlist=["x"]).CaptureSlackAdapter())
        entry = _entry(runner, source)
        handoff = FinalResponseHandoff(
            TEXT, runner=runner, session_key=entry.session_key, session_lineage=entry.session_id,
            expected_session_id=entry.session_id, new_session_id=None, active_turn_token="turn-live",
            last_prompt_tokens=0, touch_activity=True, append_final_text=False, clear_resume_pending=False)
        event = _event(source, message_id="m-1")
        assert runner._prepare_final_response_handoff(handoff, text_content=f"{TEXT}\n\n{FOOTER}", event=event)
        coordination = runner.session_store.persistence.coordination
        coordination.mark_final_delivery_attempting(handoff.obligation_id)
        assert coordination.settle_final_delivery(handoff.obligation_id, delivered=True)
        # The boot path of the next process, with the transcript text and the same turn token.
        coordination.record_crash_left_reply(
            obligation_id="crash-after-boot", session_key=entry.session_key, platform="slack",
            chat_id="C-crash-dedupe", thread_id="T-crash-dedupe", content=TEXT,
            since=time.time() - 60, turn_token="turn-live")
        with raw_holder(runner.session_store.persistence)._read_ctx() as conn:
            rows = conn.execute("SELECT obligation_id, turn_token FROM delivery_obligations").fetchall()
        assert [tuple(r) for r in rows] == [(handoff.obligation_id, "turn-live")]
    finally:
        _close_runner(runner)


@pytest.mark.asyncio
async def test_boot_path_passes_the_turn_token_to_the_ledger(tmp_path, monkeypatch):
    """``_ledger_crash_left_replies`` hands the ledger the marked turn's own token."""
    from types import SimpleNamespace

    from gateway.config import GatewayConfig
    from gateway.session import AsyncSessionStore, SessionStore
    from tests.gateway.test_session_store_lock_off_io_wave2c import _dm, _make_store

    seeding = _make_store(tmp_path)
    entry = seeding.get_or_create_session(_dm())
    token = seeding.mark_turn_active(entry.session_key)
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    seen = []
    monkeypatch.setattr(dl, "ledger_enabled", lambda config=None: True)
    monkeypatch.setattr(dl, "record_crash_left_reply", lambda **kw: seen.append(kw))
    runner = SimpleNamespace(session_store=store, async_session_store=AsyncSessionStore(store),
                             _crash_left_reply=lambda *a, **k: TEXT)
    assert await GatewayRunner._ledger_crash_left_replies(runner, 3600) == 1
    assert len(seen) == 1
    assert seen[0]["turn_token"] == token and seen[0]["content"] == TEXT
    assert seen[0]["obligation_id"] == dl.compute_obligation_id(entry.session_key, f"crash:{token}", TEXT)
