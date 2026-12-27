"""Completion verification before a turn settles.

A finished reply is not a finished task. Before a text answer ends the turn, the verifier compares
what the request explicitly asked for (a file to create, a reply in JSON) and what the answer says
was written with what this turn actually did, and reads those files back from disk. A requested
file that was never written, a claim the evidence contradicts, an external action claimed without
a tool result, or a reply that is not the JSON the request asked for settles the turn as not
completed (``completed=False``) with a notice naming the items.

The verifier only reads. It never repeats a write, a deployment or a send to make a claim true: a
gap read-back cannot close is reported for the person to decide. The repairs it allows are
formatting ones: a reply wrapped in a code fence is delivered as the bare JSON it holds, and the
model may make one bounded round that fixes the formatting of a file this turn's file tools
already wrote, or answers again as JSON; during that round every effect-capable tool except those
is refused (``ToolCallGuardrailController.restrict_calls``).

Off unless ``HERMES_COMPLETION_VERIFIER`` is set (docs/unattended-resumption.md). Request parsing
covers English imperatives that name a file (``create x.json``, ``save the report to r.md``) and
an explicit JSON reply (``reply in JSON``); anything it cannot read with confidence is left
unchecked, never failed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from agent.side_effect_evidence import (
    _FIRST_PERSON_RE,
    _HISTORICAL_CLAIM_RE,
    _SENTENCE_SPLIT_RE,
    _STATUS_DESCRIPTION_RE,
    _has_unnegated_verb,
    _strip_non_claim_spans,
    append_warning_once,
    evaluate_side_effect_evidence,
)
from agent.tool_dispatch_helpers import (
    _extract_file_mutation_targets,
    _extract_landed_file_mutation_paths,
)
from session_rules.turns import _is_ephemeral_scaffolding, _multimodal_text_summary, flatten_message_text
from tools.results import FILE_MUTATING_TOOL_NAMES, file_mutation_result_landed

__all__ = [
    "CORRECTED",
    "UNVERIFIED",
    "UNVERIFIED_SUMMARY_PREFIX",
    "VERIFIED",
    "claimed_writes",
    "enabled",
    "end_round",
    "gate",
    "json_verdict",
    "lift_round",
    "notice",
    "record_file_mutation_result",
    "requested_deliverables",
    "round_refusal",
    "settle_turn",
    "settle_turn_safely",
    "wants_json_reply",
]

logger = logging.getLogger(__name__)

VERIFIED = "verified"
CORRECTED = "corrected"
UNVERIFIED = "unverified"
UNVERIFIED_SUMMARY_PREFIX = "Completion not verified:"

NOT_WRITTEN = "not_written"
WRITE_FAILED = "write_failed"
INVALID_FORMAT = "invalid_format"
INVALID_REPLY_FORMAT = "invalid_reply_format"
CLAIM_WITHOUT_EVIDENCE = "claim_without_evidence"
UNSUPPORTED_CLAIM = "unsupported_claim"

# How a failed check can be repaired: by the verifier itself (``inline``) or by the model in the
# correction round (``round``). Anything else stands.
INLINE, ROUND = "inline", "round"

# What the host knows about one path at the end of the turn. ``removed`` is a file the file tools
# wrote this turn that a later step deleted: the write was recorded, read-back finds nothing.
_WRITTEN, _FAILED, _MISSING, _REMOVED, _UNCHANGED, _UNKNOWN = (
    "written", "failed", "missing", "removed", "unchanged", "unknown",
)
_MTIME_SLACK_S = 2.0
_MAX_READBACK_BYTES = 4 * 1024 * 1024

# --- file names in prose ------------------------------------------------------------------

_EXTENSIONS = frozenset("""
    txt text md markdown mdx rst adoc log json jsonl ndjson yaml yml toml ini cfg conf env
    properties csv tsv xml html htm xhtml css scss sass less js mjs cjs jsx ts tsx mts py pyi
    ipynb rb go rs java kt kts swift c h cpp hpp cc hh cs fs php sh bash zsh fish ps1 psd1 bat
    cmd sql lua dart ex exs erl hs clj jl nim zig proto thrift graphql gql tf tfvars hcl pem crt
    cer key pub p12 pfx pdf doc docx xls xlsx ppt pptx odt ods odp rtf epub mobi png jpg jpeg gif
    bmp svg webp avif tif tiff ico heic zip gz tgz bz2 xz zst 7z rar tar jar war whl deb rpm msi
    dmg iso db sqlite sqlite3 dump bak orig tmp swp lock
""".split())
_DOTFILES = frozenset("""
    .env .env.local .env.example .env.production .env.development .envrc .gitignore
    .gitattributes .gitmodules .gitkeep .mailmap .dockerignore .editorconfig .eslintrc
    .prettierrc .babelrc .npmrc .nvmrc .flake8 .pylintrc .coveragerc .clang-format .clang-tidy
    .python-version .tool-versions .bashrc .zshrc .profile .bash_profile .bash_aliases .ignore
    .cursorignore .prettierignore .eslintignore .htaccess .nojekyll .ds_store
""".split())
# Product names that end in a file extension.
_NOT_PATHS = frozenset({
    "node.js", "vue.js", "next.js", "react.js", "d3.js", "three.js", "express.js", "ember.js",
    "backbone.js",
})
_PATH_RE = re.compile(
    r"(?<![\w./\\@:+])(?:"
    r"(?:~/|\./|\.\./|/)?[\w.()/()-]*[A-Za-z0-9_(][\w.()/()-]*\.[A-Za-z][A-Za-z0-9]{0,7}"
    r"|(?:~/|\./|\.\./|/)[\w.-]+(?:/[\w.-]+)+"  # no extension: only an anchored path is surely a file
    r")(?![\w-])"
)
_DOTFILE_RE = re.compile(r"(?<![\w./\\@:+])\.[A-Za-z0-9_.-]+(?![\w-])")
_ANCHORED_RE = re.compile(r"(?:~/|\./|\.\./|/)[\w.-]+(?:/[\w.-]+)+")
_QUOTED_RE = re.compile(r"`[^`\n]+`|\"[^\"\n]+\"|'[^'\n]+'|“[^”\n]+”|‘[^’\n]+’")
_WORD_RE = re.compile(r"[A-Za-z0-9_@][\w'-]*")
_CLAUSE_SPLIT_RE = re.compile(
    r"[;:,]|\b(?:and|then|also|plus|instead|rather)\b|&", re.IGNORECASE,
)
_CONDITIONAL_RE = re.compile(r"^\s*(?:if|unless)\b|\bin case\b", re.IGNORECASE)
# Words a quoted file name with spaces cannot contain: those make the quote a sentence, not a name.
_NOT_NAME_WORDS = frozenset("""
    create write save generate add produce overwrite export dump please and or the to a an file
    named called for from with of in that this is it
""".split())

# --- the request: an English imperative that names a file to write ------------------------

_CREATE_VERBS = frozenset({"create", "write", "save", "generate", "add", "produce", "overwrite", "export", "dump"})
# Words that may stand between the start of a clause and its creation verb ("could you please
# create x"). Anything else there ("the script writes x") is a statement, not a request.
_REQUEST_WORDS = frozenset("""
    please pls plz kindly can could would will may might shall should must you u i we need want
    like ask love help me let lets let's us go ahead and be make sure remember try just hermes bot
    assistant hey hi hello ok okay sure thanks thank now then next first second third fourth fifth
    finally lastly additionally afterwards after that also again do does to a an the new file
    files named called i'd we'd don't forget never
""".split())
# Words between the verb and a path that make the path an input rather than the file to write
# ("a script that cleans x.csv", "a test for y.py"); "to" is decided by what follows it.
_BLOCKERS = frozenset("""
    that which who whom whose where for from of with without by using about regarding covering
    describing so if when while before after until unless than like unlike per via including
    excluding versus vs because since instead rather against between among throughout across over
    under upon onto off out
""".split())
_DETERMINERS = frozenset("""
    the a an this that these those it them all my your our their his her its some each every both
    one everything anything
""".split())
_LIST_WORDS = frozenset({
    "and", "also", "plus", "the", "a", "an", "another", "file", "files", "named", "called", "as", "well", "new",
    "following",
})
# A file name directly follows one of these ("to x.md", "the x.md"). Any other word before it
# ("to report v2.md") is read as part of an unquoted name with spaces, which cannot be resolved.
_BEFORE_PATH = _DETERMINERS | _LIST_WORDS | {"to", "into", "in", "at", "on"}
_FORGET_RE = re.compile(r"\b(?:don'?t|do not|never)\s+forget\s+to\s+")
_HEDGE_RE = re.compile(
    r"\b(?:not|never|avoid|without|cannot|can't|won't|don't|doesn't|didn't|isn't|aren't|wasn't|"
    r"weren't|no\s+need|optional\w*|maybe|perhaps|possibly|if|when|whenever|unless|"
    r"otherwise|or)\b|\bin case\b|\bfeel free\b"
    r"|^(?:did|do|does|have|has|had|was|were|is|are|should|shall|must|can|could|would|will)\s+"
    r"(?:i|we|they|he|she|it|this|that|there|anyone|anybody|someone|somebody)\b"
)

# --- the answer: a completed file write ---------------------------------------------------

_CLAIM_VERBS = (
    "created", "wrote", "written", "saved", "generated", "added", "overwrote", "exported",
    "dumped", "produced", "updated", "modified", "edited", "patched", "rewrote",
)
_CLAIM_CLAUSE_SPLIT_RE = re.compile(
    r"[;:,]|(?:,\s*)?\b(?:and(?:\s+then)?|but|however|yet|though|although)\b\s*", re.IGNORECASE,
)

# --- the request: an explicit JSON reply --------------------------------------------------

_JSON_REPLY_RE = re.compile(
    r"\b(?:reply|respond|answer|output|return|give|send)\b[^.\n]{0,60}?\b(?:in|as|using)\s+"
    r"(?:(?:valid|pure|raw|strict|proper|clean)\s+)?(?:a\s+|an\s+)?json\b"
    r"|\b(?:respond|reply|answer)\s+(?:with|using)\s+(?:(?:valid|pure|raw)\s+)?(?:a\s+|an\s+)?json\b"
    r"|\b(?:json\s+only|only\s+(?:the\s+)?json|json\s+output|json\s+response)\b"
    r"|\b(?:response|reply|answer|output)\b[^.\n]{0,40}?\b(?:must|should|has\s+to|needs?\s+to)\s+"
    r"be\s+(?:valid\s+|pure\s+)?json\b",
    re.IGNORECASE,
)
# The same words in a sentence about a file, code or another format do not describe the reply.
_NOT_ABOUT_THE_REPLY_RE = re.compile(
    r"\.json\b|\b(?:yaml|yml|xml|csv|tsv|markdown|html|toml|sql|python|javascript|typescript|"
    r"table|code|script|function|api|endpoint|method|class|query|database|server|payload|header|"
    r"serializ\w*|encod\w*|decod\w*|pars\w*|schema)\b",
    re.IGNORECASE,
)
_FENCED_RE = re.compile(r"```[a-zA-Z]*[ \t]*\r?\n(.*?)\r?\n?[ \t]*```", re.DOTALL)
_REPORTING_RE = re.compile(
    r"\b(?:inspect(?:ed|ion)|verif(?:y|ied|ication)|confirm(?:ed|ation)|readback|observed|found|"
    r"logs?\s+(?:show|shows|showed))\b"
)

# --- the correction round -----------------------------------------------------------------

_ROUND_READS = frozenset({"read_file", "search_files", "session_search"})
_ROUND_FORMATTERS = frozenset({"write_file", "patch"})
# The operations a V4A patch names: only an update of a file this turn wrote is a formatting fix.
_V4A_OPERATION_RE = re.compile(r"^\*\*\*\s*(Update|Add|Delete|Move)\s+File:", re.MULTILINE)


def enabled() -> bool:
    """``HERMES_COMPLETION_VERIFIER`` opts a deployment in; the default is off."""
    switch = os.getenv("HERMES_COMPLETION_VERIFIER")  # health: allow HX002 -- operator rollout switch for this opt-in verifier, read like HERMES_UNATTENDED_RESUME in agent/model_wait.py and documented in docs/unattended-resumption.md.
    return (switch or "").strip().lower() in {"1", "true", "yes", "on"}


def _is_path(token: str) -> bool:
    name = token.rsplit("/", 1)[-1].lower()
    if name.startswith("."):
        return name in _DOTFILES
    if "." in name:
        return name not in _NOT_PATHS and name.rsplit(".", 1)[-1] in _EXTENSIONS
    return bool(_ANCHORED_RE.fullmatch(token))


def _is_quoted_name(inner: str) -> bool:
    """A quoted span with spaces is a file name only when every word but the last could be one."""
    words = inner.split()
    return len(words) > 1 and _is_path(inner) and not any(word.lower() in _NOT_NAME_WORDS for word in words[:-1])


def _mask_quoted_paths(text: str) -> tuple[str, dict[int, str]]:
    """Blank out quoted file names that contain spaces; they come back by the offset of their first character."""
    quoted: dict[int, str] = {}
    for match in reversed(list(_QUOTED_RE.finditer(text))):
        raw = match.group(0)[1:-1]
        inner = raw.strip()
        if _is_quoted_name(inner):
            quoted[match.start(0) + 1 + len(raw) - len(raw.lstrip())] = inner
            text = text[:match.start(0)] + " " * len(match.group(0)) + text[match.end(0):]
    return text, quoted


def _sentences(text: str) -> list[tuple[int, str]]:
    """``(offset, sentence)`` pairs."""
    out, start = [], 0
    for match in _SENTENCE_SPLIT_RE.finditer(text):
        if match.start() > start:
            out.append((start, text[start:match.start()]))
        start = match.end()
    if start < len(text):
        out.append((start, text[start:]))
    return out


def _clauses(sentence: str, base: int) -> list[tuple[int, str]]:
    """``(offset, clause)``: one sentence split at coordinating separators; offsets are absolute."""
    out, start = [], 0
    for match in _CLAUSE_SPLIT_RE.finditer(sentence):
        if match.start() > start:
            out.append((base + start, sentence[start:match.start()]))
        start = match.end()
    if start < len(sentence):
        out.append((base + start, sentence[start:]))
    return out


def _names_in(clause: str) -> list[tuple[int, int, str]]:
    """``(start, end, path)`` for every file name the clause spells, in order."""
    return sorted(
        [(m.start(), m.end(), m.group(0)) for m in _PATH_RE.finditer(clause) if _is_path(m.group(0))]
        + [(m.start(), m.end(), m.group(0)) for m in _DOTFILE_RE.finditer(clause) if _is_path(m.group(0))]
    )


def _clause_paths(clause: str, quoted: Mapping[int, str], offset: int) -> list[tuple[int, int, str]]:
    """``(start, end, path)`` for every file the clause names, in order."""
    found = _names_in(clause)
    for start, path in quoted.items():
        if offset <= start < offset + len(clause):
            found.append((start - offset, start - offset + len(path), path))
    return sorted(found)


def _words(clause: str) -> list[tuple[int, int, str]]:
    return [(m.start(), m.end(), m.group(0).lower()) for m in _WORD_RE.finditer(clause)]


def _in_a_path(start: int, end: int, paths: list[tuple[int, int, str]]) -> bool:
    return any(start < pe and end > ps for ps, pe, _path in paths)


def _hedged(clause: str) -> bool:
    """Negated, conditional, alternative or asked about: not an instruction to write the file now."""
    return bool(_HEDGE_RE.search(_FORGET_RE.sub(" ", clause.strip().lower())))


def _request_verb(clause: str, words: list[tuple[int, int, str]]) -> int | None:
    """The creation verb of a clause that opens as a request, as an index into ``words``."""
    index = next((i for i, (_s, _e, word) in enumerate(words) if word in _CREATE_VERBS), None)
    if index is None or not all(word.lstrip("@") in _REQUEST_WORDS or word.isdigit()
                                for _s, _e, word in words[:index]):
        return None
    return None if _hedged(clause) else index


def _is_reference(segment: list[str]) -> bool:
    """Whether the words between the previous file (or the verb) and a path make it an input."""
    if segment:
        last = segment[-1]
        if last not in _BEFORE_PATH or (last.endswith("ing") and last not in _LIST_WORDS):
            return True
    if any(word in _BLOCKERS for word in segment):
        return True
    # "to" introduces the file ("save it to x.md", "to the file x.md") or a purpose ("to clean x.csv").
    return any(word == "to" and following is not None and following not in _DETERMINERS
               for word, following in zip(segment, segment[1:] + [None]))


def _direct_object(words: list[tuple[int, int, str]], verb: int,
                   paths: list[tuple[int, int, str]]) -> list[str]:
    """The first file after the verb that is what the verb writes, not one it works on."""
    anchor = words[verb][1]
    for start, _end, path in paths:
        if start < anchor:
            continue
        segment = [word for s, e, word in words if anchor <= s and e <= start and not _in_a_path(s, e, paths)]
        if not _is_reference(segment):
            return [path]
        anchor = start
    return []


def _continuation(words: list[tuple[int, int, str]], paths: list[tuple[int, int, str]]) -> list[str]:
    """The file a verb-less clause adds to the request before it ("and a config.json with port 8080")."""
    if not paths or not all(word in _LIST_WORDS for start, _e, word in words if start < paths[0][0]):
        return []
    return [paths[0][2]]


def requested_deliverables(text: str) -> list[str]:
    """Paths an English imperative in ``text`` asks to have written, in order and without repeats."""
    masked, quoted = _mask_quoted_paths(text)
    found: list[str] = []
    for base, sentence in _sentences(masked):
        inherit, conditional = False, False
        for offset, clause in _clauses(sentence, base):
            words = _words(clause)
            paths = _clause_paths(clause, quoted, offset)
            if _CONDITIONAL_RE.search(clause) and not any(word in _CREATE_VERBS for _s, _e, word in words):
                # "If the build fails, create error.log": the next clause is contingent.
                inherit, conditional = False, True
                continue
            verb = None if conditional else _request_verb(clause, words)
            if verb is not None:
                inherit = True
                found += _direct_object(words, verb, paths)
            elif inherit and not _hedged(clause):
                added = _continuation(words, paths)
                found += added
                inherit = bool(added)
            else:
                inherit = False
    return list(dict.fromkeys(found))


def _affirmed_writes(clause: str) -> tuple[list[str], bool]:
    """``(verbs, passive)`` for a clause that affirms a completed file write this turn."""
    low = clause.lower().replace("\u2019", "'").replace("\u2018", "'")
    verbs = [verb for verb in _CLAIM_VERBS if _has_unnegated_verb(low, verb)]
    if not verbs or _HISTORICAL_CLAIM_RE.search(low):
        return [], False
    first_person = bool(_FIRST_PERSON_RE.search(low))
    if _STATUS_DESCRIPTION_RE.search(low) and not first_person:
        return [], False
    leads = any(re.match(rf"(?:\|\s*)?(?:successfully\s+)?{verb}\b", low) for verb in verbs)
    passive = any(re.search(rf"\b(?:was|were|has been|have been)\s+{verb}\b", low) for verb in verbs)
    # A bare passive beside a reporting verb describes what was found ("the log shows x was updated").
    claimed = (first_person or leads or "successfully" in low or "completed" in low
               or (passive and not _REPORTING_RE.search(low)))
    return (verbs, passive) if claimed else ([], False)


def _written_names(clause: str, verbs: list[str], passive: bool) -> list[str]:
    """The files a clause names from its first affirmed verb on that read as what was written: inputs
    ("to read config.json") and unquoted names with spaces ("report v2.md") are left out."""
    words = _words(clause)
    names = _names_in(clause)
    low = clause.lower()
    verb = min((m for verb in verbs for m in re.finditer(rf"\b{verb}\b", low)), key=lambda m: m.start())
    out, anchor = [], verb.end()
    for start, _end, path in names:
        if start < anchor:
            continue
        segment = [word for s, e, word in words if anchor <= s and e <= start and not _in_a_path(s, e, names)]
        if not _is_reference(segment):
            out.append(path)
        anchor = start
    if not out and passive:
        out = [path for start, _end, path in names if start < verb.start()][:1]  # "config.json was updated"
    return out


def _is_name_list(clause: str) -> bool:
    """A clause made only of file names and list words ("a.md, b.md")."""
    names = _names_in(clause)
    return bool(names) and all(
        _in_a_path(m.start(), m.end(), names) or m.group(0).lower() in _LIST_WORDS
        for m in _WORD_RE.finditer(clause)
    )


def claimed_writes(answer: str) -> list[str]:
    """Paths the answer affirmatively says were written, in order and without repeats."""
    text = _strip_non_claim_spans(answer)
    found: list[str] = []
    for sentence in _SENTENCE_SPLIT_RE.split(text):
        listing = False
        for clause in _CLAIM_CLAUSE_SPLIT_RE.split(sentence.strip()):
            clause = clause.strip()
            verbs, passive = _affirmed_writes(clause)
            if verbs:
                listing = True
                found += _written_names(clause, verbs, passive)[:1]
            elif listing and _is_name_list(clause):
                found += [path for _s, _e, path in _names_in(clause)]  # "I created: a.md, b.md"
            else:
                listing = False
    return list(dict.fromkeys(found))


def wants_json_reply(request: str) -> bool:
    """An English sentence of the request asks for the reply itself to be JSON. A sentence that
    names a JSON file, code or another format is not about the reply."""
    return any(
        _JSON_REPLY_RE.search(sentence) and not _NOT_ABOUT_THE_REPLY_RE.search(sentence)
        for _offset, sentence in _sentences(request)
    )


# The one construction site that ends a skill scaffold (agent.skill_commands.append_user_instruction):
# everything before it is reference material the run loaded, not what the person asked for.
_INSTRUCTION_MARKER = "The user has provided the following instruction alongside the skill invocation: "
_CRON_HINT_PREFIX = "[IMPORTANT: You are running as a scheduled cron job. "
_RUN_TIME_PREFIX = "[CURRENT RUN TIME: "
_RUN_CONTEXT_RE = re.compile(r"(?ms)^## Run Context\b.*?(?=^## |\Z)")


def _user_authored(text: str) -> str:
    """What the person asked for, as opposed to what the run wrapped around it: the part after a
    skill scaffold's instruction marker, without the cron hint and run-time line, the data blocks
    a fire injects (they are fenced) and any ``## Run Context`` section."""
    if _INSTRUCTION_MARKER in text:
        text = text.rpartition(_INSTRUCTION_MARKER)[2]
    for prefix in (_CRON_HINT_PREFIX, _RUN_TIME_PREFIX):
        if text.startswith(prefix) and "]\n" in text:
            text = text.split("]\n", 1)[1].lstrip("\n")
    return _RUN_CONTEXT_RE.sub("", _FENCED_RE.sub("", text))


def _bare_json(answer: str) -> str | None:
    """The JSON inside the answer's one code fence, when there is nothing else to choose."""
    fenced = _FENCED_RE.findall(answer)
    if len(fenced) != 1:
        return None
    inner = fenced[0].strip()
    return inner if json_verdict(inner)[0] else None


def _reply_check(answer: str) -> _Check:
    """The reply's own format against the request's explicit JSON contract."""
    if json_verdict(answer.strip())[0]:
        return _Check("reply_format", "JSON", True)
    bare = _bare_json(answer)
    if bare is not None:
        return _Check("reply_format", "JSON", False, INVALID_REPLY_FORMAT, repair=INLINE, fixed=bare)
    return _Check("reply_format", "JSON", False, INVALID_REPLY_FORMAT, json_verdict(answer.strip())[1], repair=ROUND)


# --- evidence -----------------------------------------------------------------------------


def _host_path(raw: str, task_id: str) -> str | None:
    """Absolute, case-folded path on this host's filesystem, or ``None`` when ``raw`` names a file
    the host cannot read back (a hosted sandbox, an SSH, device or container backend)."""
    from tools.context import host_feature_enabled

    if not host_feature_enabled("file_mutation_bookkeeping"):
        return None
    try:
        from terminal_backends.workspace_paths import _resolve_path_for_task

        resolved = _resolve_path_for_task(str(raw), task_id)
    except Exception:  # a path this host cannot anchor is not read back; the turn goes on
        logger.debug("completion verifier could not resolve %s", raw, exc_info=True)
        return None
    return os.path.normcase(os.path.normpath(str(resolved))) if isinstance(resolved, Path) else None


def _string_end(text: str, start: int) -> int:
    index = start + 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
        elif text[index] == '"':
            return index + 1
        else:
            index += 1
    return index


def _drop_comments(text: str) -> str:
    out, index = [], 0
    while index < len(text):
        char = text[index]
        if char == '"':
            end = _string_end(text, index)
            out.append(text[index:end])
            index = end
        elif text.startswith("//", index):
            end = text.find("\n", index)
            index = len(text) if end < 0 else end
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            out.append(" ")
            index = len(text) if end < 0 else end + 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


def _drop_trailing_commas(text: str) -> str:
    out, index = [], 0
    while index < len(text):
        char = text[index]
        if char == '"':
            end = _string_end(text, index)
            out.append(text[index:end])
            index = end
            continue
        if char == ",":
            following = index + 1
            while following < len(text) and text[following] in " \t\r\n":
                following += 1
            if following < len(text) and text[following] in "}]":
                index += 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


def json_verdict(text: str) -> tuple[bool, str]:
    """``(valid, why not)`` for a file that should hold JSON. Comments and trailing commas count as
    formatting (editors accept them), so only text that parses neither way fails."""
    text = text.lstrip("\ufeff")  # a byte-order mark is encoding, not content
    try:
        json.loads(text)
    except ValueError as exc:
        try:
            json.loads(_drop_trailing_commas(_drop_comments(text)))
        except ValueError:
            return False, str(exc)
    return True, ""


@dataclass(frozen=True)
class _Check:
    kind: str  # deliverable | format | claim | side_effect | reply_format
    target: str
    ok: bool
    reason: str = ""
    detail: str = ""
    state: str = ""
    repair: str = ""  # inline | round
    fixed: str = ""  # an inline repair's corrected text

    @property
    def correctable(self) -> bool:
        return bool(self.repair)


def _file_mutation_identity(path: str, task_id: str | None) -> str:
    """One key per on-disk target, matching the file tools' resolved path."""
    try:
        from terminal_backends.workspace_paths import _resolve_path_for_task

        resolved = str(_resolve_path_for_task(path, task_id or "default"))
    except Exception:  # health: allow BLE001 -- an unresolvable target falls back to the absolute path
        resolved = os.path.abspath(os.path.expanduser(path))
    return os.path.normcase(os.path.normpath(resolved))


def _file_stat_signature(identity: str) -> tuple[int, int] | None:
    """``(mtime_ns, size)`` of the target, ``None`` when it does not exist (or cannot be read)."""
    try:
        st = os.stat(identity)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _extract_error_preview(result: Any, max_len: int = 180) -> str:
    """One-line error summary of a tool result for the completion verdict."""
    text = _multimodal_text_summary(result) if result is not None else ""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            if isinstance(data, dict) and isinstance(data.get("error"), str):
                text = data["error"]
        except Exception:  # health: allow BLE001,S110 -- non-JSON result text is kept verbatim
            pass
    text = " ".join(text.split())
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def _file_mutations_still_failed(failed: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Drop entries whose target changed on disk since the failed call.

    The recorder only sees write_file/patch receipts; a terminal redirect or an
    execute_code write leaves none. Re-checking the stat signature at turn end keeps
    the verdict from naming a file that was in fact modified later this turn. Entries
    without a snapshot (hand-built dicts) are kept as-is.
    """
    return {
        path: info for path, info in failed.items()
        if "stat" not in info or _file_stat_signature(info["identity"]) == info["stat"]
    }


def record_file_mutation_result(
    agent: Any, tool_name: str, args: dict[str, Any], result: Any, is_error: bool,
    *, task_id: str | None = None,
) -> None:
    """Record a failed ``write_file`` / ``patch`` for the turn's completion verdict.

    Upstream removed the failed-edit ledger together with the reply footer; this opt-in
    verifier still reports a failed write and its error, so it keeps its own per-turn
    record. A later success clears any earlier failure for the same on-disk target.
    """
    if not enabled() or tool_name not in FILE_MUTATING_TOOL_NAMES:
        return
    from tools.context import host_feature_enabled

    if not host_feature_enabled("file_mutation_bookkeeping"):
        return
    targets = _extract_file_mutation_targets(tool_name, args)
    if not targets:
        return
    turn_id = getattr(agent, "_current_turn_id", "") or ""
    state = getattr(agent, "_turn_failed_file_mutations", None)
    if not isinstance(state, dict) or getattr(agent, "_turn_failed_file_mutations_turn", None) != turn_id:
        state = {}
        try:
            agent._turn_failed_file_mutations = state
            agent._turn_failed_file_mutations_turn = turn_id
        except Exception:  # health: allow BLE001 -- a read-only agent stub keeps the turn's verdict unchanged
            return
    landed = file_mutation_result_landed(tool_name, result)
    if is_error and not landed:
        preview = _extract_error_preview(result)
        for path in targets:
            identity = _file_mutation_identity(path, task_id)
            state.setdefault(path, {
                "tool": tool_name, "error_preview": preview,
                "identity": identity, "stat": _file_stat_signature(identity),
            })
        return
    landed_paths = _extract_landed_file_mutation_paths(tool_name, args, result) if landed else []
    cleared = {_file_mutation_identity(p, task_id) for p in (landed_paths if landed else targets)}
    for path, info in list(state.items()):
        if info.get("identity", _file_mutation_identity(path, task_id)) in cleared:
            state.pop(path, None)


class _Evidence:
    """What this turn did to files, from the host's own records and from read-back. It never writes."""

    def __init__(self, agent: Any, task_id: str | None) -> None:
        self.task_id = task_id or "default"
        started = getattr(agent, "_current_turn_timestamp", None)
        self.started = float(started) if isinstance(started, (int, float)) and not isinstance(started, bool) else 0.0
        self.landed = {host for raw in (getattr(agent, "_turn_file_mutation_paths", None) or ())
                       if (host := _host_path(raw, self.task_id))}
        failed = getattr(agent, "_turn_failed_file_mutations", None) or {}
        recorded_turn = getattr(agent, "_turn_failed_file_mutations_turn", None)
        if recorded_turn is not None and recorded_turn != (getattr(agent, "_current_turn_id", "") or ""):
            failed = {}
        if failed:
            failed = _file_mutations_still_failed(failed)
        self.failed = {host: str(info.get("error_preview") or "") for host, info in
                       ((_host_path(path, self.task_id), info) for path, info in failed.items()) if host}

    def state(self, path: str) -> tuple[str, str]:
        """``(state, error preview)`` for a path: written this turn, a write that failed, a file a
        later step removed, or neither."""
        host = _host_path(path, self.task_id)
        if host is None:
            return _UNKNOWN, ""
        if host in self.failed and host not in self.landed:
            return _FAILED, self.failed[host]
        try:
            os.stat(host)
        except OSError:
            # A recorded write is not a delivered file: a later step of the turn may have removed it.
            return (_REMOVED if host in self.landed else _MISSING), ""
        if host in self.landed:
            return _WRITTEN, ""
        modified = os.stat(host).st_mtime
        if self.started and modified >= self.started - _MTIME_SLACK_S:
            return _WRITTEN, ""
        return _UNCHANGED, ""

    def written_by_tool(self, path: str) -> bool:
        """The file tools recorded a landed write to this path: the round may rewrite it."""
        return _host_path(path, self.task_id) in self.landed

    def json_state(self, path: str) -> tuple[bool | None, str]:
        """``(valid, why not)`` by read-back; ``(None, "")`` when the file cannot be judged here."""
        host = _host_path(path, self.task_id)
        if host is None:
            return None, ""
        try:
            info = os.stat(host)
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_READBACK_BYTES:
                return None, ""
            with open(host, "rb") as handle:
                data = handle.read(_MAX_READBACK_BYTES + 1)
        except OSError:
            return None, ""
        if len(data) > _MAX_READBACK_BYTES:
            return None, ""
        if b"\0" in data:
            return False, "it is a binary file"
        try:
            return json_verdict(data.decode("utf-8-sig"))
        except UnicodeDecodeError:
            return False, "it is not UTF-8 text"


def _written_check(kind: str, path: str, evidence: _Evidence) -> list[_Check]:
    state, preview = evidence.state(path)
    if state == _UNKNOWN:
        return []
    if state == _FAILED:
        return [_Check(kind, path, False, WRITE_FAILED, detail=preview, state=state)]
    if state in (_MISSING, _REMOVED, _UNCHANGED):
        return [_Check(kind, path, False, NOT_WRITTEN if kind == "deliverable" else CLAIM_WITHOUT_EVIDENCE, state=state)]
    return [_Check(kind, path, True, state=state)]


def _format_check(path: str, evidence: _Evidence) -> list[_Check]:
    valid, why = evidence.json_state(path)
    if valid is None:
        return []
    repair = ROUND if not valid and evidence.written_by_tool(path) else ""
    return [_Check("format", path, valid, INVALID_FORMAT if not valid else "", why, repair=repair)]


def _written_json_checks(kind: str, path: str, evidence: _Evidence) -> list[_Check]:
    """The write check, and for a ``.json`` file that is there to be judged, its format check."""
    written = _written_check(kind, path, evidence)
    if path.lower().endswith(".json") and (not written or written[0].ok):
        return written + _format_check(path, evidence)
    return written


def _run_checks(evidence: _Evidence, answer: str, view: list[Any], request: str, turn_id: str) -> list[_Check]:
    checks: list[_Check] = []
    request = _user_authored(request)
    requested = requested_deliverables(request)
    for path in requested:
        checks += _written_json_checks("deliverable", path, evidence)
    seen = {_host_path(path, evidence.task_id) for path in requested}
    for path in claimed_writes(answer):
        if _host_path(path, evidence.task_id) not in seen:
            checks += _written_json_checks("claim", path, evidence)
    if wants_json_reply(request):
        checks.append(_reply_check(answer))
    decision = evaluate_side_effect_evidence(view, answer, turn_id=turn_id)
    if decision.requires_evidence:
        checks.append(_Check("side_effect", ", ".join(decision.missing_evidence_for), False, UNSUPPORTED_CLAIM))
    return checks


# --- verdict ------------------------------------------------------------------------------

_NOT_WRITTEN_DETAIL = "`{target}` was requested, but {found}."
_NOT_WRITTEN_FOUND = {
    _MISSING: "no write was recorded in this turn and read-back found no file",
    _REMOVED: "a write was recorded in this turn, but read-back found no file: a later step removed it",
    _UNCHANGED: "it was not changed in this turn (no write recorded; read-back found an older file)",
}
_DETAILS = {
    WRITE_FAILED: "`{target}` was not changed: the write failed ({detail}).",
    INVALID_FORMAT: "`{target}` was written but is not valid JSON ({detail}).",
    INVALID_REPLY_FORMAT: "the request asks for a JSON reply, but the answer is not valid JSON ({detail})",
    CLAIM_WITHOUT_EVIDENCE: "the reply says `{target}` was written, but no write was recorded in this turn and read-back found no change.",
    UNSUPPORTED_CLAIM: "the reply claims an action with no tool result in this turn: {target}.",
}
# The same finding when the file tools did write the file and it is gone at read-back.
_REMOVED_CLAIM_DETAIL = "the reply says `{target}` was written, but read-back found no file: a later step removed it."
_LABELS = {
    NOT_WRITTEN: "`{target}` was not written",
    WRITE_FAILED: "the write to `{target}` failed",
    INVALID_FORMAT: "`{target}` is not valid JSON",
    INVALID_REPLY_FORMAT: "the reply is not valid JSON",
    CLAIM_WITHOUT_EVIDENCE: "no evidence for the claimed write to `{target}`",
    UNSUPPORTED_CLAIM: "no evidence for: {target}",
}


def _detail(check: Mapping[str, Any]) -> str:
    if check["reason"] == NOT_WRITTEN:
        return _NOT_WRITTEN_DETAIL.format(target=check["target"], found=_NOT_WRITTEN_FOUND.get(check["state"], "it was not written"))
    if check["reason"] == CLAIM_WITHOUT_EVIDENCE and check.get("state") == _REMOVED:
        return _REMOVED_CLAIM_DETAIL.format(target=check["target"])
    text = _DETAILS[check["reason"]].format(target=check["target"], detail=check["detail"])
    return text.replace(" ()", "").replace("(,", "(").strip()


def _failed(block: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [check for check in block["checks"] if check["status"] == "failed"]


def summary(block: Mapping[str, Any]) -> str:
    """One line naming what was not verified; cron and the gateway carry it as the turn's outcome."""
    labels = [_LABELS[check["reason"]].format(target=check["target"]) for check in _failed(block)]
    return f"{UNVERIFIED_SUMMARY_PREFIX} " + "; ".join(labels) + "."


# Bare absolute / home / Windows-drive paths in a footer line. Mirrors the gateway's
# extract_local_files detector so anything it WOULD auto-attach is backticked first (#35584).
_FOOTER_PATH_RE = re.compile(
    r"(?<![/:\w.`])(?:~/|/|[A-Za-z]:[/\\])(?:[\w.\-]+[/\\])*[\w.\-]+\.[\w]+",
)


def _neutralize_footer_paths(text: str) -> str:
    """Backtick bare file paths so the gateway's ``extract_local_files`` never auto-attaches them."""
    if not text:
        return text
    return _FOOTER_PATH_RE.sub(lambda m: f"`{m.group(0)}`", text)


def notice(block: Mapping[str, Any]) -> str:
    """The user-facing notice appended to a reply whose task did not verify."""
    lines = ["⚠️ Completion not verified, so this turn is recorded as not completed:"]
    lines += [f"- {_detail(check)}" for check in _failed(block)[:6]]
    lines.append("Hermes does not repeat a write, a send or a deployment on its own to prove a claim. "
                 "Check these items, then say what to do next.")
    return _neutralize_footer_paths("\n".join(lines))


def _as_block(check: _Check) -> dict[str, Any]:
    failed = {} if check.ok else {"state": check.state, "detail": check.detail}
    return {"kind": check.kind, "target": check.target, "status": "passed" if check.ok else "failed",
            "reason": check.reason, **failed}


@dataclass
class _State:
    """One turn's verification: findings that stand whatever the model says next, repairs the
    round may still make or the verifier makes itself, and the checks that passed."""

    sticky: list[_Check] = field(default_factory=list)
    open: list[_Check] = field(default_factory=list)
    inline: list[_Check] = field(default_factory=list)
    passed: list[_Check] = field(default_factory=list)
    round: bool = False


_REPAIRED_REPLY = {
    "kind": "reply_format", "target": "JSON", "status": "passed", "reason": INVALID_REPLY_FORMAT,
    "detail": "delivered as bare JSON: it was wrapped in a code fence",
}


def _resolve(state: _State, evidence: _Evidence) -> dict[str, Any] | None:
    """The verdict: findings that stand, repairs re-checked against the file now, and the passes."""
    checks = list(state.sticky)
    for check in state.open:
        repaired = evidence.json_state(check.target)[0] is True if check.kind == "format" else False
        checks.append(replace(check, ok=True, detail="") if repaired else check)
    checks += state.passed
    inline = state.inline
    if not checks and not inline:
        return None
    failed = [check for check in checks if not check.ok]
    corrected = state.round or bool(inline)
    block: dict[str, Any] = {
        "status": UNVERIFIED if failed else CORRECTED if corrected else VERIFIED,
        "rounds": int(state.round),
        "checks": ([dict(_REPAIRED_REPLY)] if inline else []) + [_as_block(check) for check in checks],
    }
    if failed:
        block["summary"] = summary(block)
    elif inline:
        block["reply_fix"] = inline[0].fixed  # settle_turn moves it to the reply
    return block


def _out_of_scope(agent: Any) -> bool:
    """Children, background forks, held-transform turns and kanban workers answer to another owner."""
    return bool(
        getattr(agent, "is_subagent", False) or getattr(agent, "_persist_disabled", False)
        or getattr(agent, "_hold_stream", False) or getattr(agent, "_turn_origin", None)
        or os.environ.get("HERMES_KANBAN_TASK")
    )


def _standing(earlier: list[_Check], now: list[_Check]) -> list[_Check]:
    """The findings that stand whatever the model says next: this pass's, then the earlier ones a
    rephrased answer no longer re-derives (a write it claimed once was claimed for the turn)."""
    seen = {(check.kind, check.target, check.reason) for check in now}
    return now + [check for check in earlier if (check.kind, check.target, check.reason) not in seen]


def _nudge(checks: list[_Check]) -> str:
    def scope(check: _Check) -> str:
        if check.repair == ROUND:
            return "answer again as bare JSON" if check.kind == "reply_format" else "correct it now"
        return "it cannot be changed in this check"

    items = [f"- {_detail(_as_block(check))}; {scope(check)}." for check in checks]
    return "\n".join(["[System: Completion check before this turn ends.", *items]) + (
        "\n\nYou may read files back (read_file, search_files) and correct the formatting of a file "
        "this turn already wrote (write_file or patch on that same path). Nothing else runs in this "
        "check: no commands, sends, deployments, delegations or new files, and a finished action is "
        "never repeated to prove it. Correct what you can within these limits, then give your final "
        "answer. For anything else, state exactly what is done, what is not, and what you need from "
        "the user.]"
    )


def _log(agent: Any, state: _State, block: dict[str, Any] | None) -> None:
    if block is None:
        return
    failed = len(_failed(block))
    logger.log(logging.WARNING if failed else logging.INFO,
               "Completion verification turn=%s status=%s failed=%d passed=%d round=%s",
               getattr(agent, "_current_turn_id", ""), block["status"], failed,
               len(block["checks"]) - failed, state.round)


def lift_round(agent: Any) -> None:
    """Lift the correction round's restrictions when one is open. The stop gates call this each time
    the model answers: a round only spans the model's continuation."""
    if getattr(agent, "_completion_verify_round", False):
        end_round(agent)


def gate(agent: Any, *, answer: str, messages: list[Any], request: Any, task_id: str | None,
         turn_id: str | None = None) -> str | None:
    """Judge ``answer`` before it ends the turn: the nudge that opens the one correction round, or
    ``None`` when the answer may stand (its verdict is then stored for ``settle``)."""
    if turn_id is None:
        turn_id = getattr(agent, "_current_turn_id", "") or ""
    guardrails = getattr(agent, "_tool_guardrails", None)
    if guardrails is not None:
        guardrails.restrict_calls(None)
    agent._completion_verify_round = False  # the model answered: this pass is not the round
    if not enabled() or not isinstance(answer, str) or not answer.strip():
        return None
    if _out_of_scope(agent) or getattr(agent, "_interrupt_requested", False):
        return None
    evidence = _Evidence(agent, task_id)
    view = [message for message in messages or [] if not _is_ephemeral_scaffolding(message)]
    checks = _run_checks(evidence, answer, view, flatten_message_text(request), turn_id)
    state: _State = getattr(agent, "_completion_verify_state", None) or _State()
    agent._completion_verify_state = state
    state.passed = [check for check in checks if check.ok]
    state.inline = [check for check in checks if not check.ok and check.repair == INLINE]
    failed = [check for check in checks if not check.ok and check.repair != INLINE]
    roundable = [check for check in failed if check.repair == ROUND] if not state.round else []
    if roundable:
        state.round = True
        state.sticky, state.open, state.inline = _standing(state.sticky, [c for c in failed if not c.repair]), roundable, []
        agent._completion_verify_round = True
        if guardrails is not None:
            guardrails.restrict_calls(lambda name, args: round_refusal(agent, name, args, task_id))
        logger.info("Completion verification turn=%s opens a formatting correction round for %s",
                    turn_id, ", ".join(check.target for check in roundable))
        return _nudge(failed)
    rederived = {(check.kind, check.target) for check in checks}
    state.open = [check for check in state.open if (check.kind, check.target) not in rederived]
    state.sticky = _standing(state.sticky, failed)
    block = _resolve(state, evidence)
    agent._completion_verdict = block
    _log(agent, state, block)
    return None


def end_round(agent: Any) -> None:
    """Lift the correction round's tool restrictions: the model's next text answer is not the round."""
    agent._completion_verify_round = False
    guardrails = getattr(agent, "_tool_guardrails", None)
    if guardrails is not None:
        guardrails.restrict_calls(None)


def round_refusal(agent: Any, tool_name: str, args: Mapping[str, Any] | None, task_id: str | None = None) -> str | None:
    """Why ``tool_name`` does not run in the correction round, or ``None`` when it may."""
    if tool_name in _ROUND_READS:
        return None
    if tool_name in _ROUND_FORMATTERS:
        task = task_id or "default"
        arguments: dict[str, Any] = dict(args) if isinstance(args, Mapping) else {}
        structural = sorted(set(_V4A_OPERATION_RE.findall(str(arguments.get("patch") or ""))) - {"Update"})
        if structural:
            # A delete, a rename or a new file is not a formatting correction, whatever path it names.
            verbs = " or ".join({"Delete": "delete", "Move": "rename", "Add": "add"}[op] for op in structural)
            return (f"{tool_name} did not run: the patch would {verbs} a file. The completion check only "
                    "corrects the formatting of files this turn already wrote; it removes, renames and "
                    "adds nothing. Report what is left instead.")
        targets = _extract_file_mutation_targets(tool_name, arguments)
        landed = {_host_path(raw, task) for raw in (getattr(agent, "_turn_file_mutation_paths", None) or ())}
        fresh = [target for target in targets if _host_path(target, task) not in landed]
        if targets and not fresh:
            return None
        reason = (f"`{fresh[0]}` was not written in this turn, so its formatting is not corrected here"
                  if fresh else "its target could not be read")
        return (f"{tool_name} did not run: {reason}. The completion check only corrects the formatting of "
                "files this turn already wrote; a new or repeated write needs the user's go-ahead. "
                "Report what is left instead.")
    return (f"{tool_name} did not run: the completion check only reads files back and corrects formatting. "
            "It never repeats a command, send, deployment or other action to prove a claim. If the task "
            "still needs this, tell the user exactly what is left and wait for their decision.")


def settle(agent: Any, task_id: str | None) -> dict[str, Any] | None:
    """The turn's verification block: the gate's verdict, or one built from a round that never ended."""
    end_round(agent)
    state: _State | None = getattr(agent, "_completion_verify_state", None)
    if state is None:
        return None
    block = getattr(agent, "_completion_verdict", None)
    if block is None:
        block = _resolve(state, _Evidence(agent, task_id))
        _log(agent, state, block)
    return block


def settle_turn_safely(agent: Any, *, final_response: Any, completed: bool, task_id: str | None,
                       applies: bool) -> tuple[Any, bool, dict[str, Any] | None]:
    """``settle_turn`` as a finalizer calls it: a verifier fault never costs the turn its answer."""
    try:
        return settle_turn(agent, final_response=final_response, completed=completed, task_id=task_id,
                           applies=applies)
    except Exception:
        logger.exception("Completion verification could not settle; the turn's own outcome stands")
        return final_response, completed, None


def settle_turn(agent: Any, *, final_response: Any, completed: bool, task_id: str | None,
                applies: bool) -> tuple[Any, bool, dict[str, Any] | None]:
    """Apply the verdict to the result the turn is about to return.

    ``applies`` is false for a turn that already failed or was interrupted: its own outcome stands.
    An unverified objective is not a completed turn, and the reply says so."""
    block = settle(agent, task_id)
    if block is None or not applies:
        return final_response, completed, None
    if block["status"] == UNVERIFIED:
        text = notice(block)
        final_response = append_warning_once(final_response, text) if final_response else text
        completed = False
    elif "reply_fix" in block:
        final_response = block.pop("reply_fix")  # delivery only: the stored row keeps the model's text
    return final_response, completed, block
