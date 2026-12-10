"""Canonical transcript value codecs shared by storage writers and replay verification.

These transformations operate only on values: no database, profile or process state.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any, Optional

from .messages import CONTENT_JSON_PREFIX as _CONTENT_JSON_PREFIX

logger = logging.getLogger("hermes_state")
_INVALID = object()
_SURROGATE_RE = re.compile(r'[\ud800-\udfff]')

def _sanitize_surrogates(text: str) -> str:
    """Replace lone surrogate code points with U+FFFD; no-op when none present."""
    # ``str.isascii`` is an O(1) flag check; surrogates are never ASCII, so the
    # regex scan only runs for the (rare) non-ASCII leaf.
    if text.isascii():
        return text
    return _SURROGATE_RE.sub('\ufffd', text)


def _scrub_surrogates(value: Any) -> Any:
    """Lone surrogates make sqlite3 raise UnicodeEncodeError and abort the whole write."""
    return _sanitize_surrogates(value) if isinstance(value, str) else value


def _json_or(raw: Any, fallback: Any, warning: str) -> Any:
    """``json.loads(raw)``; on failure log *warning* and return *fallback*."""
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning(warning)
        return fallback


def _encode_content(content: Any) -> Any:
    """Serialize list/dict content (multimodal parts) as a sentinel-prefixed JSON string (sqlite3 binds
    only scalars). Lone UTF-16 surrogates (unsanitized web-scraped tool results) are scrubbed here: left
    raw, sqlite3 raises UnicodeEncodeError and the session silently stops persisting. Pairs with
    :meth:`_decode_content`.

    A literal string carrying the reserved ``\\x00json:`` prefix is indistinguishable from
    stored structured content, so it is JSON-string-wrapped (decoded back verbatim on read)
    instead of written raw — a crafted import can't smuggle the marker in and have the read
    path decode attacker-chosen structure."""
    if isinstance(content, str):
        content = _sanitize_surrogates(content)
        if not content.startswith(_CONTENT_JSON_PREFIX):
            return content
        # Fall through: escape the reserved prefix by double-encoding the literal.
    elif content is None or isinstance(content, (bytes, int, float)):
        return content
    try:
        return _CONTENT_JSON_PREFIX + json.dumps(content)  # ensure_ascii escapes surrogates: bindable
    except (TypeError, ValueError):
        return _sanitize_surrogates(str(content))


def _decode_content(content: Any) -> Any:
    """Reverse :meth:`_encode_content`; returns scalars unchanged. Fail closed: a reserved-prefix
    string that isn't valid JSON (a legacy/malformed marker row) returns the raw string."""
    if isinstance(content, str) and content.startswith(_CONTENT_JSON_PREFIX):
        return _json_or(content[len(_CONTENT_JSON_PREFIX):], content,
            "Failed to decode JSON-encoded message content; returning raw string")
    return content


def _encode_display_metadata(display_metadata: Any) -> Optional[str]:
    """Serialize ``display_metadata`` for its TEXT column; an already-serialized JSON string
    (import/replace paths) is not double-encoded."""
    if not display_metadata:
        return None
    if isinstance(display_metadata, str):
        display_metadata = _json_or(display_metadata, _INVALID, "Ignoring non-JSON display metadata on write")
        if display_metadata is _INVALID:
            return None
        if not isinstance(display_metadata, dict):
            logger.warning("Ignoring non-object display metadata on write")
            return None
    elif not isinstance(display_metadata, dict):
        logger.warning("Ignoring unexpected display metadata type on write: %s", type(display_metadata).__name__)
        return None
    return json.dumps(display_metadata)


def _decode_display_metadata(raw: Any) -> Optional[dict[str, Any]]:
    """Decode a ``display_metadata`` column to a dict (never raw TEXT: the desktop does ``'task_count'
    in meta``). Pre-guard rows are double-encoded, so a second string layer is unwrapped."""
    if raw is None:
        return None
    meta = raw
    for _ in range(2):  # pre-guard rows carry a second string layer
        if isinstance(meta, str):
            meta = _json_or(meta, _INVALID, "Ignoring invalid display metadata on message row")
    if meta is _INVALID:
        return None
    if not isinstance(meta, dict):
        logger.warning("Ignoring non-object display metadata on message row")
        return None
    return meta


def _reasoning_json_text(value: Any) -> Optional[str]:
    """Serialize a structured reasoning field for its TEXT column. Strings are stored as-is: round-trips
    (get_messages -> replace_messages) hand back raw TEXT; re-dumping would double-encode it and
    reasoning-replay consumers (``isinstance(..., list)``) would drop it."""
    return None if not value else (value if isinstance(value, str) else json.dumps(value))


def canonical_transcript_message(message: Mapping[str, Any]) -> dict[str, Any]:
    """The persisted row values for one live message, excluding generated row identity."""
    role = message.get("role", "unknown")
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, str):
        try:
            tool_calls = json.loads(tool_calls)
        except (json.JSONDecodeError, TypeError):
            tool_calls = []

    expected = {
        "role": role,
        "content": _decode_content(_encode_content(message.get("content"))),
        "tool_call_id": message.get("tool_call_id"),
        "tool_calls": tool_calls if tool_calls else None,
        "tool_name": _scrub_surrogates(message.get("tool_name")),
        "effect_disposition": None,
        "token_count": None,
        "finish_reason": None,
        "reasoning": (
            _scrub_surrogates(message.get("reasoning"))
            if role == "assistant" else None
        ),
        "reasoning_content": (
            _scrub_surrogates(message.get("reasoning_content"))
            if role == "assistant" else None
        ),
        "reasoning_details": _reasoning_json_text(
            message.get("reasoning_details") if role == "assistant" else None
        ),
        "codex_reasoning_items": _reasoning_json_text(
            message.get("codex_reasoning_items") if role == "assistant" else None
        ),
        "codex_message_items": _reasoning_json_text(
            message.get("codex_message_items") if role == "assistant" else None
        ),
        "platform_message_id": (
            message.get("platform_message_id") or message.get("message_id")
        ),
        "observed": 1 if message.get("observed") else 0,
        "api_content": _scrub_surrogates(
            message.get("api_content")
            if isinstance(message.get("api_content"), str) else None
        ),
        "display_kind": _scrub_surrogates(message.get("display_kind")),
        "display_metadata": _decode_display_metadata(
            _encode_display_metadata(message.get("display_metadata"))
        ),
    }
    timestamp = message.get("timestamp")
    if timestamp is not None:
        try:
            expected["timestamp"] = float(
                timestamp.timestamp() if hasattr(timestamp, "timestamp") else timestamp
            )
        except (TypeError, ValueError):
            # SessionDB substitutes time.time() for an absent or
            # malformed timestamp; no stable intended value exists
            # to verify in that case.
            pass
    return expected
