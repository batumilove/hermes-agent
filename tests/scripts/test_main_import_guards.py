"""Exercise import and ordinary comparisons on main with local Git remotes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

from tests.ci import _gha_expr as gha

ROOT = Path(__file__).resolve().parents[2]
FORK = "batumilove/hermes-agent"
def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                          check=True, timeout=60).stdout.strip()


def _commit(repo, message):
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def promotion(tmp_path):
    """A proposed import with an extra change bundled into the review."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-qb", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.test")
    (repo / "original.txt").write_text("original\n", encoding="utf-8")
    original = _commit(repo, "original upstream")
    (repo / "fork.txt").write_text("retained fork\n", encoding="utf-8")
    previous = _commit(repo, "fork target")
    _git(repo, "checkout", "-qb", "official", original)
    (repo / "launcher.py").write_text("print('upstream')\n", encoding="utf-8")
    official = _commit(repo, "official tip")

    upstream = tmp_path / "upstream"
    _git(tmp_path, "clone", "-q", "--bare", repo, upstream)
    _git(upstream, "update-ref", "refs/heads/main", official)
    _git(upstream, "update-ref", "-d", "refs/heads/official")

    # The recorded sync source carries upstream ancestry; the canonical branch takes
    # its tree without it, which is why the accepted base is no ancestor of main.
    _git(repo, "checkout", "-qb", "source", previous)
    _git(repo, "merge", "--no-ff", "official", "-m", "source merge")
    (repo / ".github").mkdir()
    (repo / ".github/upstream-base").write_text(official + "\n", encoding="utf-8")
    source = _commit(repo, "record accepted upstream")
    _git(repo, "checkout", "-qb", "review", previous)
    _git(repo, "read-tree", "--reset", "-u", source)
    _commit(repo, "linear import")
    proof = dict(version=2, upstream_base=official, source_head=source,
                 import_tree=_git(repo, "rev-parse", "HEAD^{tree}"), fetch_depth=8)
    (repo / ".github/upstream-sync-provenance.json").write_text(json.dumps(proof) + "\n", encoding="utf-8")
    _commit(repo, "import proof")
    (repo / "fork.txt").write_text("retained fork, hardened\n", encoding="utf-8")
    live = _commit(repo, "later fork fix")

    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "review", "-m", "merge review with later changes")
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "config", f"url.file://{upstream}.insteadOf", "https://github.com/NousResearch/hermes-agent.git")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    for name in ("scripts/fork_check_base.py", "scripts/fork_provenance.py",
                 "scripts/ci/check_blob_size.py", "scripts/ci/scan_supply_chain.py",
                 "scripts/ci/reviewed_supply_chain_fixtures.py", "hermes_cli/__init__.py",
                 "hermes_cli/fork_provenance.py", ".github/blob-size-allowlist.txt"):
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    return repo, official, live, tip, previous


def _judge(repo, step):
    environment = dict(os.environ, GITHUB_REPOSITORY=FORK, GITHUB_REF="refs/heads/main",
                       GITHUB_OUTPUT=str(repo.parent / "guard-output"), RUNNER_TEMP=str(repo.parent))
    run = step["run"].replace("${{ github.event.pull_request.base.sha }}", _git(repo, "rev-parse", "HEAD^1"))
    run = run.replace("${{ github.event.pull_request.head.sha }}", _git(repo, "rev-parse", "HEAD"))
    # The runner's default shell: bash --noprofile --norc -eo pipefail.
    return subprocess.run(["bash", "-eo", "pipefail", "-c", run], cwd=repo, env=environment,
                          capture_output=True, text=True, check=False, timeout=120)


def _guard_steps():
    workflow = yaml.safe_load((ROOT / ".github/workflows/repo-guards.yml").read_text())
    return [step for job in workflow["jobs"].values() for step in job.get("steps", [])
            if "scripts.fork_check_base" in step.get("run", "")]


@pytest.mark.parametrize("step", _guard_steps(), ids=lambda step: step["name"])
def test_main_rejects_extra_changes_bundled_with_an_initial_import(promotion, step):
    repo, *_ = promotion
    result = _judge(repo, step)
    assert result.returncode != 0
    assert "initial import head differs from import_tree" in result.stdout + result.stderr


@pytest.mark.parametrize("initial_import", [True, False], ids=["sync", "ordinary"])
def test_lint_passes_the_verified_base_to_both_ratchets(promotion, initial_import, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)
    repo, official, live, _tip, previous = promotion
    if initial_import:
        _git(repo, "checkout", "--detach", previous)
        _git(repo, "merge", "--no-ff", "review~1", "-m", "test import")
    else:
        _git(repo, "checkout", "--detach", live)
        _git(repo, "commit", "--allow-empty", "-qm", "ordinary PR")

    workflow = yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["lint"]["steps"]
    comparison = next(step for step in steps if step.get("id") == "comparison")
    result = _judge(repo, comparison)
    assert result.returncode == 0, result.stderr
    output = dict(line.split("=", 1) for line in (repo.parent / "guard-output").read_text(encoding="utf-8").splitlines())
    context = {"steps": {"comparison": {"outputs": output}}}
    health = next(step for step in steps if "just check --only health" in step.get("run", ""))
    base = next(step for step in steps if step.get("id") == "base")
    expected = official if initial_import else live
    assert gha.render(health["env"]["BASE"], context) == expected
    assert gha.render(base["env"]["BASE_SHA"], context) == expected
