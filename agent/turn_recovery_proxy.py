"""Recognize exhausted proxy quota before waiting out a transport retry."""
import re

from agent.error_classifier import FailoverReason, _error_payload


def should_switch_for_proxy_quota(agent, api_error, reason, messages, *, retry_count, status_code, output_cap_error):
    """Only switch a fresh turn with a structured quota cause and no partial reply."""
    if retry_count != 1 or status_code != 503 or reason != FailoverReason.overloaded or output_cap_error:
        return False
    message = _error_payload(getattr(api_error, "body", None)).get("message")
    return (
        isinstance(message, str)
        and bool(re.match(
            r"auth_unavailable: no auth available \(providers=[^;()]+; "
            r"last upstream error: usage_limit_reached(?=[:)])",
            message,
        ))
        and not getattr(agent, "_current_streamed_assistant_text", "")
        and not any(item.get("_length_continuation_fragment") for item in messages)
    )
