#!/usr/bin/env python3
"""List the catalog entry files a plugin-catalog PR adds or changes, for the pinned-source gate.

Runs on the ``pull_request`` merge commit: HEAD diffed against its first parent is exactly what
the PR would land. Anything else is refused rather than silently diffing a single commit.

Admission PRs must be data-only: the gate's own enforcement code (the workflow, the validator,
the composite actions, the built hermes) resolves from the PR checkout, so an entry PR that also
touches tooling could neuter the gate vetting it. Contributor email maps are data the gate never
executes; README/policy/CI PRs with no entry change skip this check.

Authenticated official imports may include tooling changes; their exact catalog tree must
already have been admitted upstream, with canonical promotions checked separately.
Writes ``files`` and ``official_import`` to ``$GITHUB_OUTPUT``.
Exit 0 = listed, 1 = refused, other = git or import authentication failed.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

_REMOVED_LIST = re.compile(r"/removed\.yaml$")
_DATA_PATHS = re.compile(r"^(plugin-catalog|contributors/emails)/")


_GIT_SECONDS = 900


def _git_lines(*args: str) -> list[str]:
    # git quotes unusual path bytes itself (core.quotePath), so its output is ASCII.
    out = subprocess.run(["git", *args], stdout=subprocess.PIPE, encoding="utf-8", check=True,
                         timeout=_GIT_SECONDS).stdout
    return out.rstrip("\n").split("\n") if out.strip("\n") else []


def changed_entries() -> list[str]:
    # Added + modified + renamed + typechanged entry files only; deletions and removed.yaml have
    # nothing to clone. A rename or file->symlink change that slipped past this list would skip
    # the supply-chain gate.
    changed = _git_lines("diff", "--name-only", "--diff-filter=AMRT", "HEAD^1", "HEAD",
                         "--", "plugin-catalog/*.yaml", "plugin-catalog/*.yml")
    return [path for path in changed if not _REMOVED_LIST.search(path)]


def non_data_paths() -> list[str]:
    return [path for path in _git_lines("diff", "--name-only", "HEAD^1", "HEAD")
            if not _DATA_PATHS.search(path)]


def authenticate_official_import() -> None:
    # Trust only separately fetched authorities and the immutable import's exact catalog tree.
    _git_lines("fetch", "--filter=blob:none", "--no-tags",
               "https://github.com/NousResearch/hermes-agent.git",
               "refs/heads/main:refs/remotes/official-catalog/main")
    args = ["--comparison", "HEAD^1", "--official-tip", "refs/remotes/official-catalog/main"]
    if (os.environ.get("GITHUB_REPOSITORY") == "batumilove/hermes-agent"
            and os.environ.get("GITHUB_BASE_REF") == "main"):
        _git_lines("fetch", "--filter=blob:none", "--no-tags",
                   "https://github.com/batumilove/hermes-agent.git",
                   "refs/heads/batumi/live:refs/remotes/accepted-canonical/live")
        args += ["--canonical-tip", "refs/remotes/accepted-canonical/live"]
    subprocess.run([sys.executable, "scripts/ci/catalog_upstream_import.py", *args],
                   check=True, timeout=_GIT_SECONDS)


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description="List the catalog entries a PR changes.").parse_args(argv)
    merge = subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD^2"],
                           stdout=subprocess.DEVNULL, check=False, timeout=_GIT_SECONDS)
    if merge.returncode != 0:
        print("::error::expected the pull_request merge commit as HEAD")
        return 1
    try:
        changed = changed_entries()
        outside = non_data_paths() if changed else []
    except subprocess.CalledProcessError as exc:
        return exc.returncode
    official_import = False
    if outside:
        try:
            authenticate_official_import()
        except subprocess.CalledProcessError as exc:
            print("::error::catalog entry PRs may only touch plugin-catalog/** and "
                  "contributors/emails/** unless an official import is authenticated, found:")
            # Filenames are PR-controlled; never let them introduce workflow commands.
            print(" ".join(outside))
            return exc.returncode
        official_import = True

    listed = "\n".join(changed)
    print("Changed catalog entries:")
    print(listed or "<none>", flush=True)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8", newline="\n") as output:
        output.write(f"official_import={str(official_import).lower()}\n")
        output.write(f"files<<__EOF__\n{listed}\n__EOF__\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
