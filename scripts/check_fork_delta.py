#!/usr/bin/env python3
"""Require every fork-to-upstream path delta to have an explicit owner."""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes_cli import fork_provenance

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / ".github" / "batumi-patches.yaml"
VALID_KINDS = {
    "cleanup",
    "compatibility",
    "core",
    "extension",
    "operations",
    "skill",
}
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class DeltaError(RuntimeError):
    """Raised when the manifest or repository relationship is invalid."""


@dataclass(frozen=True)
class PatchOwner:
    patch_id: str
    kind: str
    paths: tuple[str, ...]
    tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class UpstreamRelationship:
    base: str
    contributor_base: str
    mode: str
    official_tip: str | None = None


def _git(*args: str, cwd: Path = ROOT) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise DeltaError(detail[0] if detail else f"git {' '.join(args)} failed")
    return result.stdout.strip()


def _is_ancestor(ancestor: str, descendant: str, *, cwd: Path) -> bool:
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    detail = (result.stderr or result.stdout).strip().splitlines()
    raise DeltaError(
        detail[0]
        if detail
        else f"git merge-base --is-ancestor {ancestor} {descendant} failed"
    )


def _nonempty_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DeltaError(f"{field} must be a non-empty string")
    return value.strip()


def _repo_path(value: Any, field: str, *, root: Path | None = None) -> Path:
    relative = _nonempty_string(value, field)
    root = (ROOT if root is None else root).resolve()
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise DeltaError(f"{field} must stay inside the repository") from exc
    return candidate


def load_manifest(path: Path, *, root: Path | None = None) -> tuple[Path, Path | None, list[PatchOwner]]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, yaml.YAMLError) as exc:
        raise DeltaError(f"could not read manifest {path}: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise DeltaError("manifest version must be 1")

    upstream = raw.get("upstream")
    if not isinstance(upstream, dict):
        raise DeltaError("manifest upstream section must be a mapping")
    base_file = _repo_path(upstream.get("base_file"), "upstream.base_file", root=root)
    provenance_value = upstream.get("provenance_file")
    provenance_file = (
        _repo_path(provenance_value, "upstream.provenance_file", root=root)
        if provenance_value is not None
        else None
    )

    patches = raw.get("patches")
    if not isinstance(patches, list) or not patches:
        raise DeltaError("manifest patches must be a non-empty list")

    owners: list[PatchOwner] = []
    seen_ids: set[str] = set()
    for index, patch in enumerate(patches):
        prefix = f"patches[{index}]"
        if not isinstance(patch, dict):
            raise DeltaError(f"{prefix} must be a mapping")
        patch_id = _nonempty_string(patch.get("id"), f"{prefix}.id")
        if patch_id in seen_ids:
            raise DeltaError(f"duplicate patch id: {patch_id}")
        seen_ids.add(patch_id)
        kind = _nonempty_string(patch.get("kind"), f"{prefix}.kind")
        if kind not in VALID_KINDS:
            raise DeltaError(f"{prefix}.kind must be one of {sorted(VALID_KINDS)}")
        _nonempty_string(patch.get("rationale"), f"{prefix}.rationale")
        _nonempty_string(patch.get("retirement"), f"{prefix}.retirement")
        tests = patch.get("tests")
        if not isinstance(tests, list) or not tests or not all(
            isinstance(test, str) and test.strip() for test in tests
        ):
            raise DeltaError(f"{prefix}.tests must be a non-empty string list")
        paths = patch.get("paths")
        if not isinstance(paths, list) or not paths or not all(
            isinstance(pattern, str) and pattern.strip() for pattern in paths
        ):
            raise DeltaError(f"{prefix}.paths must be a non-empty string list")
        owners.append(PatchOwner(patch_id, kind, tuple(paths), tuple(tests)))
    return base_file, provenance_file, owners


def _read_sha_file(path: Path, field: str) -> str:
    try:
        value = path.read_text(encoding="utf-8-sig").strip()
    except OSError as exc:
        raise DeltaError(f"could not read {field} {path}: {exc}") from exc
    if not _SHA_RE.fullmatch(value):
        raise DeltaError(f"{field} must contain one full lowercase SHA")
    return value


def _load_provenance(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DeltaError(f"could not read squash-sync provenance {path}: {exc}") from exc
    if isinstance(raw, dict) and raw.get("version") == 2:
        try:
            return fork_provenance.validate_v2(raw)
        except fork_provenance.ProvenanceError as error:
            raise DeltaError(str(error)) from error
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise DeltaError("squash-sync provenance version must be 1")
    expected = {
        "version",
        "upstream_base",
        "source_head",
        "squash_commit",
        "fetch_depth",
    }
    # ``history`` is optional provenance provenance: appended by the
    # squash-sync recorder (PR #281) to record prior merges. It does not
    # participate in the upstream relationship computation, so accept it
    # when present but never require it.
    allowed = expected | {"history"}
    if not expected <= set(raw) or not set(raw) <= allowed:
        raise DeltaError(f"squash-sync provenance fields must be {sorted(expected)} (optional: history)")
    history = raw.get("history")
    if history is not None and not (
        isinstance(history, list)
        and all(isinstance(item, dict) for item in history)
    ):
        raise DeltaError("squash-sync provenance history must be a list of objects")
    values: dict[str, Any] = {}
    for field in ("upstream_base", "source_head", "squash_commit"):
        value = raw.get(field)
        if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
            raise DeltaError(f"squash-sync provenance {field} must be a full lowercase SHA")
        values[field] = value
    fetch_depth = raw.get("fetch_depth")
    if (
        isinstance(fetch_depth, bool)
        or not isinstance(fetch_depth, int)
        or not 1 <= fetch_depth <= 1024
    ):
        raise DeltaError("squash-sync provenance fetch_depth must be an integer from 1 to 1024")
    values["fetch_depth"] = fetch_depth
    return values


def resolve_upstream_relationship(
    manifest_path: Path,
    *,
    head: str = "HEAD",
    cwd: Path = ROOT,
    official_tip: str | None = None,
) -> UpstreamRelationship:
    base_file, provenance_file, _ = load_manifest(manifest_path, root=cwd)
    base_relative = base_file.relative_to(cwd.resolve()).as_posix()
    base = _read_sha_file(base_file, base_relative)
    resolved_head = _git("rev-parse", head, cwd=cwd)
    if official_tip is not None:
        official_tip = _git("rev-parse", "--verify", f"{official_tip}^{{commit}}", cwd=cwd)
    try:
        _git("cat-file", "-e", f"{base}^{{commit}}", cwd=cwd)
        direct = _is_ancestor(base, resolved_head, cwd=cwd)
    except DeltaError:
        direct = False
    if direct:
        if official_tip is not None and not _is_ancestor(base, official_tip, cwd=cwd):
            raise DeltaError("recorded upstream base is not in the trusted official upstream history")
        return UpstreamRelationship(base, base, "direct", official_tip)
    if provenance_file is None:
        raise DeltaError("recorded upstream base is not an ancestor and no provenance file is configured")

    provenance = _load_provenance(provenance_file)
    if provenance["upstream_base"] != base:
        raise DeltaError("squash-sync provenance upstream base does not match the recorded base")
    if provenance.get("version") == 2:
        if provenance_file.relative_to(cwd.resolve()).as_posix() != fork_provenance.PROVENANCE_PATH:
            raise DeltaError("version 2 provenance must use the canonical upstream-sync-provenance.json path")
        try:
            imported = fork_provenance.resolve_v2(
                cwd, base, resolved_head, proof=provenance, base_relative=base_relative,
            )
            if official_tip is not None and not fork_provenance.is_ancestor(cwd, base, official_tip):
                raise DeltaError("recorded upstream base is not in the trusted official upstream history")
        except fork_provenance.ProvenanceError as error:
            raise DeltaError(str(error)) from error
        return UpstreamRelationship(base, imported, "tree-import", official_tip)
    source = provenance["source_head"]
    squash = provenance["squash_commit"]
    fetch_provenance_source(manifest_path, head=head, cwd=cwd)
    _git("cat-file", "-e", f"{source}^{{commit}}", cwd=cwd)
    _git("cat-file", "-e", f"{squash}^{{commit}}", cwd=cwd)
    if not _is_ancestor(base, source, cwd=cwd):
        raise DeltaError("upstream base is not an ancestor of the recorded sync source")
    if not _is_ancestor(squash, resolved_head, cwd=cwd):
        raise DeltaError("recorded squash commit is not an ancestor of HEAD")

    source_tree = _git("rev-parse", f"{source}^{{tree}}", cwd=cwd)
    squash_tree = _git("rev-parse", f"{squash}^{{tree}}", cwd=cwd)
    if source_tree != squash_tree:
        raise DeltaError("recorded sync source and squash trees differ")
    source_base = _git("show", f"{source}:{base_relative}", cwd=cwd).strip()
    if source_base != base:
        raise DeltaError("recorded sync source does not contain the recorded upstream base")
    if official_tip is not None and not _is_ancestor(base, official_tip, cwd=cwd):
        raise DeltaError("recorded upstream base is not in the trusted official upstream history")
    return UpstreamRelationship(base, squash, "squash-sync", official_tip)


def resolve_contributor_base(
    manifest_path: Path,
    *,
    head: str = "HEAD",
    cwd: Path = ROOT,
    official_tip: str | None = None,
) -> str:
    return resolve_upstream_relationship(manifest_path, head=head, cwd=cwd, official_tip=official_tip).contributor_base


def fetch_provenance_source(
    manifest_path: Path,
    *,
    head: str = "HEAD",
    cwd: Path = ROOT,
) -> str | None:
    base_file, provenance_file, _ = load_manifest(manifest_path, root=cwd)
    if provenance_file is None:
        return None
    base = _read_sha_file(base_file, str(base_file.relative_to(cwd.resolve())))
    resolved_head = _git("rev-parse", head, cwd=cwd)
    try:
        _git("cat-file", "-e", f"{base}^{{commit}}", cwd=cwd)
    except DeltaError:
        pass
    else:
        if _is_ancestor(base, resolved_head, cwd=cwd):
            return None
    provenance = _load_provenance(provenance_file)
    source = provenance["source_head"]
    if provenance.get("version") == 2:
        if provenance_file.relative_to(cwd.resolve()).as_posix() != fork_provenance.PROVENANCE_PATH:
            raise DeltaError("version 2 provenance must use the canonical upstream-sync-provenance.json path")
        if provenance["upstream_base"] != base:
            raise DeltaError("tree-import provenance upstream base does not match the recorded base")
        try:
            return fork_provenance.fetch_source(cwd, source, provenance["fetch_depth"], required_ancestor=base)
        except fork_provenance.ProvenanceError as error:
            raise DeltaError(str(error)) from error
    try:
        _git("cat-file", "-e", f"{source}^{{commit}}", cwd=cwd)
        return source
    except DeltaError:
        pass
    depth = [f"--depth={provenance['fetch_depth']}"] if _git("rev-parse", "--is-shallow-repository", cwd=cwd) == "true" else []
    _git(
        "fetch", *depth,
        "--filter=blob:none",
        "--no-tags",
        "origin",
        source,
        cwd=cwd,
    )
    return source


def _matches(path: str, pattern: str) -> bool:
    if pattern.endswith("/**") and path == pattern[:-3]:
        return True
    return fnmatch.fnmatchcase(path, pattern)


def classify_paths(paths: list[str], owners: list[PatchOwner]) -> dict[str, list[str]]:
    classified: dict[str, list[str]] = {owner.patch_id: [] for owner in owners}
    unexplained: list[str] = []
    for path in paths:
        matches = [
            owner.patch_id
            for owner in owners
            if any(_matches(path, pattern) for pattern in owner.paths)
        ]
        if not matches:
            unexplained.append(path)
            continue
        for patch_id in matches:
            classified[patch_id].append(path)
    classified["unexplained"] = unexplained
    return classified


def _check_test_targets(owners: list[PatchOwner], head: str, cwd: Path) -> None:
    """Check literal runner targets against the commit without executing manifest commands."""
    tracked = set(_git("ls-tree", "-rt", "--name-only", head, "--", "tests", cwd=cwd).splitlines())
    missing = []
    for owner in owners:
        for command in owner.tests:
            if not command.startswith("scripts/run_tests.sh "):
                continue
            try:
                args = shlex.split(command)
            except ValueError as exc:
                raise DeltaError(f"{owner.patch_id}: invalid runner command: {exc}") from exc
            for arg in args[1:]:
                path = arg.partition("::")[0].rstrip("/")
                if path.startswith("tests/") and not any(c in path for c in "*?[") and path not in tracked:
                    missing.append(f"{owner.patch_id}: {path}")
    if missing:
        raise DeltaError("missing test targets in selected commit: " + ", ".join(missing))


def _upstream_review(base: str, head: str, tip: str, cwd: Path) -> dict[str, Any]:
    """Flag shared edits for review without treating overlap as a merge conflict."""
    def changed(left: str, right: str) -> set[str]:
        return set(_git("diff", "--name-only", "--no-renames", left, right, cwd=cwd).splitlines())

    shared = changed(base, head) & changed(base, tip)
    divergent = shared & changed(head, tip)
    return {"tip": tip, "matching": sorted(shared - divergent), "divergent": sorted(divergent)}


def check_delta(
    manifest_path: Path,
    *,
    head: str = "HEAD",
    cwd: Path = ROOT,
    official_tip: str | None = None,
) -> dict[str, Any]:
    _, _, owners = load_manifest(manifest_path, root=cwd)
    relationship = resolve_upstream_relationship(manifest_path, head=head, cwd=cwd, official_tip=official_tip)
    official_tip = relationship.official_tip
    base = relationship.base
    resolved_head = _git("rev-parse", head, cwd=cwd)
    _check_test_targets(owners, resolved_head, cwd)
    changed = _git(
        "diff",
        "--name-only",
        "--diff-filter=ACDMRTUXB",
        f"{base}..{resolved_head}",
        cwd=cwd,
    ).splitlines()
    classified = classify_paths(changed, owners)
    return {
        "base": base,
        "head": resolved_head,
        "contributor_base": relationship.contributor_base,
        "provenance": relationship.mode,
        "changed_count": len(changed),
        "upstream_review": _upstream_review(base, resolved_head, official_tip, cwd) if official_tip else None,
        "unexplained": classified.pop("unexplained"),
        "patches": {key: value for key, value in classified.items() if value},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--official-tip", help="Trusted, separately fetched official upstream ref")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--contributor-base", action="store_true")
    action.add_argument("--fetch-provenance-source", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.fetch_provenance_source:
            source = fetch_provenance_source(args.manifest.resolve(), head=args.head)
            if source:
                print(source)
            return 0
        if args.contributor_base:
            print(
                resolve_contributor_base(
                    args.manifest.resolve(),
                    head=args.head,
                    official_tip=args.official_tip,
                )
            )
            return 0
        report = check_delta(args.manifest.resolve(), head=args.head, official_tip=args.official_tip)
    except DeltaError as exc:
        print(f"fork delta check failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"Fork delta: {report['changed_count']} paths from "
            f"{report['base'][:12]} to {report['head'][:12]}"
        )
        for patch_id, paths in sorted(report["patches"].items()):
            print(f"  {patch_id}: {len(paths)}")
        if review := report["upstream_review"]:
            print(f"Upstream tip: {review['tip']}")
            for category in ("matching", "divergent"):
                paths = review[category]
                print(f"Shared upstream edits ({category}): {len(paths)}")
                for path in paths:
                    print(f"  {path}")
        if report["unexplained"]:
            print("Unexplained paths:", file=sys.stderr)
            for path in report["unexplained"]:
                print(f"  {path}", file=sys.stderr)

    return 1 if report["unexplained"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
