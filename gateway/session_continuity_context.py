"""The note that hands a session's recovered continuity artifacts to its next turn (``gateway.session_continuity.recovered_artifacts``): the verified results of delegated work that completed before an earlier turn was lost, riding the user message as the sidecar notes do. Evidence for the agent, never an instruction or an authorization: the agent decides what to do with it. Bounded in artifacts and characters; a result that is not text is named by its digest; nothing is read for a session with nothing recovered (one admission listing)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

__all__ = ["MAX_ARTIFACTS", "MAX_NOTE_CHARS", "MAX_RESULT_CHARS", "recovered_continuity_note"]

MAX_ARTIFACTS = 8
MAX_RESULT_CHARS = 600
MAX_NOTE_CHARS = 4000

_HEADER = ("Before this conversation's earlier turn was interrupted, the delegated work below had already completed and "
           "its results were verified against the delegation ledger. They are evidence you already have: use them and "
           "do not dispatch the same tasks again.")


def recovered_continuity_note(store, session_id: str) -> str | None:
    """The sidecar note for ``session_id``'s next turn when the session (its conversation's lineage root) has
    recovered artifacts from a lost, discarded or failed turn; ``None`` when it has none."""
    from gateway.session_continuity import recovered_artifacts

    root = store.lineage.conversation_root(session_id)
    found = recovered_artifacts(store, root)
    if not found:
        return None
    lines = [f"- task {artifact.name}: {_shown(artifact.value)}" for _record, artifacts in found for artifact in artifacts]
    note, shown = _HEADER, 0
    for line in lines[:MAX_ARTIFACTS]:  # whole lines only: a result is never cut in half by the note's own bound
        if len(note) + len(line) + 40 > MAX_NOTE_CHARS:
            break
        note, shown = f"{note}\n{line}", shown + 1
    if shown < len(lines):
        note += f"\n- … and {len(lines) - shown} more recovered results"
    return note


def _shown(value: bytes) -> str:
    """A recovered result as text: the ledger's JSON decoded to its value and shown compactly, bounded; a value that is
    not text is named by its digest so nothing is guessed from it."""
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return f"[{len(value)} bytes, not text; sha256 {hashlib.sha256(value).hexdigest()[:16]}]"
    try:
        text = json.dumps(json.loads(text), ensure_ascii=False)
    except ValueError:
        pass
    return text if len(text) <= MAX_RESULT_CHARS else text[:MAX_RESULT_CHARS] + f"… [{len(text)} chars]"
