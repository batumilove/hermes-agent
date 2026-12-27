"""Track a gateway turn only while its provider is computing an answer.

The context is per admission, shared by its executor threads, never taken from a
message. A mutation makes the rest of the turn ineligible for automatic retries.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from persistence.core.errors import AuthorityRefusal, STORE_FAILURES

logger = logging.getLogger(__name__)


def enabled():
    return os.getenv("HERMES_UNATTENDED_RESUME", "").lower() in {  # health: allow HX002 -- opt-in gate carried verbatim from the deploy branch (default off); moving it to config.yaml is the follow-up
        "1",
        "true",
        "yes",
        "on",
    }


# Local reads only. The wider recording list includes browser and network calls.
LOCAL_READS = frozenset({"read_file", "search_files", "skills_list", "skill_view"})


def _starts_child(args):
    action = args.get("action") or ""
    return isinstance(action, str) and action.strip().lower() in {
        "",
        "spawn",
        "continue",
    }


@dataclass
class PendingTurn:
    repository: Any
    claim: dict
    session: str
    eligible: bool = True
    children: int = 0
    recovered_child: bool = False
    pending_reads: int = 0
    lock: Any = field(default_factory=Lock)
    reads: dict = field(default_factory=dict)
    note: str | None = None
    watchdog: Any = None

    def inhibit(self):
        with self.lock:
            if self.eligible:
                self.repository.prevent_resumption(**self.claim)
                self.eligible = False

    def before_tool(self, name, args):
        with self.lock:
            if name == "delegate_task" and _starts_child(args):
                if self.recovered_child:
                    return json.dumps(
                        {
                            "error": "Delegation already completed before recovery. Use its verified result or request a new turn."
                        }
                    )
                return None
            if name in LOCAL_READS:
                from agent.continuity_reads import _step_name

                return self.reads.pop(_step_name(name, args), None)
            self.reads.clear()
            if self.eligible:
                self.repository.prevent_resumption(**self.claim)
                self.eligible = False
        return None


current: ContextVar[PendingTurn | None] = ContextVar("pending_model_turn", default=None)


@contextmanager
def model_wait(agent):
    turn = current.get()
    if (
        turn is None
        or not turn.eligible
        or getattr(agent, "is_subagent", False)
        or getattr(agent, "session_id", None) != turn.session
    ):
        yield
        return
    try:
        turn.repository.model_wait(**turn.claim, waiting=True, children=turn.children)
    except (AuthorityRefusal, *STORE_FAILURES):
        # Without proof the turn stays behind the normal unknown-execution barrier.
        turn.eligible = False
        logger.warning("Unable to arm model recovery", exc_info=True)
        yield
        return
    agent._pending_model_turn = turn
    try:
        yield
    finally:
        agent._pending_model_turn = None
        # Never let a response reach an executor with its retry window open.
        try:
            turn.repository.model_wait(**turn.claim, waiting=False)
        except AuthorityRefusal as exc:
            if exc.reason not in {"stale_generation", "not_found"}:
                raise
            turn.eligible = False
            logger.info(
                "Recovery window already settled for %s", turn.claim["admission_id"]
            )


def assistant_phase(agent, state, run_phase, run_tool_round, finish_text_response):
    """Run a tool round under the recovery watchdog's tool-phase budget; a text response runs as-is."""
    if state.assistant_message.tool_calls:
        with tool_round(agent, state.assistant_message.tool_calls):
            return run_phase(run_tool_round, agent, state)
    return run_phase(finish_text_response, agent, state)


@contextmanager
def tool_round(agent, calls):
    """Classify the whole batch on the owner thread before concurrent workers can start."""
    turn = current.get()
    if turn is None or not turn.eligible or getattr(agent, "is_subagent", False):
        yield
        return
    turn.pending_reads = 0

    for call in calls:
        fn = getattr(call, "function", None)
        name = getattr(fn, "name", "")
        if name == "delegate_task":
            try:
                args = json.loads(getattr(fn, "arguments", ""))
            except (AttributeError, TypeError, ValueError):
                args = None
            if isinstance(args, dict) and _starts_child(args):
                turn.children += 1
                continue
        if name in LOCAL_READS:
            turn.pending_reads += 1
        else:
            turn.eligible = False
            break
    if turn.pending_reads:
        # A crash before a read is persisted must never look like a model-only wait.
        try:
            yield
        finally:
            if turn.pending_reads:
                logger.warning(
                    "Disabling resumption after missing read evidence for %s",
                    turn.claim["admission_id"],
                )
                turn.eligible = False
        return
    with model_wait(agent):
        yield


def cached_or_execute(agent, name, args, execute):
    """Return the replayed result a resumed turn already holds for this exact call, else run ``execute``.

    Subagents never replay: only the turn that was interrupted holds the pending model wait."""
    pending = current.get()
    if pending is not None and not getattr(agent, "is_subagent", False):
        cached = pending.before_tool(name, args)
        if cached is not None:
            return cached
    return execute(args)
