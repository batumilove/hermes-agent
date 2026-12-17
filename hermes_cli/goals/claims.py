"""Recognize completion claims, compare verification results and sanitize feedback."""

import hashlib
import json
import re

# The judge's rejection reason, bounded and control-character free, in the agent's next continuation.
_FEEDBACK_MAX_CHARS = 600

# Only short boilerplate claims are grouped across wording changes. Compare other replies in full.
_BARE_CLAIM_MAX_CHARS = 200

def _normalize_claim(text: str) -> str:
    return " ".join(str(text or "").casefold().split())


# A reply that asserts the goal is finished: "Goal complete", "all phases are done", "the endgoal is
# finished" — in either word order, within one sentence. A negated sentence ("not complete", "cannot be
# completed") is not a claim, and neither is partial progress ("phase 1 complete, starting phase 2").
_COMPLETION_SUBJECTS = r"(?:goal|end ?goal|task|objective|work|project|mission)"
_COMPLETION_VERBS = r"(?:complete|completed|done|finished|achieved|accomplished|delivered)"
_COMPLETION_ALL = r"(?:all|every) (?:phases?|steps?|tasks?|criteria|requirements|milestones|work)"
_COMPLETION_CLAIM_RE = re.compile(
    rf"\b{_COMPLETION_SUBJECTS}\b[^.\n!]{{0,40}}?\b{_COMPLETION_VERBS}\b"
    rf"|\b{_COMPLETION_VERBS}\b[^.\n!]{{0,40}}?\b{_COMPLETION_SUBJECTS}\b"
    rf"|\b{_COMPLETION_ALL}\b[^.\n!]{{0,40}}?\b{_COMPLETION_VERBS}\b"
    rf"|\b{_COMPLETION_VERBS}\b[^.\n!]{{0,40}}?\b{_COMPLETION_ALL}\b"
    rf"|^\s*(?:done|complete|finished|all done|goal complete)[.!]?\s*$",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(r"\b(?:not|cannot|can't|can not|won't|will not|never|isn't|aren't|wasn't|"
                          r"weren't|don't|doesn't|didn't|hasn't|haven't|unable)\b", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _claims_completion(text: str) -> bool:
    for sentence in _SENTENCE_SPLIT_RE.split(str(text or "")):
        if _NEGATION_RE.search(sentence):
            continue
        if _COMPLETION_CLAIM_RE.search(sentence):
            return True
    return False


_NUMBERED_TRACKER_STATUS = re.compile(
    r"\b(?:(?:ledger|tracker|kanban|ticket)(?:\s+(?:entry|ticket|item))?|entry|phase|task)"
    r"\s*#?\d+(?:\s*[:=-]\s*|\s+)(?:(?:was|is)\s+)?(?:status[=: ]+)?"
    r"(?:accepted|closed|done|completed?)\b", re.IGNORECASE,
)


def _is_bare_claim(text: str) -> bool:
    """Only equivalent boilerplate counts. Even short replies can contain new results."""
    if not _claims_completion(text):
        return False
    text = _NUMBERED_TRACKER_STATUS.sub("ledger accepted", text)
    if re.search(r"\b(?!(?:the|i|have|has|is|are|was|were|now|been|successfully|fully|and|all|every|"
                 r"phases?|steps?|tasks?|criteria|requirements|milestones|goal|endgoal|objective|work|"
                 r"ledger|tracker|ticket|kanban|accepted|closed|status|it|"
                 r"project|mission|complete|completed|done|finished|achieved|accomplished|delivered|met)\b)\w+", text, re.IGNORECASE):
        return False
    return len(_normalize_claim(text)) <= _BARE_CLAIM_MAX_CHARS


_TRACKER_STATUS = re.compile(
    r"(?:status[=: ]+)?"
    r"(?:accepted|closed|done|complete|completed)[.!]?", re.IGNORECASE,
)


def _latest_non_tracker_result(evidence: str) -> str:
    """Use the same result for the completion guard and the progress comparison."""
    for line in reversed(evidence.splitlines()):
        if not line.startswith("- result["):
            continue
        tool, _, output = line[9:].partition("]: ")
        if not output or re.search(r"ledger|tracker|ticket|kanban", tool, re.IGNORECASE):
            continue
        if tool.casefold() == "terminal" and output.startswith("{"):
            try:
                envelope = json.loads(output)
            except ValueError:
                # A truncated envelope cannot establish that the command succeeded.
                return ""
            if isinstance(envelope, dict) and envelope.get("error"):
                return ""
            if isinstance(envelope, dict) and ("output" in envelope or "exit_code" in envelope):
                if envelope.get("exit_code") != 0 or "output" not in envelope:
                    return ""
                output = str(envelope["output"] or "").strip()
                if not output:
                    return ""
        if output.startswith("{"):
            try:
                record = json.loads(output)
            except ValueError:
                record = None
            if isinstance(record, dict) and "status" in record and record.keys() <= {
                "status", "id", "phase", "ticket", "updated_at", "timestamp",
            }:
                continue
        if _NUMBERED_TRACKER_STATUS.fullmatch(output.rstrip(".!")):
            continue
        if not _TRACKER_STATUS.fullmatch(output.strip()):
            return f"- result[{tool}]: {output}"
    return ""


def _claim_digest(text: str) -> str:
    return hashlib.sha256(_normalize_claim(text).encode("utf-8", errors="replace")).hexdigest()[:16]


def _sanitize_judge_reason(reason: str) -> str:
    """The judge's reason as one bounded line for the agent's continuation: control characters and
    newlines collapsed, whitespace normalized, ``…`` past the bound. Empty for nothing usable — the
    parse/transport placeholders and the "no reason" default carry no guidance."""
    from agent.redact import redact_sensitive_text
    text = redact_sensitive_text(str(reason or ""), force=True, redact_url_credentials=True)
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]+", " ", text)
    text = " ".join(text.split())
    if not text or text.casefold() == "no reason provided":
        return ""
    return text if len(text) <= _FEEDBACK_MAX_CHARS else text[:_FEEDBACK_MAX_CHARS - 1] + "…"
