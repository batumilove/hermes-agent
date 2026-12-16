"""Read steps in a turn's continuity plan (``gateway.session_continuity``): the result of a tool the codebase already classes as side-effect-free (``tools.results.NO_EFFECT_TOOL_NAMES``) joins the session's live claim's plan as a ``read`` step the moment the tool returns, recorded with its bytes, so a lost turn's resume recovers it as an artifact instead of the agent redoing the read. The claim is resolved through the per-profile seam the dispatch path uses: the calling thread's home picks the owner, the owner's resolver maps the agent's session (a compression lineage's tip) to the claim map's root. A read only ever extends a plan a dispatched child registered, so a turn with no plan, no live claim or no owner spends at most a claim lookup and one plan read on it. The step is named by the call — the tool and twelve hex digits of the SHA-256 of its arguments' canonical JSON — so the same call replays its recorded step and a different call is a different step, appended after the plan's steps and recorded at once under the claim's seam lock, taken without waiting so the tool path never stalls on a busy seam (a busy seam skips the read); while an earlier step is still open (a child still running) the ledger refuses the record and the step waits, and a result that is not text or is over the ledger's limit is skipped. Best-effort: a refusal or a skip is logged and nothing reaches the tool path, and nothing here changes an admission, dispatches or repeats anything."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any, Mapping

from hermes_constants import get_hermes_home, hermes_home_key
from persistence.authority.checkpoints import CHECKPOINT_VALUE_MAX_BYTES, CheckpointStep
from persistence.core.errors import AuthorityRefusal
from tools.results import tool_may_have_side_effect

__all__ = ["read_returned"]

logger = logging.getLogger(__name__)

_NAME_HEX_DIGITS = 12


def _step_name(tool_name: str, arguments: Mapping[str, Any]) -> str:
    """The tool and the first twelve hex digits of the SHA-256 of its arguments' canonical JSON."""
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"{tool_name}:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:_NAME_HEX_DIGITS]}"


def _result_bytes(tool_name: str, result: Any) -> bytes | None:
    """``result`` as the UTF-8 bytes a ``read`` step records; ``None``, logged, when it is not text or is over the ledger's limit."""
    try:
        value = result.encode("utf-8") if isinstance(result, str) else None
    except UnicodeEncodeError:
        value = None
    if value is None:
        logger.info("Continuity read %s not recorded: its result is not text", tool_name)
        return None
    if len(value) > CHECKPOINT_VALUE_MAX_BYTES:
        logger.info("Continuity read %s not recorded: %d bytes is over the ledger's limit of %d", tool_name, len(value),
                    CHECKPOINT_VALUE_MAX_BYTES)
        return None
    return value


def read_returned(agent: Any, tool_name: str, arguments: Mapping[str, Any], result: Any,
                  now: float | None = None) -> str | None:
    """Record ``result``, the answer of ``tool_name`` called with ``arguments`` on ``agent``'s session, as the bytes
    of a ``read`` step of that session's live claim's plan. ``"recorded"``; ``None`` when nothing is recorded (not a
    side-effect-free tool, no owner, no live claim, no plan, a result that is not text or is over the limit, the
    seam busy, or a refusal — logged)."""
    if tool_may_have_side_effect(tool_name):
        return None
    session_id = getattr(agent, "session_id", None)
    try:
        from gateway.session_continuity import _claim_lock, _owners

        owner = _owners.get(hermes_home_key(get_hermes_home())) if session_id and _owners else None
        if owner is None:
            return None
        store, epoch, claims, resolve = owner
        claim = claims.get(session_id)
        if claim is None and claims:
            claim = claims.get(resolve(session_id))
        if claim is None:
            return None
        admission_id, generation = claim
        plan = store.checkpoints.plan(admission_id=admission_id, owner_epoch=epoch, generation=generation)
        if plan is None:
            return None
        value = _result_bytes(tool_name, result)
        if value is None:
            return None
        step = CheckpointStep("read", _step_name(tool_name, arguments))
        index = next((i for i, planned in enumerate(plan.steps) if planned == step), None)
        if not _claim_lock.acquire(blocking=False):  # the tool path never waits on the seam: a busy seam skips this read
            logger.info("Continuity read %s not recorded for session %s: the claim's seam is busy", step.name, session_id)
            return None
        try:
            clock = time.time() if now is None else now
            if index is None:
                plan = store.checkpoints.extend(epoch=epoch, admission_id=admission_id, generation=generation, steps=[step],
                                                now=clock)
                index = len(plan.steps) - 1
            store.checkpoints.record(epoch=epoch, admission_id=admission_id, generation=generation, step=index, value=value,
                                     now=clock)
            return "recorded"
        finally:
            _claim_lock.release()
    except AuthorityRefusal as exc:
        logger.info("Continuity read %s not recorded for session %s: %s%s%s", tool_name, session_id, exc.reason,
                    f" field={exc.field}" if exc.field else "", f" ({exc.detail})" if exc.detail else "")
        return None
    except Exception:  # health: allow BLE001 -- a checkpoint may not raise into the tool path
        logger.warning("Continuity read %s not recorded for session %s", tool_name, session_id, exc_info=True)
        return None
