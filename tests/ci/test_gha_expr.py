"""The workflow expression evaluator models format() and string equality as Actions does."""
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from tests.ci import _gha_expr as gha

DOCKER = Path(__file__).resolve().parents[2] / ".github/workflows/docker.yml"


def test_format_substitutes_positional_values():
    assert gha.evaluate("format('Hello {0} {1} {2}', 'Mona', 'the', 'Octocat')", {}) == "Hello Mona the Octocat"
    assert gha.evaluate("format('{1}-{0}-{1}', 'a', 'b')", {}) == "b-a-b"


def test_format_unescapes_doubled_braces():
    assert gha.evaluate("format('{{Hello {0} {1} {2}!}}', 'Mona', 'the', 'Octocat')", {}) == "{Hello Mona the Octocat!}"
    assert gha.evaluate("format('{{0}} {{{0}}}', 'a')", {}) == "{0} {a}"


def test_format_stringifies_values_as_expressions_render_them():
    ctx = {"github": {"event": {"pull_request": {"number": 7}}}}
    assert gha.evaluate("format('{0}|{1}|{2}|{3}', true, null, 7, github.event.pull_request.number)", ctx) == "true||7|7"


def test_format_refuses_an_index_past_its_values():
    with pytest.raises(gha.Unsupported):
        gha.evaluate("format('{0}-{1}', 'a')", {})


@pytest.mark.parametrize(("body", "expected"), [
    ("/preview", True), ("/PREVIEW", True), ("/Preview", True), (" /preview", False), ("/preview\n", False),
    ("see /preview", False), ("/preview please", False), ("https://example.com/preview/x", False), ("", False),
    (None, False),
])
def test_string_equality_ignores_case_and_nothing_else(body, expected):
    # Unlike contains(), `==` compares the whole string: no substring match and no trimming.
    ctx = {"github": {"event": {"comment": {"body": body}}}}
    assert gha.evaluate("github.event.comment.body == '/preview'", ctx) is expected


@pytest.mark.parametrize("template", ["{0", "0}", "{}", "{x}", "{0:D}", "}{0}"])
def test_format_refuses_a_brace_that_is_neither_escaped_nor_a_placeholder(template):
    with pytest.raises(gha.Unsupported):
        gha.evaluate(f"format('{template}', 'a')", {})


def _cache_keys() -> list:
    steps = YAML(typ="base").load(DOCKER.read_text(encoding="utf-8"))["jobs"]["build"]["steps"]
    keys = [step["with"]["cache-to"] for step in steps if "cache-to" in step.get("with", {})]
    assert keys
    return keys


@pytest.mark.parametrize(("event", "expected"), [
    ("pull_request", ""),
    ("push", "type=gha,mode=max,scope=docker-amd64"),
])
def test_docker_yml_cache_key_renders(event, expected):
    ctx = {"github": {"event_name": event}, "inputs": {"release-phase": ""},
           "matrix": {"variant": "slim", "arch": "amd64"}}
    assert [gha.render(key, ctx) for key in _cache_keys()] == [expected] * len(_cache_keys())
