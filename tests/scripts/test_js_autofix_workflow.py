"""Exercise the formatter's patch and PR steps without contacting GitHub."""

import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

from tests.ci import _gha_expr as gha


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/js-autofix.yml"
PUBLISH = "Create/update PR and enable auto-merge"
CLEANUP = "Wait for merge, auto-close on failure or stale"
FORK = "batumilove/hermes-agent"


def _step(job, name):
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    return next(step for step in jobs[job]["steps"] if step.get("name") == name)


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, check=True, text=True, timeout=15,
    ).stdout.strip()


def _outputs(tmp_path):
    return dict(line.split("=", 1) for line in (tmp_path / "out").read_text().splitlines())


def _run(tmp_path, repo, step, **env):
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]], cwd=repo,
        env={
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "HOME": str(tmp_path), "RUNNER_TEMP": str(tmp_path),
            "GITHUB_REPOSITORY": FORK, "GITHUB_OUTPUT": str(tmp_path / "out"),
            "GITHUB_REF": "refs/heads/main", "BOT_BRANCH": "bot/js-autofix",
            "GIT_ALLOW_PROTOCOL": "file", **env,
        }, capture_output=True, text=True, check=False, timeout=20,
    )


@pytest.fixture
def repo(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q", "--initial-branch=main")
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.com")
    for name in ("shared.ts", "fork file.ts", "package.json"):
        (work / name).write_text(f"original {name}\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "upstream")
    (work / ".github").mkdir()
    (work / ".github/upstream-base").write_text(_git(work, "rev-parse", "HEAD") + "\n")
    for name in ("fork file.ts", "package.json"):
        (work / name).write_text("changed by fork\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "fork")
    return work


def test_only_fork_delta_is_formatted_and_manifests_stay_excluded(tmp_path, repo):
    for name in ("shared.ts", "fork file.ts", "package.json"):
        (repo / name).write_text("formatted\n")
    result = _run(tmp_path, repo, _step("generate-patch", "Produce patch"))
    assert result.returncode == 0, result.stderr
    _git(repo, "restore", ".")
    _git(repo, "apply", "js-fix.patch")
    assert _git(repo, "diff", "--name-only") == "fork file.ts"
    assert (repo / "fork file.ts").read_text() == "formatted\n"


def test_upstream_only_formatting_is_a_noop_on_the_fork(tmp_path, repo):
    (repo / "shared.ts").write_text("formatted\n")
    result = _run(tmp_path, repo, _step("generate-patch", "Produce patch"))
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "out").read_text().strip() == "has-fixes=false"
    assert not (repo / "js-fix.patch").read_bytes()


def test_shallow_checkout_fetches_only_the_recorded_pin(tmp_path, repo):
    shallow = tmp_path / "shallow"
    _git(repo, "config", "uploadpack.allowFilter", "true")
    _git(repo, "clone", "-q", "--depth=1", repo.as_uri(), str(shallow))
    pin = (shallow / ".github/upstream-base").read_text().strip()
    assert _git(shallow, "rev-list", "--all") == _git(shallow, "rev-parse", "HEAD")
    _git(shallow, "config", f"url.{repo.as_uri()}.insteadOf", "https://github.com/NousResearch/hermes-agent.git")
    for name in ("fork file.ts", "shared.ts"):
        (shallow / name).write_text("formatted\n")
    result = _run(tmp_path, shallow, _step("generate-patch", "Produce patch"))
    assert result.returncode == 0, result.stderr
    assert _git(shallow, "rev-parse", "FETCH_HEAD") == pin
    old_blob = _git(repo, "rev-parse", f"{pin}:fork file.ts")
    assert f"?{old_blob}" in _git(shallow, "rev-list", "--objects", "--missing=print", pin).splitlines()
    _git(shallow, "restore", ".")
    (shallow / "js-fix.patch").rename(tmp_path / "js-fix.patch")
    _git(shallow, "config", "user.name", "Test")
    _git(shallow, "config", "user.email", "test@example.com")
    result = _run(tmp_path, shallow, _step("apply-patch", "Apply patch and commit"))
    assert result.returncode == 0, result.stderr
    assert _git(shallow, "diff", "--name-only", "HEAD^", "HEAD") == "fork file.ts"


def test_other_repositories_keep_the_full_formatter(tmp_path, repo):
    (repo / "shared.ts").write_text("formatted\n")
    result = _run(
        tmp_path, repo, _step("generate-patch", "Produce patch"), GITHUB_REPOSITORY="other/project",
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "out").read_text().strip() == "has-fixes=true"


def test_malformed_pin_does_not_publish_workspace_formatting(tmp_path, repo):
    (repo / ".github/upstream-base").write_text("invalid\n")
    _git(repo, "commit", "-qam", "bad pin")
    (repo / "shared.ts").write_text("formatted\n")
    result = _run(tmp_path, repo, _step("generate-patch", "Produce patch"))
    assert result.returncode != 0
    assert not (repo / "js-fix.patch").exists()


def test_publish_is_only_on_main_and_generation_remains_read_only():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    generate = workflow["jobs"]["generate-patch"]
    publish = workflow["jobs"]["apply-patch"]
    assert generate.get("permissions", workflow["permissions"]) == {"contents": "read"}
    assert "environment" not in generate
    assert "secrets.APP_PRIVATE_KEY" not in str(generate)
    assert "secrets.JS_AUTOFIX_PR_TOKEN" not in str(generate)
    for ref, fixes, allowed in [
        ("refs/heads/main", "true", True),
        ("refs/heads/main", "false", False),
        ("refs/heads/topic", "true", False),
        ("refs/tags/main", "true", False),
    ]:
        ctx = {
            "github": {"repository": FORK, "ref": ref},
            "needs": {"generate-patch": {"outputs": {"has-fixes": fixes}}},
        }
        assert gha.condition(publish["if"], ctx) is allowed


@pytest.fixture
def github(tmp_path, repo):
    remote = tmp_path / "origin.git"
    _git(repo, "init", "--bare", "-q", str(remote))
    _git(repo, "remote", "add", "origin", remote.as_uri())
    setup = _step("apply-patch", "Define retry for transient GitHub responses")
    result = _run(tmp_path, repo, setup)
    assert result.returncode == 0, result.stderr
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o755)
    gh = tmp_path / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
test -z "${FORK_PR_TOKEN:-}"
echo "$1 $2" >> "$RUNNER_TEMP/calls"
if [[ "$1 $2" != 'pr create' ]]; then test "$GH_TOKEN" = "${EXPECTED_GENERAL:-normal}"; fi
case "$1 $2" in
  "pr list")
    test "${DENY_LIST:-}" != yes
    test "$4" = "$BOT_BRANCH"; test "$6" = main
    rows='[{"number":99,"isCrossRepository":true}]'
    if [[ -n "${OPEN_PR:-}" ]]; then
      rows=$(jq --arg head "$(git rev-parse origin/$BOT_BRANCH)" --argjson auto "${AUTO:-false}" \
        '. + [{number:42, isCrossRepository:false, headRefOid:$head, autoMergeRequest:(if $auto then {} else null end)}]' <<< "$rows")
    fi
    jq -r "${12}" <<< "$rows" ;;
  "pr close") test "$3" = "$OPEN_PR" ;;
  "pr create")
    test "$GH_TOKEN" = "${EXPECTED_CREATOR:-publisher}"
    test "$(git rev-parse origin/$BOT_BRANCH)" = "$(git rev-parse HEAD)"
    test "${DENY_CREATE:-}" != yes || exit 17
    echo "https://github.com/$GITHUB_REPOSITORY/pull/123" ;;
  "pr merge")
    test "$3" = "${EXPECTED_PR:-123}"
    test "$6" = --match-head-commit; test "$7" = "$(git rev-parse origin/$BOT_BRANCH)"
    test "${DENY_MERGE:-}" != yes ;;
  "pr view")
    test "$3" = "$OPEN_PR"
    if [[ "$5" == state,headRefOid ]]; then
      jq -r "$7" <<< "$RECHECK"
    else
      jq -r "$7" <<< "$SUMMARY"
    fi ;;
  "api repos/$GITHUB_REPOSITORY/branches/main") echo "$CURRENT" ;;
  *) exit 15 ;;
esac
""",
    )
    gh.chmod(0o755)
    return tmp_path / "calls"


@pytest.mark.parametrize("repository,client,output,creator", [
    (FORK, "app-id", "installation", "installation"),
    (FORK, "app-id", "", ""),  # A configured App must never fall back to another identity.
    (FORK, "", "normal", "publisher"),
    ("other/project", "app-id", "installation", "installation"),
    ("other/project", "", "normal", "normal"),
])
def test_publication_identity(tmp_path, repo, github, repository, client, output, creator):
    ctx = {
        "github": {"repository": repository, "ref": "refs/heads/main", "token": "normal"},
        "vars": {"APP_CLIENT_ID": client},
        "secrets": {"JS_AUTOFIX_PR_TOKEN": "publisher"},
        "steps": {"app-token": {"outputs": {"token": output}}},
    }
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["apply-patch"]
    environment = "formatter-publication" if repository == FORK else "trusted-automation"
    assert gha.render(job["environment"], ctx) == environment
    general = "normal" if repository == FORK else output
    assert gha.render(_step("apply-patch", CLEANUP)["env"]["GH_TOKEN"], ctx) == general
    step = _step("apply-patch", PUBLISH)
    env = {key: gha.render(value, ctx) for key, value in step["env"].items()}
    assert env["FORK_PR_TOKEN"] == (creator if repository == FORK else "")
    result = _run(
        tmp_path, repo, step, GITHUB_REPOSITORY=repository,
        EXPECTED_GENERAL=general, EXPECTED_CREATOR=creator, **env,
    )
    if creator:
        assert result.returncode == 0, result.stderr
        assert github.read_text().splitlines() == ["pr list", "pr create", "pr merge"]
        assert _outputs(tmp_path) == {"number": "123", "head": _git(repo, "rev-parse", "HEAD")}
    else:
        assert result.returncode != 0
        assert github.read_text().splitlines() == ["pr list"]
        assert not _git(repo, "ls-remote", "origin")
    assert "installation" not in result.stdout + result.stderr


def test_failed_lookup_never_attempts_a_duplicate(tmp_path, repo, github):
    result = _run(
        tmp_path, repo, _step("apply-patch", PUBLISH),
        GH_TOKEN="normal", FORK_PR_TOKEN="publisher", DENY_LIST="yes",
    )
    assert result.returncode != 0
    assert github.read_text().splitlines() == ["pr list"]
    assert not _git(repo, "ls-remote", "origin")


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_identical_rerun_keeps_existing_commit_and_ci(tmp_path, repo, github, enabled):
    old = _git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD^", "-m", "earlier run")
    _git(repo, "push", "-q", "origin", f"{old}:refs/heads/bot/js-autofix")
    result = _run(
        tmp_path, repo, _step("apply-patch", PUBLISH),
        GH_TOKEN="normal", OPEN_PR="42", EXPECTED_PR="42", AUTO=enabled,
    )
    assert result.returncode == 0, result.stderr
    assert github.read_text().splitlines() == (["pr list"] if enabled == "true" else ["pr list", "pr merge"])
    assert _git(repo, "ls-remote", "origin").split()[0] == old
    assert _outputs(tmp_path) == {"number": "42", "head": old}


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_stale_pr_gets_a_new_opened_event_for_fresh_ci(tmp_path, repo, github, state):
    _git(repo, "push", "-q", "origin", "HEAD^:refs/heads/bot/js-autofix")
    result = _run(
        tmp_path, repo, _step("apply-patch", PUBLISH),
        GH_TOKEN="normal", OPEN_PR="42", FORK_PR_TOKEN="publisher", AUTO="true",
        RECHECK=json.dumps({"state": state, "headRefOid": _git(repo, "rev-parse", "HEAD^")}),
    )
    assert result.returncode == 0, result.stderr
    close = ["pr close"] if state == "OPEN" else []
    assert github.read_text().splitlines() == ["pr list", "pr view", *close, "pr create", "pr merge"]
    assert _outputs(tmp_path) == {"number": "123", "head": _git(repo, "rev-parse", "HEAD")}


def test_changed_pr_is_never_closed_or_overwritten(tmp_path, repo, github):
    _git(repo, "push", "-q", "origin", "HEAD^:refs/heads/bot/js-autofix")
    original = _git(repo, "ls-remote", "origin")
    result = _run(
        tmp_path, repo, _step("apply-patch", PUBLISH),
        GH_TOKEN="normal", OPEN_PR="42", FORK_PR_TOKEN="publisher",
        RECHECK=json.dumps({"state": "OPEN", "headRefOid": "a" * 40}),
    )
    assert result.returncode != 0
    assert github.read_text().splitlines() == ["pr list", "pr view"]
    assert _git(repo, "ls-remote", "origin") == original


def test_merge_error_remains_visible(tmp_path, repo, github):
    result = _run(
        tmp_path, repo, _step("apply-patch", PUBLISH),
        GH_TOKEN="normal", FORK_PR_TOKEN="publisher", DENY_MERGE="yes",
    )
    assert result.returncode != 0
    assert github.read_text().splitlines() == ["pr list", "pr create", "pr merge"]
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("credential,denied", [("", ""), ("publisher", "yes")])
def test_missing_or_rejected_credential_stops_before_merge(tmp_path, repo, github, credential, denied):
    result = _run(
        tmp_path, repo, _step("apply-patch", PUBLISH),
        GH_TOKEN="normal", FORK_PR_TOKEN=credential, DENY_CREATE=denied,
    )
    assert result.returncode != 0
    assert github.read_text().splitlines() == (["pr list", "pr create"] if denied else ["pr list"])
    if not credential:
        assert not _git(repo, "ls-remote", "origin")
    assert "publisher" not in result.stdout + result.stderr


@pytest.mark.parametrize(("check", "recheck", "close"), [
    ({"conclusion": "FAILURE"}, "OPEN", True),
    ({"state": "ERROR"}, "OPEN", True),
    ({"conclusion": "TIMED_OUT"}, "MERGED", False),
    ({"state": "FAILURE"}, "MOVED", False),
])
def test_cleanup_only_closes_the_published_head(tmp_path, repo, github, check, recheck, close):
    head = _git(repo, "rev-parse", "HEAD")
    summary = {"state": "OPEN", "headRefOid": head, "mergeable": "MERGEABLE", "statusCheckRollup": [check]}
    after = {"state": recheck, "headRefOid": head}
    if recheck == "MOVED":
        after = {"state": "OPEN", "headRefOid": "a" * 40}
    result = _run(
        tmp_path, repo, _step("apply-patch", CLEANUP), GH_TOKEN="normal", OPEN_PR="42",
        PR_NUM="42", PR_HEAD=head, START_SHA=head, CURRENT=head,
        SUMMARY=json.dumps(summary), RECHECK=json.dumps(after),
    )
    assert result.returncode == 0, result.stderr
    calls = github.read_text().splitlines()
    assert calls.count("pr view") == 2
    assert ("pr close" in calls) == close
