"""Plain-language copy for the one-line cron failure notice delivered to a job's chat.

The scheduler classifies the failure text through ``agent.error_classifier.classify_api_error``
(one classifier for the whole app, no cron-local regex ladder) and looks the verdict up here.
Every notice says WHAT happened and WHAT TO DO, and names the exact ``hermes cron`` command plus
the real output directory — "cron output" alone sent operators hunting.
"""

from __future__ import annotations

import math
import re
from typing import Any, Optional

from hermes_constants import display_hermes_home


def cron_output_dir_display(job_id: str) -> str:
    """User-facing path of a job's saved run output (profile-aware)."""
    return f"{display_hermes_home()}/cron/output/{job_id}/"


_HTTP_STATUS_IN_TEXT = re.compile(r"(?:\bHTTP\b|\bError code\b|\bstatus(?: code)?\b)\W{0,3}(\b[45]\d\d\b)", re.IGNORECASE)
_LEADING_EXC_TYPE = re.compile(r"^(?:[\w.]+\.)?([A-Z]\w*(?:Error|Timeout|Exception))\s*:")


UNVERIFIED_COMPLETION = "unverified_completion"


def classify_cron_failure_reason(text: str) -> str:
    """``FailoverReason`` value for a cron failure string (``"unknown"`` when unclassifiable).

    The scheduler only has ``str(exc)``, so the status code and exception type the classifier
    keys on are rebuilt from the text: a whole-token HTTP code after ``HTTP`` / ``Error code`` /
    ``status`` (a bare ``429`` inside a job id or hash never counts, #83188) and a leading
    ``ReadTimeout:``-style type prefix. The completion verifier's verdict is a reason of its own:
    its file names and tool errors are never read as a provider failure."""
    from agent.completion_verifier import UNVERIFIED_SUMMARY_PREFIX
    from agent.error_classifier import classify_api_error

    if UNVERIFIED_SUMMARY_PREFIX in text[:80]:
        return UNVERIFIED_COMPLETION
    status = _HTTP_STATUS_IN_TEXT.search(text)
    type_name = _LEADING_EXC_TYPE.match(text)
    exc_cls = type(type_name.group(1), (Exception,), {}) if type_name else Exception
    exc = exc_cls(text)
    if status:
        exc.status_code = int(status.group(1))
    return classify_api_error(exc).reason.value


# What happened, per reason: the one gloss table shared with subagent notices lives in
# agent/turn_failure_copy.py so the two never drift; the job is the subject here.
def _provider_failure_cause(reason: str) -> Optional[str]:
    from agent.turn_failure_copy import failure_cause_gloss

    return failure_cause_gloss(reason, subject="this job", possessive="the job's")


_TRANSIENT_REASONS = frozenset({"timeout", "rate_limit", "upstream_rate_limit", "overloaded", "server_error"})

# Reason -> what to do. Transient reasons get the backup-provider clause from the scheduler
# (it knows whether a fallback chain is configured) instead of a fixed sentence.
_PROVIDER_FAILURE_ACTION: dict[str, str] = {
    "billing": (
        "Top up or wait for the limit to reset, or pin another provider with "
        "`hermes cron edit {job_id} --provider <name>`."
    ),
    "auth": (
        "Sign in again with /login (or `{relogin}` in a terminal), or pin a "
        "working provider with `hermes cron edit {job_id} --provider <name>`, then "
        "`hermes cron run {job_id}` to retry."
    ),
    "model_not_found": "Pick another model with `hermes cron edit {job_id} --model <name>`.",
    "upstream_blocked": (
        "A firewall in front of the provider blocked the request (not your key): set a User-Agent "
        "via `extra_headers` on the provider's custom_providers entry, or pin another provider with "
        "`hermes cron edit {job_id} --provider <name>`."
    ),
    "context_overflow": "Shorten the job's prompt with `hermes cron edit {job_id} --prompt <text>`.",
}
_PROVIDER_FAILURE_ACTION["auth_permanent"] = _PROVIDER_FAILURE_ACTION["auth"]
_PROVIDER_FAILURE_ACTION["billing_unverified"] = _PROVIDER_FAILURE_ACTION["billing"]
_PROVIDER_FAILURE_ACTION["payload_too_large"] = _PROVIDER_FAILURE_ACTION["context_overflow"]
_PROVIDER_FAILURE_ACTION["content_policy_blocked"] = (
    "Reword the job's prompt with `hermes cron edit {job_id} --prompt <text>`, or pick another "
    "model with `hermes cron edit {job_id} --model <name>`."
)
_PROVIDER_FAILURE_ACTION["provider_policy_blocked"] = (
    "Retrying won't help: check the account's status and data/privacy settings with the provider, "
    "or pin another model with `hermes cron edit {job_id} --model <name>`."
)
_PROVIDER_FAILURE_ACTION["region_blocked"] = (
    "Retrying won't help from here: pin a provider or model that serves this region with "
    "`hermes cron edit {job_id} --provider <name>` and `--model <name>`."
)
_PROVIDER_FAILURE_ACTION["reasoning_configuration"] = (
    "Retrying won't help: set a reasoning effort this model allows (the `reasoning_effort` setting), "
    "or pin another model with `hermes cron edit {job_id} --model <name>`."
)
_PROVIDER_FAILURE_ACTION["guardrail_blocked"] = (
    "The provider's prompt-injection guardrail blocked the request (not your key; tool output is "
    "scanned too): set it to Redact or Flag in the provider's settings (OpenRouter: Workspaces → "
    "Guardrails), or pin another provider with `hermes cron edit {job_id} --provider <name>`."
)
_DISCONTINUED_LOGIN_ACTION = (
    "{remedy} If this job pins its provider, change it with `hermes cron edit {job_id} --provider <name>`, "
    "then `hermes cron run {job_id}` to retry."
)
_DEFAULT_FAILURE_ACTION = "Run it again with `hermes cron run {job_id}`, or edit it with `hermes cron edit {job_id}`."


def _inherited_discontinued_login() -> tuple[str, str]:
    """``(slug, command)`` for the cron/main default an unpinned job ran on when its sign-in is
    discontinued (its remedy applies to this job too); ``("", "")`` otherwise, so every other default
    keeps the placeholder. ``command`` is set when the slug came from ``cron.model_provider``: the
    job reads that key before ``model.provider``, and ``hermes model`` writes only the latter."""
    from agent.turn_failure_copy import discontinued_login_remedy
    from cron.scheduler_preflight import cron_default_provider
    from hermes_cli.config import load_config_readonly
    from hermes_constants import profile_cli_selector

    cfg = load_config_readonly() or {}
    model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    cron_slug = cron_default_provider(cfg)
    slug = cron_slug or str(model.get("provider") or "").strip()
    if not discontinued_login_remedy(slug):
        return "", ""
    hermes = f"hermes {profile_cli_selector()}"
    return slug, (f"{hermes}config set cron.model_provider <provider>` and its model with "
                  f"`{hermes}config set cron.model <model>" if cron_slug else "")


def provider_failure_notice(
    job_name: str, job_id: str, reason: str, *, backup_provider_phrase: str, provider: Any = None,
) -> Optional[str]:
    """The notice for a provider-shaped ``reason``, or None when the reason is not one
    (an unclassified failure, or the completion verifier's :data:`UNVERIFIED_COMPLETION`, both
    of which the scheduler reports in the generic notice).
    ``provider`` is the job's pinned slug (if any) so the auth action names its exact sign-in."""
    cause = _provider_failure_cause(reason)
    if cause is None:
        return None
    if reason in _TRANSIENT_REASONS:
        action = (
            f"{backup_provider_phrase} It will run again at its next scheduled time; "
            f"`hermes cron run {job_id}` tries now."
        )
    else:
        template = _PROVIDER_FAILURE_ACTION.get(reason, _DEFAULT_FAILURE_ACTION)
        relogin = remedy = ""
        if "{relogin}" in template:  # only the auth copy names a command; skip the lookup otherwise
            from agent.turn_failure_copy import discontinued_login_remedy, relogin_command_hint

            relogin = relogin_command_hint(provider)
            slug, command = ("", "") if provider else _inherited_discontinued_login()
            remedy = discontinued_login_remedy(provider or slug, command=command)
        action = template.format(job_id=job_id, relogin=relogin)
        if remedy:  # a discontinued sign-in: switching providers is the fix, not signing in again
            action = _DISCONTINUED_LOGIN_ACTION.format(remedy=remedy, job_id=job_id)
    return (
        f"⚠️ Cron '{job_name}' failed: {cause}. {action} "
        f"Run log: `hermes cron runs {job_id}`."
    )


def generic_failure_notice(job_name: str, job_id: str, cleaned_error: str) -> str:
    """Unclassified failure: the cleaned error text plus where to look and what to do."""
    return (
        f"⚠️ Cron '{job_name}' failed: {cleaned_error}. "
        f"See the full run with `hermes cron runs {job_id}` (output saved under "
        f"{cron_output_dir_display(job_id)}); run it again with `hermes cron run {job_id}`, "
        f"edit it with `hermes cron edit {job_id}`, or pause it with `hermes cron pause {job_id}`."
    )


def delivery_failed_notice(job_name: str, job_id: str, reason: str, *, uncertain: bool = False) -> str:
    """The run finished, but its result did not reach the target (the run itself did not fail).
    ``uncertain``: the sender died mid-send, so the result may have arrived after all."""
    outcome = "its result may not have been delivered" if uncertain else "delivering its result failed"
    return (
        f"⚠️ Cron '{job_name}' ran, but {outcome}: {reason}. "
        f"The output is saved under {cron_output_dir_display(job_id)}; see `hermes cron runs {job_id}`, "
        f"or change where it goes with `hermes cron edit {job_id} --deliver <target>`."
    )


def script_timeout_notice(job_name: str, job_id: str) -> str:
    return (
        f"⚠️ Cron '{job_name}' failed: its script timed out. No model was invoked. "
        f"Check the script's output under {cron_output_dir_display(job_id)} or `hermes cron runs {job_id}`, "
        f"then run it again with `hermes cron run {job_id}`."
    )


def inactivity_notice(job_name: str, job_id: str) -> str:
    return (
        f"⚠️ Cron '{job_name}' failed: the job stalled — it stopped doing anything for too long "
        f"and was cut off. Check what it was doing in the saved output under "
        f"{cron_output_dir_display(job_id)} (`hermes cron runs {job_id}`), then run it again with "
        f"`hermes cron run {job_id}`."
    )


def script_failed_notice(job_name: str, job_id: str, detail: str = "") -> str:
    """A job's script (or monitor source) failed for a reason other than a timeout before any
    model was invoked. A ``no_agent`` script may have run partway (it IS the job), so the copy
    never claims the job did not start.

    Deliberately does NOT echo the captured output. A crashed script's text always carries a
    traceback, and therefore whatever the script put on its own command line: a monitor shelling out
    with ``curl -u user:token`` leaked an app password into the alert, the run output and the
    executions ledger (field-reported 2026-09-27). Only a caller-vetted one-line diagnostic travels
    as *detail*; the operator reads the rest locally.
    """
    detail = detail.strip()
    if detail and detail[-1] not in ".!?":
        detail += "."
    head = (
        f"⚠️ Cron '{job_name}' failed: {detail} No model was invoked."
        if detail
        else f"⚠️ Cron '{job_name}' failed: its script or monitor source did not finish "
             f"successfully. No model was invoked."
    )
    return (
        f"{head} The captured output is in {cron_output_dir_display(job_id)} "
        f"(`hermes cron runs {job_id}`) and may contain credentials the script printed — read it "
        f"there, then fix the script or source and retry with `hermes cron run {job_id}` "
        f"(or pause it: `hermes cron pause {job_id}`)."
    )


# Failure strings cron.scheduler_script and cron.monitor return before any model call. Matched on
# the leading shape only: their tail is captured output (a traceback "timed out", a third-party
# "HTTP 403", a script body stored as the path) that the provider classifier misreads.
_SOURCE_FAILURE_PREFIXES = (
    "script exited with code",
    "script execution failed",
    "script not found",
    "script path is not a file",
    "script cancelled",
    "blocked: script path",
    "interpreter must be ",
    "interpreter not found:",
    "interpreter path is not a file:",
    "interpreter is not executable:",
    "unable to resolve interpreter path",
    "cannot run .sh/.bash script",
    "monitor_url fetch failed",
    "monitor_url must be http(s):",
    "monitor_url blocked:",
    "monitor_url redirect without a location header",
    "monitor_url exceeded ",
    "monitor job has neither",
)
# Path diagnostics carry no captured output, but their value is whatever the operator typed into
# `script`/`interpreter`: a script body (#99988) or a pasted key. Their cause always travels; the
# value only when it reads as a script or Python executable (its last component names one), never
# a bare token that only resolves to a missing file.
_PATH_DIAGNOSTIC = re.compile(
    r"(Script not found|Script path is not a file|Interpreter not found|Interpreter path is not a file"
    r"|Interpreter is not executable): (.*?)(?:\. Cron scripts .*)?", re.DOTALL)
_PLAIN_PATH = re.compile(
    r"(?:(?:[A-Za-z]:)?[\w.~+\\/-]*[\\/])?(?:[\w.+-]+\.(?:py|sh|bash)|pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?)")
# Monitor refusals whose whole text is fixed (no URL, body or captured output) and names the fix.
_FIXED_DIAGNOSTIC = re.compile(
    r"monitor_url exceeded \d+ redirects"
    r"|monitor_url redirect without a Location header|monitor_url blocked: private/internal or unsafe "
    r"destination \(intranet monitors need security\.allow_private_urls: true\)")


def _vetted_detail(text: str) -> str:
    """The part of a runner failure known to carry no captured output, or ``""``."""
    path = _PATH_DIAGNOSTIC.fullmatch(text)
    if path:
        value = path.group(2)
        return f"{path.group(1)}: {value}" if len(value) <= 200 and _PLAIN_PATH.fullmatch(value) else path.group(1)
    return text if _FIXED_DIAGNOSTIC.fullmatch(text) else ""


# Leading runner shapes whose text up to here is fixed; anything after is captured output or a path.
_RUNNER_HEAD = re.compile(r"^(Script exited with code -?\d+|Script timed out after \d+s|Script cancelled)")
# The runner's free-text failures, whole, in its own punctuation. An agent's own failure report is
# stored in the same field and may open with the same words, followed by its prose.
_RUNNER_FREE_TEXT_HEADS = (
    "script exited with code", "script timed out", "script cancelled", "script execution failed")
_RUNNER_FREE_TEXT = re.compile(
    r"Script exited with code -?\d+(?:\n(?:stderr|stdout):\n.*)?|Script timed out after \d+s: .*"
    r"|Script cancelled:.*|Script execution failed:.*", re.DOTALL)


def script_failure_summary(text: str) -> str:
    """One line describing a script failure that may leave this host (the model, and through its
    reply the chat): the vetted diagnostic, else the runner's fixed head, never captured output."""
    if detail := _vetted_detail(text):
        return detail
    head = _RUNNER_HEAD.match(text.strip())
    return head.group(1) if head else "The script did not finish successfully."


def source_failure_for_model(job_id: str, text: str) -> Optional[str]:
    """What the model may read of a stored script/monitor runner failure, or None when ``text`` is
    not one. A job listing or a manual-run result reaches the model, and through its reply a chat,
    so the captured output stays behind; `hermes cron list` and the run log keep the full text."""
    text = text.strip()
    lower = text.lower()
    if not lower.startswith(("script timed out", *_SOURCE_FAILURE_PREFIXES)):
        return None
    if lower.startswith(_RUNNER_FREE_TEXT_HEADS) and not _RUNNER_FREE_TEXT.fullmatch(text):
        return None
    head = _RUNNER_HEAD.match(text)
    summary = _vetted_detail(text) or (
        head.group(1) if head else "The script or monitor source did not finish successfully")
    return f"{summary.rstrip('.')}. Details stay on the host: `hermes cron runs {job_id}`."


def source_failure_notice(job_name: str, job_id: str, text: str) -> Optional[str]:
    """Notice for a script/monitor runner failure, or None when ``text`` is not one."""
    lower = text.lower()
    if lower.startswith("script timed out"):
        return script_timeout_notice(job_name, job_id)
    if not lower.startswith(_SOURCE_FAILURE_PREFIXES):
        return None
    return script_failed_notice(job_name, job_id, _vetted_detail(text))


def blocked_config_notice(job_name: str, reason: str) -> str:
    """One-time notice when the pre-run configuration check refused to start the job."""
    reason = reason.rstrip()
    if reason and reason[-1] not in ".!?":
        reason += "."
    return (
        f"⛔ Cron '{job_name}' did not run: {reason} Nothing was charged. Hermes will try again at "
        "the next scheduled time and will not repeat this alert; check with "
        "`hermes cron doctor`."
    )


def _no_agent_output_evidence(text: str) -> str:
    """Operational fields that can travel without echoing arbitrary captured command lines."""
    lines = text[:4000].splitlines()
    ratios = [
        match.group(0)
        for match in re.finditer(r"\b[A-Za-z_]\w*=([0-9]+)/([0-9]+)\b", text[:4000])
        if int(match.group(1)) < int(match.group(2))
    ]
    stages = [
        " ".join(re.findall(r"\b(?:stage=[\w-]+|rc=-?\d+|elapsed=\d+(?:\.\d+)?s)\b", line))
        for line in lines if "failed" in line.lower()
    ]
    evidence = [*ratios[:1], *[stage for stage in stages if stage][-1:]]
    # Legacy source failures identify the failed input before their prose diagnostic.
    source = re.match(r"Script failed: ([\w./+-]+\.(?:md|json|csv|txt|log))(?=\s|$)", text)
    if source:
        evidence.append(source.group(1))
    if "DNS timeout/unreachable" in text[:4000]:
        evidence.append("DNS timeout/unreachable")
    return "; ".join(evidence)[:120]


def _classify_no_agent_script_failure(job_name: str, job_id: str, text: str) -> str:
    """Classify a ``no_agent=True`` script failure for chat delivery.

    ``no_agent`` jobs never touch a provider/fallback chain — the script IS
    the job. So every provider classifier (rate-limit, timeout, auth) is
    semantically wrong here, even when the raw error string happens to
    contain ``timeout``, ``429``, or ``authentication`` (those tokens
    routinely appear *inside* the script's own stdout/JSON).

    Produces a bounded, sanitized script-failure message. When the script
    emitted a safe structured ``kind`` (e.g. ``collector_timeout``) we
    surface it so the operator knows *what* broke, alongside any
    ``timeout_seconds``. Other output contributes only bounded operational
    fields; paths, command lines and tracebacks stay in the local run output.
    """
    import json as _json

    lower = text.lower()
    # Refusals may carry a pasted script body or URL, never operational stdout.
    notice = source_failure_notice(job_name, job_id, text)
    if notice is not None and not lower.startswith("script exited with code"):
        return notice

    # A script-execution timeout signal (subprocess ``SIGTERM``/exit 124, an
    # explicit scheduler timeout phrase, or a structured timeout ``kind``).
    # Do not infer execution timeout from arbitrary service output such as
    # ``DNS timeout/unreachable`` or configured limits like ``timeout=25s``
    # emitted by a script that exited normally.
    is_timeout = (
        "script timed out after" in lower
        or "command timed out after" in lower
        or "subprocess.timeoutexpired" in lower
        or "collector_timeout" in lower
        or "exit code 124" in lower
        or "exited with code 124" in lower
        or "signal 15" in lower
    )

    # Try to lift a safe structured ``kind`` (+ optional ``timeout_seconds``)
    # from the first JSON object on the script's stdout. Only short, safe
    # scalar fields are surfaced — never nested blobs.
    kind: str | None = None
    timeout_seconds: str | None = None
    # Bound the scan window so a multi-KB stdout blob is never fully parsed.
    for candidate in _extract_json_candidates(text[:4000]):
        try:
            obj = _json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        k = obj.get("kind")
        if isinstance(k, str) and k and _is_safe_kind(k):
            kind = k
        ts = obj.get("timeout_seconds")
        if (
            isinstance(ts, (int, float))
            and not isinstance(ts, bool)
            and math.isfinite(float(ts))
            and 0 <= float(ts) <= 31_536_000
        ):
            timeout_seconds = str(int(ts))
        if kind:
            break

    # Preserve timeout treatment for safe structured kinds beyond the common
    # ``collector_timeout`` spelling without scanning arbitrary prose.
    if kind and "timeout" in kind.lower():
        is_timeout = True

    if kind:
        detail = f"script failure: {kind}"
        if timeout_seconds:
            detail += f" (timeout {timeout_seconds}s)"
    elif is_timeout:
        detail = "script timed out"
    else:
        cleaned = _no_agent_output_evidence(text)
        detail = f"script failed: {cleaned}" if cleaned else "script failed"

    no_model_clause = " No model was invoked." if is_timeout or detail == "script failed" else ""
    return (
        f"⚠️ Cron '{job_name}' failed: {detail}."
        f"{no_model_clause} Full output saved in cron output."
    )


def _extract_json_candidates(text: str) -> list[str]:
    """Yield plausible JSON object substrings from ``text``.

    A no_agent error looks like ``Script exited with code 1\\nstdout:\\n{...}``.
    We scan for ``{`` ... matching ``}`` spans. Bounded to the first few to
    avoid quadratic scans on adversarial input.
    """
    candidates: list[str] = []
    search_from = 0
    while len(candidates) < 3:
        start = text.find("{", search_from)
        if start == -1:
            break
        depth = 0
        end = start
        in_str = False
        escape = False
        for i in range(start, min(len(text), start + 4000)):
            ch = text[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
        if depth == 0 and end > start:
            candidates.append(text[start:end])
            search_from = end
        else:
            break
    return candidates


def _is_safe_kind(kind: str) -> bool:
    """Only allow ``[a-z0-9_]+`` kind tokens into the delivery message.

    Prevents a malicious/buggy script from injecting arbitrary formatting or
    control characters via the ``kind`` field.
    """
    return bool(re.fullmatch(r"[a-z0-9_]{1,48}", kind))


_NOTICE_PREFIXES = ("⚠️ Cron ", "⛔ Cron ")


def is_failure_notice(text: str) -> bool:
    """Whether *text* is one of this module's cron notices rather than a run's own result."""
    return str(text or "").lstrip().startswith(_NOTICE_PREFIXES)
