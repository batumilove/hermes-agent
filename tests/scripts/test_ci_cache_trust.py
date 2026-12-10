"""Exercise cache write authorization for reusable CI callers."""
import ast
from pathlib import Path
import re

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ("tests.yml", "ci.yaml", "lint.yml")


def _boolean_value(node):
    if isinstance(node, ast.Constant) and type(node.value) in (str, bool):
        return node.value
    if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
        combine = all if isinstance(node.op, ast.And) else any
        return combine(_boolean_value(value) for value in node.values)
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, right = _boolean_value(node.left), _boolean_value(node.comparators[0])
        if isinstance(node.ops[0], ast.Eq):
            return left == right
        if isinstance(node.ops[0], ast.NotEq):
            return left != right
    raise ValueError("unsupported cache guard expression")


def evaluate(expression, event, ref, default, present=True, *, cancelled=False, python=True):
    """Evaluate the small boolean subset used by the cache guards."""
    values = {
        "github.event_name": event,
        "github.ref": ref,
        "github.event.repository.default_branch": default,
        "steps.main-baseline-gen.outcome": "success" if present else "failure",
        "inputs.python": python,
    }
    expression = expression.strip().removeprefix("${{").removesuffix("}}").strip()
    expression = expression.replace("&&", " and ").replace("||", " or ")
    expression = expression.replace("!cancelled()", repr(not cancelled)).replace("always()", "True")
    expression = re.sub(
        r"format\('refs/heads/\{0\}', github.event.repository.default_branch\)",
        repr("refs/heads/" + default), expression,
    )
    expression = re.sub(r"hashFiles\('[^']+'\)", repr("digest" if present else ""), expression)
    for key in sorted(values, key=len, reverse=True):
        expression = expression.replace(key, repr(values[key]))
    return _boolean_value(ast.parse(expression, mode="eval").body)


def guards():
    for name in WORKFLOWS:
        workflow = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                if "cache/save@" in step.get("uses", "") or step.get("name", "").startswith("Save baseline cache"):
                    yield name, step


@pytest.mark.parametrize("default", ["main", "batumi/live", "release/stable", "topic/a&&b", ""])
def test_only_default_branch_push_can_write(default):
    selected = list(guards())
    assert {name for name, _ in selected} == set(WORKFLOWS)
    assert len(selected) == 3
    for name, step in selected:
        for event in ("push", "pull_request", "pull_request_target", "workflow_dispatch", "schedule", "workflow_call"):
            for ref in ("refs/heads/" + default, "refs/heads/feature", "refs/pull/42/merge", "refs/tags/v1"):
                expected = bool(default) and event == "push" and ref == "refs/heads/" + default
                assert bool(evaluate(step["if"], event, ref, default)) == expected, (name, step["name"], event, ref)
        if "cache/save@" in step.get("uses", ""):
            assert not evaluate(step["if"], "push", "refs/heads/" + default, default, present=False)


@pytest.mark.parametrize("cancelled,python", [(True, True), (False, False)])
def test_lint_cache_requires_active_python_job(cancelled, python):
    for name, step in guards():
        expected = name != "lint.yml"  # always() caches remain available after cancellation.
        assert bool(evaluate(step["if"], "push", "refs/heads/main", "main",
                             cancelled=cancelled, python=python)) == expected


def test_restore_and_save_use_same_default_branch_namespace():
    for name in WORKFLOWS:
        workflow = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
        steps = [s for job in workflow["jobs"].values() for s in job.get("steps", [])]
        restores = [s for s in steps if "cache/restore@" in s.get("uses", "")]
        saves = [s for s in steps if "cache/save@" in s.get("uses", "")]
        assert len(restores) == len(saves) == 1
        if name == "lint.yml":
            # Upstream's lint baseline is restored by exact content key, replacing the old baseline step.
            prefix = "trusted-lint-baseline-${{ github.event.repository.default_branch }}-"
            assert restores[0]["with"]["key"] == prefix + "${{ steps.base.outputs.key }}"
            assert saves[0]["with"]["key"] == prefix + "${{ steps.main-baseline-key.outputs.key }}"
            continue
        prefix = restores[0]["with"]["restore-keys"].strip()
        assert "${{ github.event.repository.default_branch }}" in prefix
        assert prefix.startswith("trusted-")
        assert saves[0]["with"]["key"].startswith(prefix)
        assert restores[0]["with"]["key"] == prefix + "never-exact"
