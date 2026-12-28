"""Pinned upstream release identity for source trees imported by squash."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

IMPORTED_RELEASE = (
    "1.0.8", "23d9d59566e36e5ac6c611ec73328ed4af73762c",
    "a6a705983d77be85fa50121eb5f7768f4f6c321d",
)


def imported_release_version(repo: Path) -> tuple[str, int] | None:
    """Admit a pinned release only with its tag object and complete local proof."""
    if not (repo / ".github/upstream-sync-provenance.json").is_file():
        return None
    from hermes_cli import fork_provenance as provenance

    version, tag_object, release = IMPORTED_RELEASE
    try:
        with provenance.offline_git():
            if provenance.git(repo, "cat-file", "-t", tag_object) != "tag":
                return None
            if provenance.git(repo, "rev-parse", f"{tag_object}^{{commit}}") != release:
                return None
            tag = provenance.git(repo, "cat-file", "tag", tag_object)
            header = tag.split("\n\n", 1)[0].splitlines()
            if f"tag v{version}" not in header:
                return None
            head = provenance.git(repo, "rev-parse", "HEAD")
            return version, provenance.source_distance(repo, release, head)
    except (provenance.ProvenanceError, OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None


def retain_import_proof(repo: Path, head: str) -> None:
    """Acquire missing objects during explicit updates, never during version reads."""
    from hermes_cli import fork_provenance as p
    from hermes_cli._subprocess_compat import no_prompt_git_kwargs
    from hermes_cli.gitlock import _partial_clone_filter

    if not p.git(repo, "ls-tree", head, "--", p.PROVENANCE_PATH):
        return
    proof = p.validate_v2(json.loads(p.git(repo, "show", f"{head}:{p.PROVENANCE_PATH}")))
    source = proof["source_head"]
    version, tag, release = IMPORTED_RELEASE
    kwargs = no_prompt_git_kwargs()
    clone_filter = _partial_clone_filter(repo, **kwargs)
    filters = [f"--filter={clone_filter}"] if clone_filter else []

    def acquire(oid: str, remote: str, ref: str) -> None:
        try:
            with p.offline_git():
                p.git(repo, "cat-file", "-e", oid)
        except p.ProvenanceError:
            # Filtering a URL fetch would persist the URL as a promisor remote.
            options = filters if remote == "origin" else []
            result = subprocess.run(
                ["git", "fetch", "--no-tags", "--no-write-fetch-head", *options, remote, ref],
                cwd=repo, capture_output=True, timeout=120, check=False, **kwargs,
            )
            if result.returncode:
                failure = p.ProvenanceError(f"could not fetch import evidence {oid}")
                cause = next((term for term in ("authentication failed", "not our ref", "could not resolve host",
                                                 "certificate problem", "repository not found")
                              if term.encode() in result.stderr.lower()), f"git exit {result.returncode}")
                failure.public_reason = f"{ref} fetch failed: {cause}"
                raise failure

    acquire(source, "origin", source)
    acquire(tag, "https://github.com/NousResearch/hermes-agent.git", f"refs/tags/v{version}")
    # Projection may hydrate missing blobs in a partial clone. Repeat offline
    # to ensure the exact same proof will work on the next cold start.
    p.source_distance(repo, release, head)
    with p.offline_git():
        if p.git(repo, "rev-parse", f"{tag}^{{commit}}") != release or not any(
            line == f"tag v{version}" for line in p.git(repo, "cat-file", "tag", tag).split("\n\n", 1)[0].splitlines()
        ):
            raise p.ProvenanceError("unexpected imported release tag")
        p.source_distance(repo, release, head)
    # Content-addressed refs retain the independent histories through git gc.
    p.git(repo, "update-ref", "--stdin", input_data=(
        f"update refs/hermes/imports/{source} {source}\n"
        f"update refs/hermes/releases/{tag} {tag}\n"
    ))
