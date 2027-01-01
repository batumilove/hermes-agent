"""Current-turn evidence checks for external side-effect claims.

The regulator is observational: it appends a delivery-only qualification when
an assistant claims a completed external/state-changing action without a
matching successful tool result in the current turn.

Direct and nested (``execute_code``) tool results are attributed via host-side
``SideEffectReceipt`` records computed before output decoration, separating
prior-action status readback (``gh pr view``) from proof of new mutation
(``gh pr create`` / ``gh pr merge`` / ``git push``) and binding target, action,
turn, outcome, and revision.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any, Iterator, Literal, Sequence

from agent.outcome_reporting import (
    ReviewStatus,
    build_outcome_report_from_receipts,
    format_partial_outcome_report,
    summarize_review_checks,
)


logger = logging.getLogger(__name__)


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
_ACTION_CLAUSE_SPLIT_RE = re.compile(
    r"(?:,\s*)?\b(?:and(?:\s+then)?|but|however|yet|though|although)\b\s*"
)
_HISTORICAL_CLAIM_RE = re.compile(
    r"(?:^\s*(?:earlier|previously|historically|last\s+(?:week|month|year|night))\b|"
    r"\b(?:previously|historically|yesterday|earlier today|last\s+(?:week|month|year|night))\b|"
    r"\bbefore this turn\b|\bin (?:a )?prior turn\b|\bearlier\s*[.!?]?$)"
)
_STATUS_DESCRIPTION_RE = re.compile(
    r"\b(?:current (?:code(?: path)?|state|schema|configuration)|"
    r"inspection (?:shows|found)|readback (?:shows|found))\b"
)
_STATUS_HEADING_RE = re.compile(
    r"^\s*#{1,6}\s+(?:\d+[.)]\s*)?.*"
    r"\b(?:status|state|parity|readback|verification)\b"
    r"\s*(?:[-—:]+\s*)?(?:pass|fail|block(?:ed)?)\s*$"
)
_REPORTING_CLAIM_RE = re.compile(
    r"\b(?:inspect(?:ed|ion)|verif(?:y|ied|ication)|confirm(?:ed|ation)|"
    r"readback|observed|found|logs?\s+(?:show|shows|showed))\b"
)
_FIRST_PERSON_RE = re.compile(r"\b(?:i|we|i've|we've|i have|we have)\b")
_INDEPENDENT_REVIEW_CLAIM_RE = re.compile(
    r"\b(?:independent\s+review\s+(?:passed|approved|succeeded|complete(?:d)?)|"
    r"(?:passed|completed|received)\s+independent\s+review|"
    r"independently\s+reviewed(?:\s+and\s+(?:approved|passed))?)\b",
    re.IGNORECASE,
)
_NEGATION_BEFORE_REVIEW_RE = re.compile(
    r"\b(?:not|no|never|without|isn't|wasn't|hasn't|haven't|didn't|couldn't|can't|"
    r"cannot|unable\s+to|failed\s+to|could\s+not|did\s+not)\b[^.!?\n]{0,35}$",
    re.IGNORECASE,
)
_PR_STATE_CLAIM_RE = re.compile(r"\b(open|merged|closed)\b", re.IGNORECASE)
_GITHUB_READBACK_VERIFY_RE = re.compile(
    r"\b(?:verif(?:y|ied)|confirm(?:ed)?|reported|checked|observed)\b[^.!?\n]{0,120}"
    r"\b(?:pr|pull\s+request|issue)\s*#?\d+\b",
    re.IGNORECASE,
)
_ERROR_MARKERS = (
    "traceback (most recent call last)",
    "unrecognized arguments",
    "invalid choice:",
    "command not found",
    "no such file or directory",
    '"status":"error"',
    '"status": "error"',
)
_TRUNCATION_MARKERS = (
    "[output truncated",
    "... truncated",
    "[... spill capped ...]",
    "cell stdout exceeded the inline cap",
)
_GITHUB_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(pull|issues)/(\d+)",
    re.IGNORECASE,
)
_REPO_CLAIM_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:#(\d+))?\b")
_PR_CLAIM_RE = re.compile(r"\b(?:pr|pull\s+request)\s*#?(\d+)\b", re.IGNORECASE)
_ISSUE_CLAIM_RE = re.compile(r"\bissue\s*#?(\d+)\b", re.IGNORECASE)
_REV_CLAIM_RE = re.compile(
    r"\b(?:head|commit|rev(?:ision)?|sha)\s*[=:`'\"]?\s*([0-9a-f]{7,40})\b",
    re.IGNORECASE,
)
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BLOCKQUOTE_LINE_RE = re.compile(r"(?m)^\s*>.*$")
_QUOTED_PHRASE_RE = re.compile(
    r"""(?<![\w])(?:"[^"\n]{4,}"|'[^'\n]*\s[^'\n]*'|“[^”\n]{4,}”|‘[^’\n]*\s[^’\n]*’)(?![\w])"""
)
_WARNING_PREFIXES = ("⚠️", "⚠", "⌛")

ReceiptKind = Literal["mutation", "readback"]
ReceiptOutcome = Literal["succeeded", "failed", "blocked", "timed_out", "truncated", "pending", "not_applicable"]


@dataclass(frozen=True)
class SideEffectReceipt:
    """Trusted host-side receipt for a direct or nested tool invocation."""

    domain: str
    action: str
    kind: ReceiptKind
    outcome: ReceiptOutcome
    tool_name: str
    turn_id: str | None = None
    repo: str | None = None
    target: str | None = None
    revision: str | None = None
    state: str | None = None
    url: str | None = None
    nested: bool = False
    review_checks: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "domain": self.domain,
            "action": self.action,
            "kind": self.kind,
            "outcome": self.outcome,
            "tool_name": self.tool_name,
            "nested": self.nested,
        }
        for key in ("turn_id", "repo", "target", "revision", "state", "url"):
            val = getattr(self, key)
            if val is not None:
                data[key] = val
        if self.review_checks:
            data["review_checks"] = [dict(item) for item in self.review_checks]
        return data

    @classmethod
    def from_dict(cls, raw: Any) -> SideEffectReceipt | None:
        if not isinstance(raw, dict):
            return None
        domain = raw.get("domain")
        action = raw.get("action")
        kind = raw.get("kind")
        outcome = raw.get("outcome")
        tool_name = raw.get("tool_name")
        if not (
            isinstance(domain, str)
            and isinstance(action, str)
            and kind in ("mutation", "readback")
            and outcome in ("succeeded", "failed", "blocked", "timed_out", "truncated", "pending", "not_applicable")
            and isinstance(tool_name, str)
        ):
            return None
        checks_raw = raw.get("review_checks")
        checks = tuple(dict(c) for c in checks_raw if isinstance(c, dict)) if isinstance(checks_raw, list) else ()
        return cls(
            domain=domain,
            action=action,
            kind=kind,
            outcome=outcome,
            tool_name=tool_name,
            turn_id=raw.get("turn_id") if isinstance(raw.get("turn_id"), str) else None,
            repo=raw.get("repo").lower() if isinstance(raw.get("repo"), str) else None,
            target=raw.get("target").lower() if isinstance(raw.get("target"), str) else None,
            revision=raw.get("revision").lower() if isinstance(raw.get("revision"), str) else None,
            state=raw.get("state").upper() if isinstance(raw.get("state"), str) else None,
            url=raw.get("url") if isinstance(raw.get("url"), str) else None,
            nested=bool(raw.get("nested", False)),
            review_checks=checks,
        )


@dataclass(frozen=True)
class EvidenceDecision:
    requires_evidence: bool
    missing_evidence_for: list[str] = field(default_factory=list)


_NESTED_EVIDENCE_SINK: ContextVar[tuple[list[SideEffectReceipt], str | None] | None] = ContextVar(
    "_side_effect_nested_evidence_sink", default=None
)


@contextmanager
def recording_nested_evidence(*, turn_id: str | None = None) -> Iterator[list[SideEffectReceipt]]:
    """Collect host-trusted receipts for nested tool calls made inside ``execute_code``."""
    bucket: list[SideEffectReceipt] = []
    token = _NESTED_EVIDENCE_SINK.set((bucket, turn_id))
    try:
        yield bucket
    finally:
        _NESTED_EVIDENCE_SINK.reset(token)


def record_delegated_review(review, parent):
    sink = _NESTED_EVIDENCE_SINK.get()
    if not sink:
        return
    bucket, turn = sink
    session = getattr(parent, "session_id", None)
    if not session or session == review["session"] or turn == review["run"] or not turn or turn != getattr(parent, "_current_turn_id", None):
        return
    check = dict(review, name="independent review",
                 conclusion="APPROVED" if review["verdict"] == "PASS" else "CHANGES_REQUESTED")
    bucket.append(SideEffectReceipt(domain="github", action="delegated_review", kind="readback",
                  outcome="succeeded", tool_name="delegate_task", turn_id=turn, repo=review["repo"],
                  target=review["target"], revision=review["revision"], review_checks=(check,)))


def record_nested_tool_evidence(tool_name: str, tool_args: Any, raw_result: Any) -> None:
    """Record host-side receipts for one nested sandbox RPC tool call."""
    sink = _NESTED_EVIDENCE_SINK.get()
    if sink is None:
        return
    bucket, turn_id = sink
    try:
        succeeded = tool_result_succeeded(tool_name, raw_result)
        args = tool_args if isinstance(tool_args, dict) else {}
        receipts = extract_side_effect_receipts(
            tool_name,
            args,
            raw_result,
            succeeded=succeeded,
            turn_id=turn_id,
            nested=True,
        )
        bucket.extend(receipts)
    except Exception:
        logger.debug("Nested tool evidence capture failed", exc_info=True)


def _strip_non_claim_spans(text: str) -> str:
    """Remove code blocks, blockquotes, existing regulator warnings, and quoted citations."""
    if not text:
        return ""
    paragraphs = re.split(r"\n{2,}", text)
    kept = [
        p for p in paragraphs
        if not p.lstrip().startswith("⚠️ Side-effect evidence regulator:")
        and not p.lstrip().startswith("⚠ Side-effect evidence regulator:")
    ]
    cleaned = "\n\n".join(kept)
    cleaned = _FENCED_CODE_RE.sub(" ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(
        lambda m: " " if any(ch.isspace() for ch in m.group(1)) else m.group(1),
        cleaned,
    )
    cleaned = _BLOCKQUOTE_LINE_RE.sub(" ", cleaned)
    cleaned = _QUOTED_PHRASE_RE.sub(" ", cleaned)
    return cleaned


def _has_unnegated_verb(clause: str, verb: str) -> bool:
    previous_end = 0
    for match in re.finditer(rf"\b{re.escape(verb)}\b", clause):
        prefix = clause[previous_end : match.start()]
        suffix = clause[match.end() :]
        negated_before = any(
            re.search(pattern, prefix)
            for pattern in (
                r"\b(?:not(?!\s+only\b)|never|nothing|neither|nor|didn't|wasn't|weren't|"
                r"hasn't|haven't|isn't|aren't|don't|doesn't|can't|couldn't|"
                r"won't|wouldn't|shouldn't)\b[^.!?;,]{0,60}$",
                r"\bno\b[^,;.!?]{0,40}\b(?:was|were|is|are|has been|have been)\s*$",
            )
        )
        if not negated_before and not re.match(r"\s+no\b", suffix):
            return True
        previous_end = match.end()
    return False


def _matching_claim_scopes(
    text: str,
    verbs: tuple[str, ...],
    *,
    required_terms: tuple[str, ...] = (),
    context_terms: tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    """Return ``(sentence, context_scope)`` pairs where an affirmative side-effect verb appears."""
    stripped = _strip_non_claim_spans(str(text or ""))
    # Typography must not turn a contracted denial into a completion claim.
    normalized = stripped.lower().replace("\u2019", "'").replace("\u2018", "'")
    sentences = [part.strip() for part in _SENTENCE_SPLIT_RE.split(normalized) if part.strip()]
    matched_scopes: list[tuple[str, str]] = []

    for sentence_index, sentence in enumerate(sentences):
        previous = sentences[sentence_index - 1] if sentence_index else ""
        context_scope = f"{previous} {sentence}".strip()
        if required_terms and not all(term in context_scope for term in required_terms):
            continue
        if context_terms and not any(
            re.search(rf"\b{re.escape(term)}\b", context_scope) for term in context_terms
        ):
            continue

        for raw_clause in _ACTION_CLAUSE_SPLIT_RE.split(sentence):
            clause = raw_clause.strip()
            if not clause:
                continue
            if re.fullmatch(r"(?:the )?merged state(?: for (?:pr #?\d+|[\w.-]+/[\w.-]+#\d+))?[.!?]?", clause) and re.search(r"\bgithub returned the merge commit\b", sentence):
                continue
            heading_scope = clause
            if re.fullmatch(r"\s*#{1,6}\s+\d+[.)]\s*", previous):
                heading_scope = f"{previous} {clause}"
            if _STATUS_HEADING_RE.search(heading_scope) and not _FIRST_PERSON_RE.search(
                heading_scope
            ):
                continue

            affirmative_verbs = [verb for verb in verbs if _has_unnegated_verb(clause, verb)]
            if not affirmative_verbs:
                continue
            first_person = _FIRST_PERSON_RE.search(clause)
            if _HISTORICAL_CLAIM_RE.search(clause):
                continue
            if _STATUS_DESCRIPTION_RE.search(clause) and not first_person:
                continue
            starts_with_verb = any(
                re.match(rf"^(?:successfully\s+)?{re.escape(verb)}\b", clause)
                for verb in affirmative_verbs
            )
            # A Markdown row can leave its closing pipe before the next claim.
            if "scheduled" in affirmative_verbs and re.match(
                r"^(?:\|\s*)?then\s+scheduled\s+(?:(?:the|a|an|my|our)\s+)?cron\s*job\b",
                clause,
            ):
                starts_with_verb = True
            coordinated_scheduler_state = (
                "scheduled" in affirmative_verbs
                and sum(
                    len(re.findall(rf"\b{re.escape(verb)}\b", clause))
                    for verb in affirmative_verbs
                )
                == 1
                and not _FIRST_PERSON_RE.search(sentence)
                and re.search(
                    r"\b(?:is|are|remains?)\s+(?:currently\s+)?[^.!?;,]{0,60}"
                    r"\b(?:and|or)\s+(?:currently\s+)?scheduled\b"
                    r"(?=\s*[`*_]*\s*(?:$|[|.,;!?]|"
                    r"every\s+(?:(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+)?"
                    r"(?:seconds?|minutes?|hours?|days?|weeks?|months?|years?)\b|"
                    r"(?:at|on|for|to|as|by|via|under|until)\b))",
                    sentence,
                )
                and re.match(
                    r"^(?:currently\s+)?scheduled\b"
                    r"(?=\s*[`*_]*\s*(?:$|[|.,;!?]|"
                    r"every\s+(?:(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+)?"
                    r"(?:seconds?|minutes?|hours?|days?|weeks?|months?|years?)\b|"
                    r"(?:at|on|for|to|as|by|via|under|until)\b))",
                    clause,
                )
            )
            present_state = coordinated_scheduler_state or any(
                re.search(
                    rf"\b(?:is|are|remains?)\s+(?:currently\s+)?{re.escape(verb)}\b",
                    clause,
                )
                for verb in affirmative_verbs
            )
            if present_state:
                continue
            passive_completion = any(
                re.search(
                    rf"\b(?:was|were|has been|have been)\s+{re.escape(verb)}\b",
                    clause,
                )
                for verb in affirmative_verbs
            )
            if passive_completion and _REPORTING_CLAIM_RE.search(clause):
                continue
            if (
                first_person
                or starts_with_verb
                or passive_completion
                or "successfully" in clause
                or "completed" in clause
            ):
                matched_scopes.append((sentence, context_scope))
                break
    return matched_scopes


def _has_affirmative_side_effect_claim(
    text: str,
    verbs: tuple[str, ...],
    *,
    required_terms: tuple[str, ...] = (),
    context_terms: tuple[str, ...] = (),
) -> bool:
    return bool(
        _matching_claim_scopes(
            text, verbs, required_terms=required_terms, context_terms=context_terms
        )
    )


def _current_turn_tool_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    start = 0
    for index, message in enumerate(messages or []):
        if isinstance(message, dict) and message.get("role") == "user":
            start = index + 1
    return [
        message
        for message in (messages or [])[start:]
        if isinstance(message, dict) and message.get("role") == "tool"
    ]


def _parsed_result(content: Any) -> dict[str, Any] | None:
    try:
        parsed = json.loads(content) if isinstance(content, str) else content
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _result_is_truncated(result: dict[str, Any]) -> bool:
    if result.get("truncated") is True or result.get("stdout_clipped") is True:
        return True
    if result.get("stdout_spill_path"):
        return True
    output = str(result.get("output") or "").lower()
    return any(marker in output for marker in _TRUNCATION_MARKERS)


def _tool_result_succeeded(tool_name: str, content: Any) -> bool:
    result = _parsed_result(content)
    if result is None:
        return False
    if result.get("error") not in (None, "", False):
        return False
    # Presence of an explicit success flag is authoritative only when its
    # type is actually boolean.  Values such as ``"false"`` are truthy in
    # Python and must not be rescued by an unrelated positive status/handle.
    for flag in ("success", "ok"):
        if flag in result and not isinstance(result[flag], bool):
            return False
    if result.get("success") is False or result.get("ok") is False:
        return False
    status = str(result.get("status") or "").lower()
    if status in {"error", "failed", "failure", "blocked"}:
        return False

    tool = str(tool_name or "").lower()
    if "exit_code" in result:
        try:
            if int(str(result["exit_code"])) != 0:
                return False
        except (TypeError, ValueError):
            return False

    if tool == "terminal":
        try:
            succeeded = int(str(result.get("exit_code"))) == 0
        except (TypeError, ValueError):
            return False
    elif tool == "delegate_task" and "results" in result:
        entries = result["results"]
        succeeded = isinstance(entries, list) and any(
            isinstance(entry, dict) and entry.get("status") == "completed"
            and entry.get("exit_reason") == "completed" and not entry.get("error")
            for entry in entries
        )
    elif tool == "execute_code":
        succeeded = status == "success"
        if "exit_code" in result:
            try:
                succeeded = succeeded and int(str(result["exit_code"])) == 0
            except (TypeError, ValueError):
                return False
    else:
        positive_status = status in {
            "success",
            "succeeded",
            "ready",
            "running",
            "completed",
            "created",
            "scheduled",
        }
        positive_flag = result.get("success") is True or result.get("ok") is True
        positive_handle = any(
            result.get(key) not in (None, "", False, [], {})
            for key in (
                "id",
                "message_id",
                "job_id",
                "session_id",
                "execution_id",
                "url",
                "image",
                "path",
                "ref",
            )
        )
        succeeded = positive_status or positive_flag or positive_handle

    compact = json.dumps(
        result, ensure_ascii=False, sort_keys=True, default=str
    ).lower()
    return succeeded and not any(marker in compact for marker in _ERROR_MARKERS)


def tool_result_succeeded(tool_name: str, content: Any) -> bool:
    """Return a compact, fail-closed verdict before output decoration."""

    try:
        return _tool_result_succeeded(tool_name, content)
    except Exception:
        logger.debug("Tool evidence inspection failed; retaining a negative verdict", exc_info=True)
        return False


_UNSAFE_SHELL_CONTROL_TOKENS = frozenset({"||", ";", "|", "&", ">", ">>", "<", "<<"})


def _extract_trusted_shell_command(command: str) -> list[str] | None:
    """Return token list ONLY for a single simple command (or ``cd <dir> && <cmd>``).

    Compound control operators (``||``, ``;``, ``|``, ``&``), redirections, and
    command substitutions fail closed so masked failures (e.g. ``true || gh pr merge``)
    or injected stdout can never mint a trusted receipt.
    """
    if not command or not isinstance(command, str) or "\n" in command.strip():
        return None
    if "$(" in command or "`" in command:
        return None
    try:
        lexer = shlex.shlex(command, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        tokens = list(lexer)
    except ValueError:
        return None
    if not tokens:
        return None
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok != "&&" and (
            tok in _UNSAFE_SHELL_CONTROL_TOKENS
            or any(op in tok for op in ("&", ";", "|", ">", "<"))
        ):
            return None
        if tok == "&&":
            if not current:
                return None
            segments.append(current)
            current = []
        else:
            current.append(tok)
    if not current:
        return None
    segments.append(current)
    if len(segments) == 1:
        return segments[0]
    if len(segments) == 2 and segments[0][0] == "cd":
        return segments[1]
    return None


def _strip_cmd_wrappers(tokens: list[str]) -> list[str]:
    """Strip leading env/VAR=val/command prefixes to expose the actual executable."""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in {"env", "command"}:
            idx += 1
            continue
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            idx += 1
            continue
        break
    return tokens[idx:]


def _flag_value(tokens: Sequence[str], flags: tuple[str, ...]) -> str | None:
    for i, tok in enumerate(tokens):
        for flag in flags:
            if tok == flag and i + 1 < len(tokens):
                return tokens[i + 1]
            if tok.startswith(flag + "="):
                return tok.split("=", 1)[1]
    return None


def _parse_gh_segment(
    tokens: list[str],
    output: str,
    *,
    outcome: ReceiptOutcome,
    tool_name: str,
    turn_id: str | None,
    nested: bool,
) -> SideEffectReceipt | None:
    if len(tokens) < 3:
        return None
    if any(tok.split("=", 1)[0] in {"--help", "-h", "--version", "--dry-run"} for tok in tokens[1:]):
        return None
    noun, verb = tokens[1].lower(), tokens[2].lower()
    repo_flag = _flag_value(tokens[3:], ("--repo", "-R"))
    repo = repo_flag.lower() if repo_flag and "/" in repo_flag else None

    if noun == "pr" and verb in {"create", "merge", "edit", "close", "reopen", "comment"}:
        url_match = _GITHUB_URL_RE.search(output)
        url = url_match.group(0) if url_match else None
        if url_match:
            repo = url_match.group(1).lower()
            target = f"pr#{url_match.group(3)}"
        else:
            num = next((t.lstrip("#") for t in tokens[3:] if t.lstrip("#").isdigit()), None)
            target = f"pr#{num}" if num else None
        is_non_immediate_merge = verb == "merge" and any(
            tok.split("=", 1)[0] in {"--auto", "--disable-auto"} for tok in tokens[3:]
        )
        action = "pr_auto_merge_config" if is_non_immediate_merge else f"pr_{verb}"
        if verb == "merge" and any(t.split("=")[0] == "--disable-auto" or t == "--auto=false" for t in tokens):
            action = "pr_auto_merge_disabled"
        state = (
            "MERGED"
            if verb == "merge" and not is_non_immediate_merge and outcome == "succeeded"
            else ("OPEN" if verb == "create" and outcome == "succeeded" else None)
        )
        return SideEffectReceipt(
            domain="github",
            action=action,
            kind="mutation",
            outcome=outcome,
            tool_name=tool_name,
            turn_id=turn_id,
            repo=repo,
            target=target,
            state=state,
            url=url,
            nested=nested,
        )

    if noun == "issue" and verb in {"create", "close", "reopen", "edit", "comment"}:
        url_match = _GITHUB_URL_RE.search(output)
        url = url_match.group(0) if url_match else None
        if url_match:
            repo = url_match.group(1).lower()
            target = f"issue#{url_match.group(3)}"
        else:
            num = next((t.lstrip("#") for t in tokens[3:] if t.lstrip("#").isdigit()), None)
            target = f"issue#{num}" if num else None
        return SideEffectReceipt(
            domain="github",
            action=f"issue_{verb}",
            kind="mutation",
            outcome=outcome,
            tool_name=tool_name,
            turn_id=turn_id,
            repo=repo,
            target=target,
            url=url,
            nested=nested,
        )

    if noun in {"pr", "issue"} and verb in {"view", "checks", "status"}:
        if any(t.split("=")[0] in {"--jq", "--template"} or t.startswith(("-q", "-t")) for t in tokens[3:]):
            return None
        return _parse_gh_readback(
            noun, verb, tokens[3:], output, repo=repo, outcome=outcome,
            tool_name=tool_name, turn_id=turn_id, nested=nested,
        )
    return None


def _parse_gh_readback(
    noun: str,
    verb: str,
    rest: list[str],
    output: str,
    *,
    repo: str | None,
    outcome: ReceiptOutcome,
    tool_name: str,
    turn_id: str | None,
    nested: bool,
) -> SideEffectReceipt:
    parsed_out: dict[str, Any] | None = None
    stripped_out = output.strip()
    if stripped_out.startswith("{"):
        try:
            loaded = json.loads(stripped_out)
            if isinstance(loaded, dict):
                parsed_out = loaded
        except ValueError:
            parsed_out = None
    if "--json" in rest and outcome == "succeeded" and parsed_out is None:
        outcome = "truncated"

    target: str | None = None
    revision: str | None = None
    state: str | None = None
    url: str | None = None
    checks: tuple[dict[str, Any], ...] = ()

    requested_repo = repo
    requested_number = next((t for t in rest if t.isdigit()), None)
    if parsed_out is not None:
        url = parsed_out.get("url") if isinstance(parsed_out.get("url"), str) else None
        if url:
            m = _GITHUB_URL_RE.search(url)
            if m:
                repo = m.group(1).lower()
                target = f"{'pr' if m.group(2).lower() == 'pull' else 'issue'}#{m.group(3)}"
        if target is None and parsed_out.get("number") is not None:
            target = f"{noun}#{parsed_out['number']}"
        if not target and requested_number:
            target = f"{noun}#{requested_number}"
        if ((requested_repo and repo != requested_repo)
                or (requested_number and target and target != f"{noun}#{requested_number}")
                or (parsed_out.get("number") and target != f"{noun}#{parsed_out['number']}")):
            outcome = "failed"
        if isinstance(parsed_out.get("state"), str):
            state = parsed_out["state"].upper()
        # gh returns only requested fields. A merge commit alone may be a
        # speculative test merge, whereas mergedAt records a completed merge.
        if noun == "pr" and verb == "view" and state is None and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", str(parsed_out.get("mergedAt") or "")
        ):
            state = "MERGED"
        oid = parsed_out.get("headRefOid") or parsed_out.get("head_sha")
        if isinstance(oid, str) and oid.strip():
            revision = oid.strip().lower()
        rollup = parsed_out.get("statusCheckRollup")
        if isinstance(rollup, list):
            checks = tuple(dict(c) for c in rollup if isinstance(c, dict))
    else:
        url_match = _GITHUB_URL_RE.search(output)
        if url_match:
            url = url_match.group(0)
            repo = url_match.group(1).lower()
            target = f"{'pr' if url_match.group(2).lower() == 'pull' else 'issue'}#{url_match.group(3)}"
        state_m = re.search(r"(?im)^state:\s*([A-Z]+)\b", output)
        if state_m:
            state = state_m.group(1).upper()

    return SideEffectReceipt(
        domain="github",
        action=f"{noun}_{verb}",
        kind="readback",
        outcome=outcome,
        tool_name=tool_name,
        turn_id=turn_id,
        repo=repo,
        target=target,
        revision=revision,
        state=state,
        url=url,
        nested=nested,
        review_checks=checks,
    )


def _parse_git_segment(
    tokens: list[str],
    output: str = "",
    *,
    outcome: ReceiptOutcome,
    tool_name: str,
    turn_id: str | None,
    nested: bool,
) -> SideEffectReceipt | None:
    idx = 1
    while idx < len(tokens):
        if tokens[idx] in {"-C", "-c", "--git-dir", "--work-tree"}:
            idx += 2
            continue
        if tokens[idx].startswith("-"):
            idx += 1
            continue
        break
    if idx >= len(tokens) or tokens[idx].lower() != "push":
        return None
    rest = tokens[idx + 1 :]
    if any(flag in rest for flag in ("--dry-run", "-n", "--help", "-h")):
        return None
    positional = [t for t in rest if not t.startswith("-")]
    branch = positional[1] if len(positional) >= 2 else (positional[0] if positional else None)
    repo: str | None = None
    repo_m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:\s|$)", output, re.IGNORECASE)
    if repo_m:
        repo = repo_m.group(1).lower()
    return SideEffectReceipt(
        domain="github",
        action="branch_push",
        kind="mutation",
        outcome=outcome,
        tool_name=tool_name,
        turn_id=turn_id,
        repo=repo,
        target=f"branch:{branch.lower()}" if branch else None,
        nested=nested,
    )


def extract_side_effect_receipts(
    tool_name: str,
    tool_args: dict[str, Any] | None,
    raw_result: Any,
    *,
    succeeded: bool,
    blocked: bool = False,
    timed_out: bool = False,
    turn_id: str | None = None,
    nested: bool = False,
) -> list[SideEffectReceipt]:
    """Extract host-trusted receipts from a tool's real arguments and raw result."""
    tool = str(tool_name or "").lower()
    args = tool_args if isinstance(tool_args, dict) else {}
    parsed = _parsed_result(raw_result) or {}

    if blocked:
        outcome: ReceiptOutcome = "blocked"
    elif timed_out:
        outcome = "timed_out"
    elif not succeeded:
        outcome = "failed"
    elif _result_is_truncated(parsed):
        outcome = "truncated"
    else:
        outcome = "succeeded"

    receipts: list[SideEffectReceipt] = []
    if tool == "terminal":
        command = str(args.get("command") or "")
        output = str(parsed.get("output") or "")
        trusted_cmd = _extract_trusted_shell_command(command)
        cleaned = _strip_cmd_wrappers(trusted_cmd) if trusted_cmd else []
        if cleaned:
            exe = cleaned[0].rsplit("/", 1)[-1].lower()
            if exe == "gh":
                from agent.delegated_review import review_input
                read = review_input(command, output)
                if read and outcome == "succeeded" and not nested:
                    receipts.append(SideEffectReceipt(domain="review_input", kind="readback", outcome=outcome,
                                                      tool_name=tool, turn_id=turn_id, **read))
                rec = _parse_gh_segment(
                    cleaned, output, outcome=outcome, tool_name=tool, turn_id=turn_id, nested=nested
                )
                if rec is not None:
                    receipts.append(rec)
            elif exe == "git":
                rec = _parse_git_segment(
                    cleaned, output, outcome=outcome, tool_name=tool, turn_id=turn_id, nested=nested
                )
                if rec is not None:
                    receipts.append(rec)
        receipts.append(
            SideEffectReceipt(
                domain="generic_side_effect",
                action="terminal_exec",
                kind="mutation",
                outcome=outcome,
                tool_name=tool,
                turn_id=turn_id,
                nested=nested,
            )
        )
        return receipts

    if tool.startswith("github"):
        is_readback = any(tok in tool for tok in ("_get", "_view", "_list", "_search", "_check"))
        url = parsed.get("url") if isinstance(parsed.get("url"), str) else None
        raw_repo = parsed.get("repo")
        repo = raw_repo.lower() if isinstance(raw_repo, str) else None
        target = None
        if url:
            m = _GITHUB_URL_RE.search(url)
            if m:
                repo = m.group(1).lower()
                target = f"{'pr' if m.group(2).lower() == 'pull' else 'issue'}#{m.group(3)}"
        if "merge" in tool:
            gh_action = "pr_merge"
        elif "push" in tool:
            gh_action = "branch_push"
        elif any(tok in tool for tok in ("create", "open", "submit")):
            gh_action = "issue_create" if "issue" in tool else "pr_create"
        else:
            gh_action = tool
        receipts.append(
            SideEffectReceipt(
                domain="github",
                action=gh_action,
                kind="readback" if is_readback else "mutation",
                outcome=outcome,
                tool_name=tool,
                turn_id=turn_id,
                repo=repo,
                target=target,
                url=url,
                nested=nested,
            )
        )
        return receipts

    simple_domain = _SIMPLE_TOOL_DOMAINS.get(tool)
    if simple_domain is not None:
        receipts.append(SideEffectReceipt(simple_domain, tool, "mutation", outcome, tool, turn_id=turn_id, nested=nested))
    return receipts


_SIMPLE_TOOL_DOMAINS: dict[str, str] = {
    "send_message": "send_message",
    "cronjob": "cronjob",
    "browser_click": "browser",
    "browser_type": "browser",
    "browser_press": "browser",
    "image_generate": "media",
    "text_to_speech": "media",
    "execute_code": "generic_side_effect",
    "process": "generic_side_effect",
    "mcp_executor_execute": "generic_side_effect",
    "mcp__executor__execute": "generic_side_effect",
}


def attach_tool_evidence(tool_message, evidence_succeeded, evidence_receipts, *, blocked):
    """Only dispatched, unblocked calls can supply evidence on the persisted row."""
    tool_message["_side_effect_evidence_succeeded"] = evidence_succeeded is True and not blocked
    if evidence_receipts and not blocked:
        tool_message["_side_effect_evidence_receipts"] = [dict(r) for r in evidence_receipts]


def execute_with_evidence(agent, state, ref, execute, detect_failure):
    """Record the actual tool result before SDK or native wrappers can replace it."""
    from agent.model_wait import cached_or_execute
    from agent.tool_executor import _run_with_activity_heartbeat

    turn_id = getattr(agent, "_current_turn_id", None)
    with recording_nested_evidence(turn_id=turn_id) as nested_receipts:
        raw_result = _run_with_activity_heartbeat(
            agent, ref.name, lambda: cached_or_execute(agent, ref.name, ref.args, execute),
        )
    raw_failed, _ = detect_failure(ref.name, raw_result)
    state.evidence_succeeded = bool(
        not state.blocked and not raw_failed and tool_result_succeeded(ref.name, raw_result)
    )
    state.evidence_receipts = capture_tool_evidence_receipts(
        ref.name, ref.args, raw_result, nested_receipts,
        succeeded=state.evidence_succeeded, blocked=state.blocked, turn_id=turn_id,
    )
    return raw_result


def capture_tool_evidence_receipts(
    tool_name: str,
    tool_args: dict[str, Any] | None,
    raw_result: Any,
    nested_receipts: Sequence[SideEffectReceipt],
    *,
    succeeded: bool,
    blocked: bool = False,
    turn_id: str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Combine direct + nested host-trusted receipts into serializable dicts."""
    direct = extract_side_effect_receipts(
        tool_name, tool_args, raw_result, succeeded=succeeded, blocked=blocked, turn_id=turn_id,
    )
    combined = list(direct)
    if not blocked:
        combined.extend(r for r in nested_receipts if r.action != "delegated_review"
                        or (tool_name == "delegate_task" and succeeded))
    return tuple(r.to_dict() for r in combined)


_BRANCH_CLAIM_RE = re.compile(r"\bbranch\s+([a-z0-9][a-z0-9._/-]*)", re.IGNORECASE)


def _extract_claimed_github_refs(scope: str) -> tuple[str | None, tuple[str, ...], str | None]:
    """Extract optional (repo, targets, revision) explicitly named in a claim scope."""
    repo: str | None = None
    targets: list[str] = []
    revision: str | None = None

    for bm in _BRANCH_CLAIM_RE.finditer(scope):
        branch_name = bm.group(1).rstrip(".,;:!?").lower()
        if branch_name and branch_name not in {"to", "on", "in", "from", "into"}:
            targets.append(f"branch:{branch_name}")

    for m in _REPO_CLAIM_RE.finditer(scope):
        candidate = m.group(1).lower()
        if candidate.startswith(("http", "https")) or "/" not in candidate:
            continue
        prefix = scope[max(0, m.start() - 12) : m.start()]
        if re.search(r"\bbranch\s+$", prefix):
            continue
        owner, _ = candidate.split("/", 1)
        if owner in {"pr", "pull", "issue", "issues", "branch", "file", "status", "origin", "fix", "feat", "chore", "deploy", "sync"}:
            continue
        if "." in owner and not owner.replace(".", "").isalnum():
            continue
        if repo is None:
            repo = candidate
        if m.group(2):
            targets.append(f"pr#{m.group(2)}")

    for pr_m in _PR_CLAIM_RE.finditer(scope):
        targets.append(f"pr#{pr_m.group(1)}")
    for issue_m in _ISSUE_CLAIM_RE.finditer(scope):
        targets.append(f"issue#{issue_m.group(1)}")
    # Capture coordinated bare "#N" references (e.g. "PR #4 and #5").
    if any(t.startswith("pr#") for t in targets):
        for bare_m in re.finditer(r"(?<!\w)#(\d+)\b", scope):
            targets.append(f"pr#{bare_m.group(1)}")
    elif any(t.startswith("issue#") for t in targets):
        for bare_m in re.finditer(r"(?<!\w)#(\d+)\b", scope):
            targets.append(f"issue#{bare_m.group(1)}")

    rev_m = _REV_CLAIM_RE.search(scope)
    if rev_m:
        revision = rev_m.group(1).lower()

    return repo, tuple(dict.fromkeys(targets)), revision


def _receipt_matches_claim(
    receipt: SideEffectReceipt,
    *,
    required_kind: ReceiptKind | None,
    allowed_actions: frozenset[str] | None = None,
    required_state: str | None = None,
    repo: str | None,
    target: str | None,
    revision: str | None,
    turn_id: str | None,
) -> bool:
    if receipt.domain != "github" or receipt.outcome != "succeeded":
        return False
    if required_kind is not None and receipt.kind != required_kind:
        return False
    if allowed_actions is not None and receipt.action not in allowed_actions:
        return False
    if required_state is not None and receipt.state != required_state:
        return False
    if turn_id is not None and receipt.turn_id != turn_id:
        return False
    if repo is not None and receipt.repo != repo:
        return False
    if target is not None and receipt.target != target:
        return False
    if revision is not None:
        if receipt.revision is None:
            return False
        if not receipt.revision.startswith(revision):
            return False
    return True


def _valid_review(rec: SideEffectReceipt) -> bool:
    check = rec.review_checks[0]
    return (
        rec.kind == "readback" and rec.domain == "github"
        and re.fullmatch(r"[a-f0-9]{40}", rec.revision or "") is not None
        and all(check.get(k) == getattr(rec, k) for k in ("repo", "target", "revision"))
        and all(isinstance(check.get(k), str) and check[k].strip() for k in ("reviewer", "session", "run", "base"))
        and isinstance(check.get("findings"), list) and bool(check["findings"])
        and check.get("verdict") in ("PASS", "FAIL")
        and check.get("conclusion") == ("APPROVED" if check["verdict"] == "PASS" else "CHANGES_REQUESTED")
    )


def _collect_turn_evidence(
    messages: list[dict[str, Any]], *, turn_id: str | None = None
) -> tuple[set[str], list[SideEffectReceipt]]:
    evidence: set[str] = set()
    receipts: list[SideEffectReceipt] = []
    for message in _current_turn_tool_messages(messages):
        tool = str(message.get("name") or message.get("tool_name") or "")
        trusted_success = message.get("_side_effect_evidence_succeeded")
        if trusted_success is True:
            succeeded = True
        elif trusted_success is False:
            succeeded = False
        else:
            succeeded = tool_result_succeeded(tool, message.get("content"))

        raw_receipts = message.get("_side_effect_evidence_receipts")
        if isinstance(raw_receipts, (list, tuple)) and raw_receipts:
            for item in raw_receipts:
                rec = SideEffectReceipt.from_dict(item)
                if rec is None:
                    continue
                if turn_id is not None and rec.turn_id != turn_id:
                    continue
                if rec.action == "delegated_review" and (
                    tool != "delegate_task" or trusted_success is not True or rec.tool_name != tool
                    or not rec.turn_id or not rec.repo or not rec.target or not rec.revision
                    or len(rec.review_checks) != 1 or not _valid_review(rec)
                ):
                    continue
                # A successful rollup without its PR identity cannot authorize even
                # an unqualified review claim or appear as approval in delivery.
                if rec.review_checks and not (
                    rec.repo and re.fullmatch(r"pr#[1-9]\d*", rec.target or "")
                    and re.fullmatch("[0-9a-f]{40}", rec.revision or "")
                    and rec.action in ("pr_view", "pr_checks", "delegated_review")
                    and rec.outcome == "succeeded" and trusted_success is True
                ):
                    rec = replace(rec, review_checks=())
                receipts.append(rec)
                if rec.outcome == "succeeded":
                    if rec.domain != "github" or rec.kind == "mutation":
                        evidence.add(rec.domain)
            continue
        if not succeeded:
            continue

        if tool == "send_message":
            evidence.add("send_message")
        if tool == "cronjob":
            evidence.add("cronjob")
        if tool.startswith("github"):
            evidence.add("github")
            if not raw_receipts:
                receipts.extend(
                    extract_side_effect_receipts(tool, None, message.get("content"), succeeded=True, turn_id=turn_id)
                )
        if tool in {"browser_click", "browser_type", "browser_press"}:
            evidence.add("browser")
        if tool in {"image_generate", "text_to_speech"}:
            evidence.add("media")
        if tool in {
            "terminal",
            "execute_code",
            "process",
            "mcp_executor_execute",
            "mcp__executor__execute",
        }:
            evidence.add("generic_side_effect")
    return evidence, receipts


_GITHUB_MUTATION_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...], frozenset[str]], ...] = (
    (
        ("created", "opened", "submitted"),
        ("pull request", "pr"),
        frozenset({"pr_create"}),
    ),
    (
        ("created", "opened", "submitted"),
        ("issue",),
        frozenset({"issue_create"}),
    ),
    (
        ("created", "opened", "submitted"),
        ("github",),
        frozenset({"pr_create", "issue_create"}),
    ),
    (
        ("merged",),
        ("github", "pull request", "pr"),
        frozenset({"pr_merge"}),
    ),
    (
        ("pushed",),
        ("branch", "origin", "remote", "github", "repo", "repository", "commit", "commits", "pr", "pull request"),
        frozenset({"branch_push"}),
    ),
)


def _missing_github_mutation_evidence(
    final_response: str, evidence: set[str], receipts: Sequence[SideEffectReceipt], turn_id: str | None
) -> bool:
    github_receipts = [r for r in receipts if r.domain == "github"]
    for verbs, context_terms, allowed_actions in _GITHUB_MUTATION_GROUPS:
        scopes = _matching_claim_scopes(final_response, verbs, context_terms=context_terms)
        for sentence, context_scope in scopes:
            sent_repo, targets, revision = _extract_claimed_github_refs(sentence)
            ctx_repo, _, _ = _extract_claimed_github_refs(context_scope)
            repo = sent_repo or ctx_repo
            required_targets: tuple[str | None, ...] = targets or (None,)
            for target in required_targets:
                if not any(
                    _receipt_matches_claim(
                        rec,
                        required_kind="mutation",
                        allowed_actions=allowed_actions,
                        repo=repo,
                        target=target,
                        revision=revision,
                        turn_id=turn_id,
                    )
                    for rec in github_receipts
                ):
                    return True
    return False


def _sentence_slice(text: str, start_pos: int, end_pos: int) -> str:
    """Return the single sentence containing ``[start_pos, end_pos)`` (ignoring in-word dots like ``v1.2``)."""
    s_start = 0
    for m in _SENTENCE_SPLIT_RE.finditer(text, 0, start_pos):
        s_start = m.end()
    next_sep = _SENTENCE_SPLIT_RE.search(text, end_pos)
    s_end = next_sep.start() if next_sep is not None else len(text)
    return text[s_start:s_end].lower()


_ALL_MERGED_RE = re.compile(r"\ball (three|two|\d+) prs are merged\b", re.IGNORECASE)


def _missing_github_readback_evidence(
    cleaned_response: str, receipts: Sequence[SideEffectReceipt], turn_id: str | None
) -> bool:
    github_receipts = [r for r in receipts if r.domain == "github"]
    for count in _ALL_MERGED_RE.finditer(cleaned_response.lower()):
        scope = _sentence_slice(cleaned_response, count.start(), count.end())
        if _HISTORICAL_CLAIM_RE.search(scope.split("all ", 1)[0]):
            continue
        expected = {"three": "3", "two": "2"}.get(count[1], count[1])
        merged = {(r.repo, r.target) for r in github_receipts if r.repo and r.target
                  and r.action in ("pr_view", "pr_merge") and r.state == "MERGED" and r.outcome == "succeeded"}
        if str(len(merged)) != expected:
            return True
        for repo, target, revision in _extract_claimed_github_pairs(scope):
            if (repo or target or revision) and not any(
                _receipt_matches_claim(r, required_kind=None, required_state="MERGED",
                    allowed_actions=frozenset({"pr_view", "pr_merge"}), repo=repo, target=target,
                    revision=revision, turn_id=turn_id) for r in github_receipts
            ):
                return True
    for readback_match in _GITHUB_READBACK_VERIFY_RE.finditer(cleaned_response):
        prefix = cleaned_response[max(0, readback_match.start() - 40) : readback_match.start()]
        if _NEGATION_BEFORE_REVIEW_RE.search(prefix):
            continue
        scope = _sentence_slice(cleaned_response, readback_match.start(), readback_match.end())
        if _HISTORICAL_CLAIM_RE.search(scope):
            continue
        repo, targets, revision = _extract_claimed_github_refs(scope)
        if not (repo or targets or revision):
            continue
        state_m = _PR_STATE_CLAIM_RE.search(scope)
        claimed_state = state_m.group(1).upper() if state_m else None
        for target in targets or (None,):
            if not any(
                _receipt_matches_claim(
                    rec,
                    required_kind=None,
                    required_state=claimed_state,
                    repo=repo,
                    target=target,
                    revision=revision,
                    turn_id=turn_id,
                )
                for rec in github_receipts
            ):
                return True
    return False


def _collect_target_spans(scope: str, default_repo: str | None) -> list[tuple[int, int, str | None, str]]:
    """Collect every target occurrence ``(start, end, repo, target)`` in ``scope``."""
    spans: list[tuple[int, int, str | None, str]] = []
    for m in _REPO_CLAIM_RE.finditer(scope):
        if m.group(2):
            spans.append((m.start(), m.end(), m.group(1).lower(), f"pr#{m.group(2)}"))
    for pr_m in _PR_CLAIM_RE.finditer(scope):
        if not any(s <= pr_m.start() < e for s, e, _, _ in spans):
            spans.append((pr_m.start(), pr_m.end(), default_repo, f"pr#{pr_m.group(1)}"))
    for issue_m in _ISSUE_CLAIM_RE.finditer(scope):
        if not any(s <= issue_m.start() < e for s, e, _, _ in spans):
            spans.append((issue_m.start(), issue_m.end(), default_repo, f"issue#{issue_m.group(1)}"))
    for bm in _BRANCH_CLAIM_RE.finditer(scope):
        branch_name = bm.group(1).rstrip(".,;:!?").lower()
        if branch_name and branch_name not in {"to", "on", "in", "from", "into"}:
            spans.append((bm.start(), bm.end(), default_repo, f"branch:{branch_name}"))
    has_pr = any(t.startswith("pr#") for _, _, _, t in spans)
    has_issue = any(t.startswith("issue#") for _, _, _, t in spans)
    if has_pr or has_issue:
        prefix_kind = "pr" if has_pr else "issue"
        for bare_m in re.finditer(r"(?<!\w)#(\d+)\b", scope):
            if not any(s <= bare_m.start() < e for s, e, _, _ in spans):
                spans.append((bare_m.start(), bare_m.end(), default_repo, f"{prefix_kind}#{bare_m.group(1)}"))
    spans.sort(key=lambda item: item[0])
    return spans


def _extract_claimed_github_pairs(scope: str) -> list[tuple[str | None, str | None, str | None]]:
    """Return paired ``(repo, target, revision)`` tuples ensuring every target AND every revision is bound."""
    repo, _, _ = _extract_claimed_github_refs(scope)
    all_revs = list(_REV_CLAIM_RE.finditer(scope))
    spans = _collect_target_spans(scope, repo)
    if not spans:
        if all_revs:
            return [(repo, None, m.group(1).lower()) for m in all_revs]
        return [(repo, None, None)]
    if len(all_revs) == 1 and all_revs[0].start() > spans[-1][1]:
        between_tail = scope[spans[-1][1] : all_revs[0].start()].lower()
        directly_coordinated = len(spans) > 1 and all(
            re.fullmatch(r"[\s,]*(?:and|&|,)\s*", scope[spans[i][1] : spans[i + 1][0]], re.IGNORECASE)
            for i in range(len(spans) - 1)
        )
        if directly_coordinated or re.search(r"\b(?:both|all|each)\b", between_tail):
            shared_rev = all_revs[0].group(1).lower()
            return [(span_repo, target, shared_rev) for _s, _e, span_repo, target in spans]
    revs_by_span: list[list[str]] = [[] for _ in spans]
    for rev_m in all_revs:
        rev_val = rev_m.group(1).lower()
        owner_idx = 0
        for idx, (s, _e, _r, _t) in enumerate(spans):
            if s <= rev_m.start():
                owner_idx = idx
            else:
                between = scope[rev_m.end() : s].strip().lower()
                if between in {"of", "for", "on", "in", "of the", "for the"}:
                    owner_idx = idx
                break
        revs_by_span[owner_idx].append(rev_val)
    pairs: list[tuple[str | None, str | None, str | None]] = []
    for idx, (_s, _e, span_repo, target) in enumerate(spans):
        if revs_by_span[idx]:
            for rev_val in revs_by_span[idx]:
                pairs.append((span_repo, target, rev_val))
        else:
            pairs.append((span_repo, target, None))
    return pairs


def _missing_independent_review_evidence(
    cleaned_response: str, receipts: Sequence[SideEffectReceipt], turn_id: str | None = None,
    messages=(),
) -> bool:
    for match in _INDEPENDENT_REVIEW_CLAIM_RE.finditer(cleaned_response):
        prefix = cleaned_response[max(0, match.start() - 40) : match.start()]
        if _NEGATION_BEFORE_REVIEW_RE.search(prefix):
            continue
        scope = _sentence_slice(cleaned_response, match.start(), match.end())
        historical = re.search(
            r"(?:^|[.!?]\s+)earlier in operation ([^,\s]+),\s*$",
            cleaned_response[:match.start()], re.IGNORECASE,
        )
        candidates, operation = receipts, turn_id
        if historical:
            operation = historical.group(1)
            if operation == turn_id:
                return True
            boundary = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=0)
            prior = [m for m in messages[:boundary] if m.get("role") == "tool"]
            _, candidates = _collect_turn_evidence(prior, turn_id=operation)
        pairs = _extract_claimed_github_pairs(scope)
        # Remove list markers before splitting so "2." isn't a separate sentence.
        # Keep the empty prefix when a review claim starts a new sentence.
        prefix_text = re.sub(r"(?m)^[ \t]*(?:[-*•]|\d+[.)])[ \t]+", "", cleaned_response[:match.start()])
        fragments = _SENTENCE_SPLIT_RE.split(prefix_text)
        # An explicitly scoped review in a new sentence stands on its own.
        has_target = any(target for _, target, _ in pairs)
        context = fragments[-1:] if has_target else fragments[-2:]
        if not historical and any(
            _ALL_MERGED_RE.search(part) and not _HISTORICAL_CLAIM_RE.search(part.lower())
            for part in context
        ):
            merged = {(r.repo, r.target) for r in candidates if r.action in ("pr_merge", "pr_view")
                      and r.outcome == "succeeded" and r.state == "MERGED"}
            heads = {(r.repo, r.target, r.revision) for r in candidates if r.action == "pr_view"
                     and r.outcome == "succeeded" and r.state == "MERGED" and r.repo and r.target
                     and re.fullmatch("[a-f0-9]{40}", r.revision or "")}
            if not heads or {(repo, target) for repo, target, _ in heads} != merged:
                return True
            pairs = list(heads) + [pair for pair in pairs if any(pair)]
        for repo, target, revision in pairs:
            if historical and not (repo and target and revision and len(revision) == 40):
                return True
            groups = {}
            for rec in candidates:
                if not _receipt_matches_claim(rec, required_kind=None, repo=repo, target=target,
                                              revision=revision, turn_id=operation):
                    continue
                if rec.action not in ("pr_view", "pr_checks", "delegated_review"):
                    continue
                if revision and rec.action == "delegated_review" and rec.revision != revision:
                    continue
                groups.setdefault((rec.repo, rec.target, rec.revision), []).extend(rec.review_checks)
            if not groups or any(summarize_review_checks(checks) != ReviewStatus.INDEPENDENT_APPROVED
                                 for checks in groups.values()):
                return True
    return False


def evaluate_side_effect_evidence(
    messages: list[dict[str, Any]], final_response: str, *, turn_id: str | None = None
) -> EvidenceDecision:
    evidence, receipts = _collect_turn_evidence(messages, turn_id=turn_id)
    missing: list[str] = []

    if _has_affirmative_side_effect_claim(
        final_response, ("sent",), required_terms=("message",)
    ) and "send_message" not in evidence:
        missing.append("send_message")

    cleaned_response = (
        _strip_non_claim_spans(str(final_response or ""))
        .replace("\u2019", "'")
        .replace("\u2018", "'")
    )
    if _missing_github_mutation_evidence(final_response, evidence, receipts, turn_id) or (
        _missing_github_readback_evidence(cleaned_response, receipts, turn_id)
    ):
        missing.append("github")

    if _missing_independent_review_evidence(cleaned_response, receipts, turn_id=turn_id, messages=messages):
        missing.append("independent_review")

    if _has_affirmative_side_effect_claim(
        final_response,
        ("created", "paused", "resumed", "ran", "scheduled"),
        context_terms=("cron", "cronjob", "scheduler"),
    ) and "cronjob" not in evidence:
        missing.append("cronjob")
    if _has_affirmative_side_effect_claim(final_response, ("uploaded",)) and not (
        {"media", "browser", "generic_side_effect"} & evidence
    ):
        missing.append("upload")
    if _has_affirmative_side_effect_claim(final_response, ("deployed",)) and (
        "generic_side_effect" not in evidence
    ):
        missing.append("deploy")
    if _has_affirmative_side_effect_claim(
        final_response,
        ("deleted", "removed"),
        context_terms=(
            "remote",
            "repository",
            "repo",
            "branch",
            "issue",
            "pull request",
            "pr",
            "cronjob",
            "cron",
            "scheduler",
            "container",
            "image",
            "bucket",
            "artifact",
            "deployment",
            "service",
            "server",
            "domain",
            "record",
            "account",
            "user",
            "message",
            "job",
            "workflow",
        ),
    ) and not (
        {"cronjob", "github", "browser", "generic_side_effect"} & evidence
    ):
        missing.append("delete")

    return EvidenceDecision(bool(missing), list(dict.fromkeys(missing)))


def _split_warning_blocks(text: str) -> list[tuple[str, bool, str]]:
    """Split text into ``(separator, is_warning, block_text)`` preserving original separators."""
    lines = text.splitlines(keepends=True)
    blocks: list[tuple[str, bool, str]] = []
    buf: list[str] = []
    pending_sep = ""
    in_warning = False

    def flush() -> None:
        nonlocal buf, pending_sep, in_warning
        if not buf:
            return
        raw = "".join(buf)
        stripped = raw.rstrip("\r\n")
        trailing = raw[len(stripped) :]
        blocks.append((pending_sep, in_warning, stripped))
        pending_sep = trailing
        buf = []
        in_warning = False

    for line in lines:
        stripped_line = line.lstrip()
        if not stripped_line:
            if in_warning:
                flush()
                pending_sep += line
            else:
                buf.append(line)
            continue
        starts_warning = stripped_line.startswith(_WARNING_PREFIXES)
        if starts_warning:
            flush()
            in_warning = True
            buf.append(line)
        elif in_warning and not (
            stripped_line.startswith(("- ", "* ", "Outcome status:")) or line[:1] in (" ", "\t")
        ):
            flush()
            buf.append(line)
        else:
            buf.append(line)
    flush()
    if pending_sep:
        blocks.append((pending_sep, False, ""))
    return blocks


def deduplicate_response_warnings(text: str) -> str:
    """Remove duplicate identical warning blocks within a single response.

    Leaves ordinary messages (with no warning lines) byte-for-byte untouched,
    preserves distinct warnings and non-warning blank lines, and handles
    warnings separated by either single or double newlines.
    """
    if not text or not isinstance(text, str):
        return text
    if not any(line.lstrip().startswith(_WARNING_PREFIXES) for line in text.splitlines()):
        return text
    seen_warnings: set[str] = set()
    out: list[str] = []
    for sep, is_warning, block in _split_warning_blocks(text):
        if is_warning:
            key = block.strip()
            if key in seen_warnings:
                continue
            seen_warnings.add(key)
        out.append(sep + block)
    return "".join(out)


def append_warning_once(text: str, warning: str) -> str:
    """Append ``warning`` to ``text`` only if an identical warning block is not already present."""
    if not warning:
        return deduplicate_response_warnings(text)
    deduped = deduplicate_response_warnings(text)
    normalized_warning = warning.strip()
    existing_warnings = {
        block.strip()
        for _, is_warning, block in _split_warning_blocks(deduped)
        if is_warning and block.strip()
    }
    if normalized_warning in existing_warnings:
        return deduped
    base = deduped.rstrip()
    return f"{base}\n\n{normalized_warning}" if base else normalized_warning


def build_side_effect_evidence_footer(
    messages: list[dict[str, Any]], final_response: str, *, turn_id: str | None = None
) -> str:
    """Return a delivery-only warning for unsupported current-turn claims."""

    decision = evaluate_side_effect_evidence(messages, final_response, turn_id=turn_id)
    if not decision.requires_evidence:
        return ""
    missing = ", ".join(decision.missing_evidence_for)
    footer = (
        "⚠️ Side-effect evidence regulator: this response claims external or "
        f"state-changing action(s) without current-turn evidence for: {missing}. "
        "Require a tool result handle/status/readback before treating the claim as complete."
    )
    _, receipts = _collect_turn_evidence(messages, turn_id=turn_id)
    cleaned = (
        _strip_non_claim_spans(str(final_response or ""))
        .replace("\u2019", "'")
        .replace("\u2018", "'")
    )
    github_receipts = [r for r in receipts if r.domain == "github"]
    if github_receipts and ({"github", "independent_review"} & set(decision.missing_evidence_for)):
        scoped = _scope_receipts_for_footer(cleaned, github_receipts, decision.missing_evidence_for, turn_id)
        if scoped:
            groups = {}
            for rec in scoped:
                key = (rec.repo, rec.target, rec.revision)
                groups.setdefault(key, []).append(rec)
            for key, group in groups.items():
                report = build_outcome_report_from_receipts(group)
                label = " ".join(x for x in key if x)
                footer += f"\n- Target: {label}\n{format_partial_outcome_report(report)}"
    return footer


def _scope_receipts_for_footer(
    cleaned_response: str,
    github_receipts: Sequence[SideEffectReceipt],
    missing: Sequence[str],
    turn_id: str | None,
) -> list[SideEffectReceipt]:
    """Select only receipts matching UNSATISFIED failing claim(s)' paired (repo, target, revision)."""
    failing_claims: list[tuple[str | None, str | None, str | None]] = []
    if "independent_review" in missing:
        for m in _INDEPENDENT_REVIEW_CLAIM_RE.finditer(cleaned_response):
            prefix = cleaned_response[max(0, m.start() - 40) : m.start()]
            if _NEGATION_BEFORE_REVIEW_RE.search(prefix):
                continue
            scope = _sentence_slice(cleaned_response, m.start(), m.end())
            for repo, target, rev in _extract_claimed_github_pairs(scope):
                matching_checks = [
                    c
                    for r in github_receipts
                    if _receipt_matches_claim(
                        r, required_kind=None, repo=repo, target=target, revision=rev, turn_id=turn_id
                    )
                    for c in r.review_checks
                ]
                if summarize_review_checks(matching_checks) != ReviewStatus.INDEPENDENT_APPROVED:
                    failing_claims.append((repo, target, rev))
    if not failing_claims:
        failing_claims = _extract_claimed_github_pairs(cleaned_response.lower())
    return [
        r for r in github_receipts
        if any(
            (not repo or r.repo == repo) and (not target or r.target == target)
            and (not rev or (r.revision and r.revision.startswith(rev)))
            for repo, target, rev in failing_claims
        )
    ]
