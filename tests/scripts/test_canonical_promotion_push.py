"""The canonical-promotion proof follows an alignment from its pull request to the push on main.

repo-guards.yml carries the blob-size and supply-chain promotion checks. The condition that passes
``--canonical-tip`` read ``GITHUB_BASE_REF``, which GitHub sets only for pull_request
events, so the push that landed each alignment on main failed in ``fork_check_base``
with "initial import head differs from import_tree" (runs 41578794288 and
48117195526) although the identical tree had passed its pull request. The lane also
serves stable releases, which are workflow_dispatch runs: a dispatched run on main is
not a promotion and must keep the ordinary comparison.
"""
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
CONDITION_WORKFLOWS = ("repo-guards.yml", "lint.yml")
PUSH_MAIN = ("push", "refs/heads/main", "")
PULL_REQUEST_MAIN = ("pull_request", "refs/pull/1/merge", "main")
PUSH_LIVE = ("push", "refs/heads/batumi/live", "")
DISPATCH_MAIN = ("workflow_dispatch", "refs/heads/main", "")


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                          check=True, timeout=60).stdout.strip()


def _commit(repo, message):
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def promotion(tmp_path):
    """A fork whose canonical branch tree-imported an upstream tip, then aligned onto main."""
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
    _git(repo, "checkout", "-qb", "batumi/live", previous)
    _git(repo, "read-tree", "--reset", "-u", source)
    _commit(repo, "linear import")
    proof = dict(version=2, upstream_base=official, source_head=source,
                 import_tree=_git(repo, "rev-parse", "HEAD^{tree}"), fetch_depth=8)
    (repo / ".github/upstream-sync-provenance.json").write_text(json.dumps(proof) + "\n", encoding="utf-8")
    _commit(repo, "import proof")
    (repo / "fork.txt").write_text("retained fork, hardened\n", encoding="utf-8")
    live = _commit(repo, "later fork fix")

    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "batumi/live", "-m", "merge: align main with canonical live")
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "config", f"url.file://{upstream}.insteadOf", "https://github.com/NousResearch/hermes-agent.git")
    _git(repo, "config", f"url.file://{repo}.insteadOf", f"https://github.com/{FORK}.git")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    for name in ("scripts/fork_check_base.py", "scripts/fork_provenance.py",
                 "scripts/ci/check_blob_size.py", "scripts/ci/scan_supply_chain.py",
                 "scripts/ci/reviewed_supply_chain_fixtures.py", "hermes_cli/__init__.py",
                 "hermes_cli/fork_provenance.py", ".github/blob-size-allowlist.txt"):
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    return repo, official, live, tip, previous


def _canonical_steps(name="repo-guards.yml"):
    workflow = yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8-sig"))
    steps = [step for job in workflow["jobs"].values() for step in job.get("steps") or []
             if "set -- --canonical-tip" in (step.get("run") or "")]
    assert steps, f"{name}: no step passes the canonical tip"
    return steps


@pytest.fixture(params=_canonical_steps(), ids=lambda step: step["name"])
def canonical_step(request):
    return request.param


def _judge(repo, event, step, *, repository=FORK):
    event_name, ref, base_ref = event
    environment = {key: value for key, value in os.environ.items()
                   if key not in ("GITHUB_BASE_REF", "GITHUB_REF", "GITHUB_REPOSITORY", "PROMOTE")}
    environment.update(GITHUB_REPOSITORY=repository, GITHUB_REF=ref, GITHUB_BASE_REF=base_ref,
                       GITHUB_OUTPUT=str(repo.parent / "guard-output"), RUNNER_TEMP=str(repo.parent))
    if "PROMOTE" in (step.get("env") or {}):
        context = {"github": {"event_name": event_name, "ref": ref, "base_ref": base_ref}}
        environment["PROMOTE"] = gha.to_string(gha.render(step["env"]["PROMOTE"], context))
    run = step["run"].replace("${{ github.event.pull_request.base.sha }}", _git(repo, "rev-parse", "HEAD^1"))
    run = run.replace("${{ github.event.pull_request.head.sha }}", _git(repo, "rev-parse", "HEAD"))
    # The runner's default shell: bash --noprofile --norc -eo pipefail.
    return subprocess.run(["bash", "-eo", "pipefail", "-c", run], cwd=repo, env=environment,
                          capture_output=True, text=True, check=False, timeout=120)


def _canonical_ref(repo):
    return subprocess.run(["git", "rev-parse", "--verify", "refs/remotes/accepted-canonical/live"],
                          cwd=repo, capture_output=True, text=True, check=False, timeout=60).stdout.strip()


def test_push_of_an_exact_promotion_to_main_passes(promotion, canonical_step):
    repo, _official, live, _tip, _previous = promotion
    result = _judge(repo, PUSH_MAIN, canonical_step)
    assert result.returncode == 0, result.stderr
    assert _canonical_ref(repo) == live


def test_push_that_is_not_an_exact_promotion_is_refused(promotion, canonical_step):
    repo, _official, _live, _tip, previous = promotion
    _git(repo, "reset", "-q", "--hard", previous)
    _git(repo, "merge", "--no-ff", "--no-commit", "batumi/live")
    (repo / "fork.txt").write_text("retained fork, drifted in the merge\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "merge: align main with a drifted resolution")
    result = _judge(repo, PUSH_MAIN, canonical_step)
    assert result.returncode != 0
    assert "canonical promotion must preserve the complete accepted tree" in result.stdout + result.stderr


def test_pull_request_promotion_keeps_its_proof(promotion, canonical_step):
    repo, _official, live, _tip, _previous = promotion
    result = _judge(repo, PULL_REQUEST_MAIN, canonical_step)
    assert result.returncode == 0, result.stderr
    assert _canonical_ref(repo) == live


def test_push_to_the_canonical_branch_keeps_its_ordinary_comparison(promotion, canonical_step):
    repo, _official, _live, _tip, _previous = promotion
    _git(repo, "checkout", "-q", "batumi/live")
    result = _judge(repo, PUSH_LIVE, canonical_step)
    assert result.returncode == 0, result.stderr
    assert _canonical_ref(repo) == ""


def test_dispatched_run_on_main_is_not_a_promotion(promotion, canonical_step):
    repo, _official, _live, _tip, _previous = promotion
    result = _judge(repo, DISPATCH_MAIN, canonical_step)
    assert result.returncode != 0
    assert "initial import head differs from import_tree" in result.stdout + result.stderr
    assert _canonical_ref(repo) == ""


def test_other_forks_never_fetch_the_canonical_tip(promotion, canonical_step):
    repo, _official, _live, _tip, _previous = promotion
    result = _judge(repo, PUSH_MAIN, canonical_step, repository="fixture/test")
    assert result.returncode != 0
    assert "initial import head differs from import_tree" in result.stdout + result.stderr
    assert _canonical_ref(repo) == ""


@pytest.mark.parametrize("name", CONDITION_WORKFLOWS)
def test_every_workflow_that_can_pass_the_canonical_tip_proves_the_push(name):
    for step in _canonical_steps(name):
        assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" in step["env"]["PROMOTE"], name
        assert "github.event_name == 'pull_request' && github.base_ref == 'main'" in step["env"]["PROMOTE"], name
        assert "GITHUB_BASE_REF" not in step["run"] and "GITHUB_REF" not in step["run"], name


@pytest.mark.parametrize("initial_import", [True, False], ids=["sync", "ordinary"])
def test_lint_passes_the_verified_base_to_both_ratchets(promotion, initial_import, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)
    repo, official, live, _tip, previous = promotion
    if initial_import:
        _git(repo, "checkout", "--detach", previous)
        _git(repo, "merge", "--no-ff", "batumi/live~1", "-m", "test import")
    else:
        _git(repo, "checkout", "--detach", live)
        _git(repo, "commit", "--allow-empty", "-qm", "ordinary PR")

    workflow = yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["lint"]["steps"]
    comparison = next(step for step in steps if step.get("id") == "comparison")
    result = _judge(repo, ("pull_request", "refs/pull/1/merge", "batumi/live"), comparison)
    assert result.returncode == 0, result.stderr
    output = dict(line.split("=", 1) for line in (repo.parent / "guard-output").read_text(encoding="utf-8").splitlines())
    context = {"steps": {"comparison": {"outputs": output}}}
    health = next(step for step in steps if "just check --only health" in step.get("run", ""))
    base = next(step for step in steps if step.get("id") == "base")
    expected = official if initial_import else live
    assert gha.render(health["env"]["BASE"], context) == expected
    assert gha.render(base["env"]["BASE_SHA"], context) == expected
