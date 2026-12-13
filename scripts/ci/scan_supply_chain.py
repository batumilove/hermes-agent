#!/usr/bin/env python3
"""Scan a PR's added lines for critical supply-chain indicators and unbounded PyPI deps.

Run by two steps of ``.github/workflows/repo-guards.yml`` on pull requests, with the PR's base
and head commits in ``_HERMES_PR_BASE_SHA`` and ``_HERMES_PR_HEAD_SHA``. Each subcommand appends ``found=true|false`` to
``$GITHUB_OUTPUT`` and, on a finding, writes the report that
``scripts/ci/review_status.py emit`` publishes:

    python3 scripts/ci/scan_supply_chain.py patterns            # $RUNNER_TEMP/supply-chain-findings.md
    python3 scripts/ci/scan_supply_chain.py dependency-bounds   # $RUNNER_TEMP/supply-chain-unbounded.txt

``patterns`` is a narrow, high-signal scanner: only critical indicators of supply chain attacks
(the litellm-style payloads). Low-signal heuristics were removed on purpose because they fired
on nearly every PR and trained reviewers to ignore the scanner; keep it ruthlessly narrow.
The CLI compares base...head. For a verified upstream import the workflow passes both trees
explicitly, so rename detection and added lines use the same comparison. An added line that the same diff also
removes from a file of the same name is a moved line and is not judged; see ``numbered_added_lines``.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

LOCKFILE_EXCLUDES = (":!uv.lock", ":!*.lock", ":!pnpm-lock.yaml", ":!yarn.lock")
MAX_MATCHES = 10


@dataclass(frozen=True)
class Indicator:
    heading: str
    explanation: str
    patterns: tuple[re.Pattern[str], ...]  # every pattern must match the added line


INDICATORS = (
    Indicator(
        "### 🚨 CRITICAL: base64 decode + exec/eval combo",
        "Base64-decoded strings passed directly to exec/eval — the signature of hidden "
        "credential-stealing payloads.",
        (re.compile(r"base64\.(b64decode|decodebytes|urlsafe_b64decode)", re.IGNORECASE),
         re.compile(r"exec\(|eval\(", re.IGNORECASE)),
    ),
    Indicator(
        "### 🚨 CRITICAL: subprocess with encoded/obfuscated command",
        "Subprocess calls whose command strings are base64- or hex-encoded are a strong "
        "indicator of payload execution.",
        (re.compile(r"subprocess\.(Popen|call|run)\s*\("),
         re.compile(r"base64|\\x[0-9a-f]{2}|chr\(", re.IGNORECASE)),
    ),
)

# A dep spec with ``>=`` and no ``,<`` ceiling (the pattern cannot match one); git+ URLs (commit
# SHAs) and comments never match.
# The workflow's ERE spelled the extras group ``\[[^\]]*\]``; in a POSIX bracket the backslash is
# literal, so that is one non-backslash character then ``]*``. Kept as is: an extras group matches
# only when it holds one character (``"a[b]>=2"``, not ``"pkg[extra]>=1"``).
UNBOUNDED_DEP = re.compile(r'"[a-zA-Z0-9_-]+(?:\[[^\\]\]*\])?>=[ 0-9.]+"')


def pr_diff(revisions: tuple[str, ...], *pathspec: str) -> str:
    """Read added and removed lines separately, even for renamed files."""
    result = subprocess.run(("git", "diff", "--no-renames", *revisions, "--", *pathspec), stdout=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, timeout=300, check=True)
    return result.stdout.decode("utf-8", "surrogateescape")


def pr_renames(revisions: tuple[str, ...], *pathspec: str) -> dict[str, str]:
    """Map ``old_path -> new_path`` for files git rename detection identifies in the PR."""
    result = subprocess.run(("git", "diff", "-M", "--name-status", "-z", *revisions, "--", *pathspec),
                            stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=300, check=True)
    tokens = result.stdout.decode("utf-8", "surrogateescape").split("\0")
    renames: dict[str, str] = {}
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not status:
            i += 1
        elif status.startswith(("R", "C")) and i + 2 < len(tokens):
            if status.startswith("R"):
                renames[tokens[i + 1]] = tokens[i + 2]
            i += 3
        else:
            i += 2
    return renames


def _diff_path(header: str) -> str:
    """Path from a ``diff --git a/<p> b/<p>`` header (both halves equal under ``--no-renames``)."""
    rest = header.removeprefix("diff --git ")
    if rest.startswith('"'):
        parts = rest.split('" "')
        if len(parts) == 2:
            raw = parts[1].rstrip('"').removeprefix("b/")
            return raw
    half = rest.split(" b/", 1)
    return half[1] if len(half) == 2 else rest


def numbered_added_lines(diff: str, renames: dict[str, str] | None = None) -> list[str]:
    """``grep -n '^+'`` over the diff, less the lines the PR only moved.

    The diff has no rename detection, so a moved file is all removed lines at its old path and all
    added lines at its new one. An added line is left out when the diff also removes a line with
    the same text from a file of the same name (or from an old path git ``-M`` identified as
    renamed to this file), once per removed line. A copy whose source keeps the line, a second
    copy of a moved file, and text taken from an unrelated file are still judged.
    """
    rename_map = renames or {}
    lines = diff.split("\n")
    keys, name = [], ""
    for line in lines:
        if line.startswith("diff --git "):
            path = _diff_path(line)
            target = rename_map.get(path, path)
            name = target.rsplit("/", 1)[-1].rstrip('"')
        keys.append((name, line[1:]))
    removed = Counter(key for key, line in zip(keys, lines) if line.startswith("-"))
    added = []
    for number, (key, line) in enumerate(zip(keys, lines), 1):
        if not line.startswith("+"):
            continue
        if removed[key]:
            removed[key] -= 1
        else:
            added.append(f"{number}:{line}")
    return added


def critical_findings(diff: str, renames: dict[str, str] | None = None) -> str:
    added = numbered_added_lines(diff, renames=renames)
    findings = ""
    for indicator in INDICATORS:
        hits = [line for line in added if all(p.search(line) for p in indicator.patterns)]
        if hits:
            matches = "\n".join(hits[:MAX_MATCHES])
            findings += (f"\n{indicator.heading}\n{indicator.explanation}\n\n**Matches:**\n"
                         f"```\n{matches}\n```\n")
    return findings


def unbounded_dependencies(diff: str) -> list[str]:
    added = [line for line in diff.split("\n") if line.startswith("+") and not line.startswith("+++")]
    return [match for line in added for match in UNBOUNDED_DEP.findall(line)]


def _set_found(found: bool) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
        fh.write(f"found={'true' if found else 'false'}\n")


def _write_report(name: str, text: str) -> None:
    Path(os.environ["RUNNER_TEMP"], name).write_text(text + "\n", encoding="utf-8",
                                                     errors="surrogateescape")


def _publish(name: str, report: str) -> None:
    _set_found(bool(report))
    if report:
        _write_report(name, report)


def scan_patterns(revisions: tuple[str, ...], *pathspec: str,
                  filter_diff: Callable[[str], str] | None = None) -> None:
    """Use the same revision range and file selection for both views of the diff."""
    diff = pr_diff(revisions, *pathspec)
    if filter_diff is not None:
        diff = filter_diff(diff)
    report = critical_findings(diff, renames=pr_renames(revisions, *pathspec))
    _publish("supply-chain-findings.md", report)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan a PR diff for supply-chain risks.")
    parser.add_argument("scan", choices=("patterns", "dependency-bounds"))
    args = parser.parse_args(argv)
    revisions = (f"{os.environ['_HERMES_PR_BASE_SHA']}...{os.environ['_HERMES_PR_HEAD_SHA']}",)
    if args.scan == "patterns":
        scan_patterns(revisions, ".", *LOCKFILE_EXCLUDES)
    else:
        report = "\n".join(unbounded_dependencies(pr_diff(revisions, "pyproject.toml")))
        _publish("supply-chain-unbounded.txt", report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
