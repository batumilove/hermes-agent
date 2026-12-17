"""Effect steps in a turn's continuity plan (``gateway.session_continuity``): a file the agent is about to write is declared as an ``effect`` step before the tool runs, named by the on-disk target the file tools resolve and digested from the content the caller means to leave — never from the tool's own report — so a lost turn's resume reconciles the write by reading the file back (``gateway.session_continuity.file_readbacks``) instead of the agent writing it again. Only ``write_file``: a ``patch``'s resulting bytes are not the caller's to know in advance, a ``device="user"`` edit lands on the user's machine where nothing here can read it back, and a write into a container has no host path to declare. The claim is resolved through the per-profile seam the dispatch path uses; the seam lock is taken without waiting, so a busy seam skips the declaration and the write goes ahead untracked. Best-effort: a refusal or a skip is logged and nothing reaches the tool path, and nothing here changes an admission, dispatches or repeats anything."""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Mapping

from hermes_constants import get_hermes_home, hermes_home_key
from persistence.authority.checkpoints import CheckpointStep
from persistence.core.errors import AuthorityRefusal
from tools.results import tool_may_have_side_effect

__all__ = ["EFFECT_PREFIX", "effect_declared", "write_file_effect"]

logger = logging.getLogger(__name__)

#: The effect step's name is this prefix and the resolved on-disk target: the readback reader's key.
EFFECT_PREFIX = "write_file:"


def write_file_effect(path: str, content: str, task_id: str | None) -> CheckpointStep | None:
    """The ``effect`` step for a ``write_file`` of ``content`` to ``path``: the file tools' task-resolved absolute target
    as the name and the SHA-256 of the content's UTF-8 bytes as the digest; ``None`` when the target cannot be resolved."""
    from agent.turn_explainers import _file_mutation_identity

    try:
        identity = _file_mutation_identity(path, task_id)
    except Exception:  # health: allow BLE001 -- an unresolvable target is simply not declared
        return None
    if not identity:
        return None
    return CheckpointStep("effect", f"{EFFECT_PREFIX}{identity}", hashlib.sha256(content.encode("utf-8")).hexdigest())


def effect_declared(agent: Any, tool_name: str, arguments: Mapping[str, Any], task_id: str | None = None,
                    now: float | None = None) -> str | None:
    """Declare the ``effect`` a mutating tool call is about to produce on ``agent``'s session's live claim's plan, before
    the tool runs. ``"declared"``; ``None`` when nothing is declared (not a declared effect kind, an unresolvable target,
    no owner, no live claim, no plan, the seam busy, or a refusal — logged). Never raises into the tool path."""
    if tool_name != "write_file" or not tool_may_have_side_effect(tool_name) or arguments.get("device") == "user":
        return None
    path, content = arguments.get("path"), arguments.get("content")
    if not isinstance(path, str) or not path or not isinstance(content, str):
        return None
    step = write_file_effect(path, content, task_id)
    if step is None:
        return None
    session_id = getattr(agent, "session_id", None)
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        from gateway.session_continuity import _owners

        home = hermes_home_key(get_hermes_home())
        owner = _owners.get(home) if _owners and isinstance(home, str) else None
        if owner is None:
            return None
        store, epoch, claims, resolve, lock = owner
        claim = claims.get(resolve(session_id))
        if claim is None:
            return None
        admission_id, generation = claim
        if not lock.acquire(blocking=False):  # the tool path never waits on the seam: a busy seam skips the declaration
            logger.info("Continuity effect %s not declared for session %s: the claim's seam is busy", step.name, session_id)
            return None
        try:
            store.checkpoints.declare_effect(epoch=epoch, admission_id=admission_id, generation=generation, step=step,
                                             now=time.time() if now is None else now)
            return "declared"
        finally:
            lock.release()
    except AuthorityRefusal as exc:
        logger.info("Continuity effect %s not declared for session %s: %s%s%s", step.name, session_id, exc.reason,
                    f" field={exc.field}" if exc.field else "", f" ({exc.detail})" if exc.detail else "")
        return None
    except Exception:  # health: allow BLE001 -- a checkpoint may not raise into the tool path
        logger.warning("Continuity effect %s not declared for session %s", step.name, session_id, exc_info=True)
        return None
