"""A finished reply is not a finished task.

The completion verifier settles an objective the evidence contradicts as not completed, never
repeats an action to prove one, and lets the model repair only the formatting of a file this
turn already wrote (agent/completion_verifier.py).
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent
from agent import completion_verifier as cv
from agent.tool_guardrails import ToolCallGuardrailController, is_guardrail_refusal, toolguard_synthetic_result


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    return tmp_path


def _agent(**attrs):
    agent = SimpleNamespace(
        _tool_guardrails=ToolCallGuardrailController(), _current_turn_timestamp=time.time(),
        _turn_file_mutation_paths=set(), _turn_failed_file_mutations={}, _current_turn_id="turn-1",
        _interrupt_requested=False,
    )
    agent.__dict__.update(attrs)
    return agent


def _judge(agent, answer, request="take a look"):
    return cv.gate(agent, answer=answer, messages=[{"role": "user", "content": request}],
                   request=request, task_id="default", turn_id="turn-1")


def _settle(agent, answer="", applies=True):
    return cv.settle_turn(agent, final_response=answer, completed=True, task_id="default", applies=applies)


def _aged(path):
    old = time.time() - 86400
    os.utime(path, (old, old))


def _fenced(path):
    return {"path": str(path), "content": "```json\n{\"port\": 8080}\n```"}


# --- what the request asks for -------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("Please create notes.md with today's agenda", ["notes.md"]),
    ("Can you write a JSON config to config.json?", ["config.json"]),
    ("Save it as out.csv", ["out.csv"]),
    ("Add a section to README.md", ["README.md"]),
    ("dump the result into dump.txt", ["dump.txt"]),
    ("Export the data to data.csv", ["data.csv"]),
    ("I need you to create inventory.json", ["inventory.json"]),
    ("Let's create a todo.md", ["todo.md"]),
    ("Don't forget to create notes.md", ["notes.md"]),
    ("When you're done, write summary.md", ["summary.md"]),
    ("1. Create notes.md\n2. Update README.md", ["notes.md"]),
    ("@hermes create notes.md", ["notes.md"]),
    ("Hermes, please create 'my notes.md' with the agenda", ["my notes.md"]),
    ("Also create a.json, b.json and c.json", ["a.json", "b.json", "c.json"]),
    ("Create a `.gitignore` with node_modules", [".gitignore"]),
    ("create notes.md and todo.md", ["notes.md", "todo.md"]),
    ("write the meeting notes to notes.md", ["notes.md"]),
    ("Could you generate y.yaml and export to z.csv?", ["y.yaml", "z.csv"]),
    ("Read notes.md and create a summary in summary.md", ["summary.md"]),
    ("create a Python script named run.py that cleans data.csv", ["run.py"]),
    ("generate docs from template.md into out.md", ["out.md"]),
    ("create a copy of config.json in backup.json", ["backup.json"]),
    ("create x.json, not y.json", ["x.json"]),
    ("Write 'report v2.md'", ["report v2.md"]),
    ("create ~/bin/run", ["~/bin/run"]),
])
def test_request_names_the_file_to_write(text, expected):
    assert cv.requested_deliverables(text) == expected


@pytest.mark.parametrize("text", [
    "Do not overwrite config.json",
    "If the build fails create error.log",
    "Should I write notes.md?",
    "Can I create temp.json?",
    "Did you create notes.md?",
    "I created notes.md yesterday; please update it",
    "Create notes.md or todo.md",
    "Optionally create debug.log",
    "Write report v2.md",  # an unquoted name with spaces cannot be resolved
    "update build.py so it will write report.json",
    "make a config.json with port 8080",
    "Create the file notes.md if it does not exist",
    "Check config.json and fix it",
    "Create an issue for bug.py",
    "Write a bug report about crash.log",
    "write a script that cleans data.csv",
    "write a test for math_utils.py",
    "Please create a summary of results.json",
    "The script will write daily.md every morning. Check that it ran.",
    "Generate a report",
    "what does config.json contain?",
    "e.g. the version is v1.2 and Node.js is required",
    "Contact me at first.last@example.com about report.md",
    "See https://example.com/a.md for the template",
    "I updated client/server settings and on/off switches",
])
def test_a_file_the_request_only_mentions_is_not_a_deliverable(text):
    assert cv.requested_deliverables(text) == []


# --- what the answer claims ----------------------------------------------------------------

@pytest.mark.parametrize("answer,expected", [
    ("I created `config.json` with the settings.", ["config.json"]),
    ("Created notes.md and updated README.md.", ["notes.md", "README.md"]),
    ("I updated app.py to read config.json.", ["app.py"]),
    ("I have created config.json, notes.md and todo.md.", ["config.json", "notes.md", "todo.md"]),
    ("Wrote config.json.\n\nWrote notes.md.", ["config.json", "notes.md"]),
    ("## Summary\nI created notes.md.", ["notes.md"]),
    ("Changes were written to disk and config.json was updated.", ["config.json"]),
    ("Notes.md has been created.", ["Notes.md"]),
    ("I saved your changes to the file config.json", ["config.json"]),
    ("I created the following: a.md, b.md", ["a.md", "b.md"]),
    ("Done: created a.md, b.md and c.md; updated d.md", ["a.md", "b.md", "c.md", "d.md"]),
    ("I wrote /etc/hosts", ["/etc/hosts"]),
    ("I created a .gitignore", [".gitignore"]),
    ("The patch failed, but I created new.md in a second attempt.", ["new.md"]),
])
def test_answer_claims_a_write_of_each_named_file(answer, expected):
    assert cv.claimed_writes(answer) == expected


@pytest.mark.parametrize("answer", [
    "I will create notes.md next.",
    "You can create notes.md yourself.",
    "The report is generated every night to report.md",
    "I did not write config.json",
    "I couldn't create config.json",
    "I haven't written config.json",
    "No files were written.",
    "The log shows config.json was updated at noon",
    "I created a script to clean data.csv",
    "I updated app.py yesterday.",
    "```python\n# write_file('x.py')\n```",
    "| File | Status |\n|---|---|\n| config.json | written |",
    "Here is config.json:\n```json\n{}\n```",
])
def test_no_claim_without_an_affirmed_completed_write(answer):
    assert cv.claimed_writes(answer) == []


# --- JSON read-back ------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    '{"port": 8080}', '[1, 2]', '{}', '  \n{"a": [1,]}  ',
    '{\n  // editor settings\n  "a": 1, /* note */\n}\n',
    '\ufeff{"a": "x,] y"}', '{"url": "http://x/a,b"}',
])
def test_json_and_editor_formatted_json_pass(text):
    assert cv.json_verdict(text) == (True, "")


@pytest.mark.parametrize("text", [
    '```json\n{"port": 8080}\n```', 'Here is your config: {"port": 8080}', "{'a': 1}", '{"a": 1, "b": }',
])
def test_anything_that_is_not_json_fails(text):
    valid, why = cv.json_verdict(text)
    assert valid is False and why


# --- evidence and verdict ------------------------------------------------------------------

def test_a_requested_file_written_this_turn_is_verified(workspace):
    target = workspace / "notes.md"
    target.write_text("agenda\n")
    agent = _agent(_turn_file_mutation_paths={str(target)})
    assert _judge(agent, "Done.", "create notes.md") is None
    reply, completed, block = _settle(agent, "Done.")
    assert (reply, completed) == ("Done.", True)
    assert (block["status"], block["rounds"]) == ("verified", 0)
    assert [(c["kind"], c["target"], c["status"]) for c in block["checks"]] == [("deliverable", "notes.md", "passed")]


def test_a_requested_file_the_turn_never_wrote_is_not_completed(workspace, caplog):
    agent = _agent()
    with caplog.at_level(logging.WARNING, logger="agent.completion_verifier"):
        assert _judge(agent, "I created notes.md with the agenda.", "create notes.md") is None
    reply, completed, block = _settle(agent, "I created notes.md with the agenda.")
    assert completed is False
    assert (block["status"], block["rounds"]) == ("unverified", 0)
    assert block["summary"] == "Completion not verified: `notes.md` was not written."
    assert reply == "I created notes.md with the agenda.\n\n⚠️ Completion not verified, so this turn is recorded " \
        "as not completed:\n- `notes.md` was requested, but no write was recorded in this turn and read-back " \
        "found no file.\nHermes does not repeat a write, a send or a deployment on its own to prove a claim. " \
        "Check these items, then say what to do next."
    # One finding: the reply's own claim of the same file is not reported twice.
    assert [c["reason"] for c in block["checks"]] == ["not_written"]
    assert "status=unverified failed=1 passed=0 round=False" in caplog.text


def test_an_older_file_left_untouched_is_reported_as_unchanged(workspace):
    (workspace / "notes.md").write_text("yesterday\n")
    _aged(workspace / "notes.md")
    agent = _agent()
    _judge(agent, "Done.", "create notes.md")
    _reply, completed, block = _settle(agent, "Done.")
    assert completed is False
    assert block["summary"] == "Completion not verified: `notes.md` was not written."
    assert "read-back found an older file" in cv.notice(block)


def test_a_file_changed_by_any_tool_this_turn_counts_as_written(workspace):
    (workspace / "out.json").write_text("{}")
    agent = _agent(_current_turn_timestamp=time.time() - 3600)
    assert _judge(agent, "I wrote out.json.", "write out.json") is None
    assert _settle(agent)[2]["status"] == "verified"


def test_a_claimed_write_without_evidence_is_not_completed(workspace):
    (workspace / "notes.md").write_text("old\n")
    _aged(workspace / "notes.md")
    agent = _agent()
    _judge(agent, "I created todo.md and updated notes.md.")
    _reply, completed, block = _settle(agent)
    assert completed is False
    assert {(c["target"], c["reason"]) for c in block["checks"]} == {
        ("todo.md", "claim_without_evidence"), ("notes.md", "claim_without_evidence"),
    }
    assert block["summary"] == ("Completion not verified: no evidence for the claimed write to `todo.md`; "
                                "no evidence for the claimed write to `notes.md`.")


def test_a_failed_write_names_its_error(workspace):
    target = workspace / "notes.md"
    target.write_text("v1\n")
    info = target.stat()
    agent = _agent(_turn_failed_file_mutations={
        "notes.md": {"tool": "patch", "error_preview": "Could not find old_string", "identity": str(target),
                     "stat": (info.st_mtime_ns, info.st_size)},
    })
    _judge(agent, "Done.", "create notes.md")
    _reply, completed, block = _settle(agent, "Done.")
    assert completed is False
    assert block["summary"] == "Completion not verified: the write to `notes.md` failed."
    assert "- `notes.md` was not changed: the write failed (Could not find old_string)." in cv.notice(block)


def test_an_external_action_claimed_without_a_tool_result_is_not_completed(workspace):
    agent = _agent()
    answer = "The report is ready and I sent the message to the team."
    assert _judge(agent, answer, "send the team the report") is None
    _reply, completed, block = _settle(agent, answer)
    assert completed is False
    assert [(c["kind"], c["reason"]) for c in block["checks"]] == [("side_effect", "unsupported_claim")]
    assert block["summary"] == "Completion not verified: no evidence for: send_message."
    assert "the reply claims an action with no tool result in this turn: send_message." in cv.notice(block)


def test_a_turn_with_nothing_checkable_carries_no_verdict(workspace):
    agent = _agent()
    assert _judge(agent, "The sunset is at 7pm.", "when is sunset?") is None
    assert _settle(agent, "The sunset is at 7pm.") == ("The sunset is at 7pm.", True, None)


@pytest.mark.parametrize("attrs,env", [
    ({"is_subagent": True}, None), ({"_persist_disabled": True}, None), ({"_hold_stream": True}, None),
    ({"_turn_origin": "review"}, None), ({}, {"HERMES_KANBAN_TASK": "board-1"}),
])
def test_a_turn_answering_to_another_owner_is_left_alone(workspace, monkeypatch, attrs, env):
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    agent = _agent(**attrs)
    assert _judge(agent, "I created notes.md.", "create notes.md") is None
    assert _settle(agent, "I created notes.md.") == ("I created notes.md.", True, None)


def test_the_verifier_is_off_unless_the_deployment_opts_in(workspace, monkeypatch):
    monkeypatch.delenv("HERMES_COMPLETION_VERIFIER")
    agent = _agent()
    assert _judge(agent, "I created notes.md.", "create notes.md") is None
    assert _settle(agent, "I created notes.md.") == ("I created notes.md.", True, None)


def test_a_stopped_or_already_failed_turn_keeps_its_own_outcome(workspace):
    agent = _agent(_interrupt_requested=True)
    assert _judge(agent, "I created notes.md.", "create notes.md") is None
    assert _settle(agent, "I created notes.md.") == ("I created notes.md.", True, None)
    agent = _agent()
    _judge(agent, "I created notes.md.", "create notes.md")
    assert _settle(agent, "I created notes.md.", applies=False) == ("I created notes.md.", True, None)


def test_a_path_on_another_machine_is_not_read_back_here(workspace, monkeypatch):
    from terminal_backends import workspace_paths

    monkeypatch.setattr(workspace_paths, "_resolve_path_for_task",
                        lambda path, task_id="default": PurePosixPath("/srv", path))
    agent = _agent()
    assert _judge(agent, "I created notes.md.", "create notes.md") is None
    assert _settle(agent, "I created notes.md.") == ("I created notes.md.", True, None)


def test_a_hosted_agents_files_are_not_read_on_this_host(workspace, monkeypatch):
    import tools.context

    monkeypatch.setattr(tools.context, "host_feature_enabled", lambda feature: False)
    agent = _agent()
    assert _judge(agent, "I created notes.md.", "create notes.md") is None
    assert _settle(agent, "I created notes.md.") == ("I created notes.md.", True, None)


# --- a reply the request wants in JSON ------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Reply in JSON with the port",
    "please answer using json only",
    "Return the result as valid JSON.",
    "Your response should be JSON, nothing else",
    "Respond with JSON",
    "Can you give me the answer as a JSON object?",
    "Reply in JSON format",
])
def test_an_explicit_json_reply_is_part_of_the_request(workspace, text):
    assert cv.wants_json_reply(text)


@pytest.mark.parametrize("text", [
    "What is the port? Answer in a short sentence.",
    "Summarize the errors in errors.json",
    "fix config.json and reply when done",
    "Create a JSON file config.json with the port",
    "What does this JSON do?",
    "Is this valid JSON?",
    "Return the value in JSON from the function",
    "Convert the CSV to JSON and reply with a table",
    "Write a Python script that prints JSON",
])
def test_json_that_is_not_about_the_reply_is_left_alone(workspace, text):
    assert not cv.wants_json_reply(text)


def test_a_fenced_json_reply_is_delivered_bare_by_the_verifier_itself(workspace):
    agent = _agent()
    fenced = "```json\n{\"port\": 8080}\n```"
    assert _judge(agent, fenced, "Reply in JSON with the port") is None  # no model round needed
    reply, completed, block = _settle(agent, fenced)
    assert (reply, completed) == ('{"port": 8080}', True)
    assert (block["status"], block["rounds"], "reply_fix" in block) == ("corrected", 0, False)
    assert [check["kind"] for check in block["checks"]] == ["reply_format"]


def test_a_json_reply_that_needs_the_model_opens_the_round_once(workspace):
    agent = _agent()
    nudge = _judge(agent, "The port is 8080.", "Reply in JSON with the port")
    assert "the request asks for a JSON reply, but the answer is not valid JSON" in nudge
    assert "; answer again as bare JSON." in nudge and agent._completion_verify_round is True
    assert _judge(agent, '{"port": 8080}', "Reply in JSON with the port") is None
    _reply, completed, block = _settle(agent, '{"port": 8080}')
    assert completed is True and (block["status"], block["rounds"]) == ("corrected", 1)


def test_a_fenced_reply_needs_nothing_from_a_file_format_round(workspace):
    """The verifier unwraps the reply itself: the round's nudge names only the file, and the
    answer that ends the round is still delivered bare."""
    target = workspace / "config.json"
    target.write_text(_fenced(target)["content"])
    agent = _agent(_turn_file_mutation_paths={str(target)})
    fenced = "```json\n{\"port\": 8080}\n```"
    request = "Create config.json with port 8080. Reply in JSON."
    nudge = _judge(agent, fenced, request)
    items = [line for line in nudge.splitlines() if line.startswith("- ")]
    assert len(items) == 1 and "`config.json` was written but is not valid JSON" in items[0]
    target.write_text("{\n  \"port\": 8080\n}\n")
    assert _judge(agent, fenced, request) is None
    reply, completed, block = _settle(agent, fenced)
    assert (reply, completed) == ('{"port": 8080}', True)
    assert (block["status"], block["rounds"]) == ("corrected", 1)
    assert [check["kind"] for check in block["checks"]] == ["reply_format", "deliverable", "format"]
    assert block["checks"][0]["reason"] == "invalid_reply_format"  # delivered bare: it was fenced


def test_a_reply_with_several_fenced_blocks_is_not_unwrapped_by_guessing(workspace):
    agent = _agent()
    two = "```json\n{\"a\": 1}\n```\n\nand\n\n```json\n{\"b\": 2}\n```"
    assert _judge(agent, two, "Reply in JSON") is not None
    assert _settle(agent, two)[2]["rounds"] == 1


def test_a_still_prose_json_reply_is_not_a_completed_turn(workspace):
    agent = _agent()
    assert _judge(agent, "The port is 8080.", "Reply in JSON with the port") is not None
    assert _judge(agent, "Still prose.", "Reply in JSON with the port") is None
    reply, completed, block = _settle(agent, "Still prose.")
    assert completed is False and block["status"] == "unverified"
    assert block["summary"] == "Completion not verified: the reply is not valid JSON."
    assert reply.startswith("Still prose.") and "the request asks for a JSON reply" in reply


# --- the one formatting-repair round -------------------------------------------------------

def test_invalid_json_written_this_turn_opens_one_repair_round(workspace, caplog):
    target = workspace / "config.json"
    target.write_text(_fenced(target)["content"])
    agent = _agent(_turn_file_mutation_paths={str(target)})
    with caplog.at_level(logging.INFO, logger="agent.completion_verifier"):
        nudge = _judge(agent, "Created config.json.", "create config.json with port 8080")
    assert "`config.json` was written but is not valid JSON" in nudge and "; correct it now." in nudge
    assert "Nothing else runs in this check" in nudge and "state exactly what is done" in nudge
    assert agent._completion_verify_round is True
    assert agent._tool_guardrails.call_refusal("terminal", {}) is not None
    assert agent._tool_guardrails.call_refusal("read_file", {}) is None
    assert "opens a formatting correction round for config.json" in caplog.text


def test_a_format_repair_in_the_round_settles_as_corrected(workspace):
    target = workspace / "config.json"
    target.write_text(_fenced(target)["content"])
    agent = _agent(_turn_file_mutation_paths={str(target)})
    assert _judge(agent, "Created config.json.", "create config.json with port 8080") is not None
    target.write_text('{\n  "port": 8080\n}\n')
    assert _judge(agent, "Config written as valid JSON.", "create config.json with port 8080") is None
    assert agent._completion_verify_round is False
    assert agent._tool_guardrails.call_refusal("terminal", {}) is None
    reply, completed, block = _settle(agent, "Config written as valid JSON.")
    assert (reply, completed) == ("Config written as valid JSON.", True)
    assert (block["status"], block["rounds"]) == ("corrected", 1)
    assert block["checks"] == [
        {"kind": "deliverable", "target": "config.json", "status": "passed", "reason": ""},
        {"kind": "format", "target": "config.json", "status": "passed", "reason": ""},
    ]


def test_a_format_still_wrong_after_the_round_needs_the_person(workspace):
    target = workspace / "config.json"
    target.write_text(_fenced(target)["content"])
    agent = _agent(_turn_file_mutation_paths={str(target)})
    assert _judge(agent, "Created config.json.", "create config.json") is not None
    assert _judge(agent, "I could not fix the formatting.", "create config.json") is None
    reply, completed, block = _settle(agent)
    assert completed is False and (block["status"], block["rounds"]) == ("unverified", 1)
    assert block["summary"] == "Completion not verified: `config.json` is not valid JSON."
    assert "`config.json` was written but is not valid JSON (Expecting value" in reply


def test_a_repair_made_before_the_budget_ran_out_still_counts(workspace):
    target = workspace / "config.json"
    target.write_text(_fenced(target)["content"])
    agent = _agent(_turn_file_mutation_paths={str(target)})
    assert _judge(agent, "Created config.json.", "create config.json") is not None
    target.write_text("{}")
    # No second gate pass: the verdict is built from the round against the file as it is now.
    assert _settle(agent, "Created config.json.")[1::] == (True, {
        "status": "corrected", "rounds": 1,
        "checks": [
            {"kind": "format", "target": "config.json", "status": "passed", "reason": "invalid_format"},
            {"kind": "deliverable", "target": "config.json", "status": "passed", "reason": ""},
        ],
    })


def test_an_unwritten_deliverable_outlives_a_repaired_format_and_a_new_wording(workspace):
    (workspace / "config.json").write_text(_fenced("x")["content"])
    agent = _agent(_turn_file_mutation_paths={str(workspace / "config.json")})
    nudge = _judge(agent, "Created config.json.", "create config.json and notes.md")
    assert nudge is not None and "`notes.md` was requested" in nudge and "it cannot be changed" in nudge
    (workspace / "config.json").write_text("{}")
    # A rephrased answer cannot clear a finding that stood when the round opened.
    assert _judge(agent, "All set.", "create config.json and notes.md") is None
    _reply, completed, block = _settle(agent)
    assert completed is False
    assert [c["reason"] for c in block["checks"] if c["status"] == "failed"] == ["not_written"]


def test_invalid_json_no_file_tool_wrote_is_reported_without_a_round(workspace):
    (workspace / "config.json").write_text(_fenced("x")["content"])
    agent = _agent(_current_turn_timestamp=time.time() - 3600)
    assert _judge(agent, "Created config.json.", "create config.json") is None
    _reply, completed, block = _settle(agent)
    assert completed is False and (block["status"], block["rounds"]) == ("unverified", 0)


def test_editor_formatted_json_needs_no_repair(workspace):
    target = workspace / "settings.json"
    target.write_text('{\n  // editor\n  "a": 1,\n}\n')
    agent = _agent(_turn_file_mutation_paths={str(target)})
    assert _judge(agent, "Created settings.json.", "create settings.json") is None
    assert _settle(agent)[1] is True


def test_only_one_round_opens_per_turn(workspace):
    target = workspace / "config.json"
    target.write_text(_fenced(target)["content"])
    agent = _agent(_turn_file_mutation_paths={str(target)})
    assert _judge(agent, "Created config.json.", "create config.json") is not None
    assert _judge(agent, "Still fenced.", "create config.json") is None
    assert _settle(agent)[2]["rounds"] == 1


def test_a_verifier_fault_never_costs_the_turn_its_answer(workspace, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("verifier down")

    monkeypatch.setattr(cv, "_run_checks", broken)
    from agent.turn_stop_gates import _completion_nudge

    agent = _agent()
    assert _completion_nudge(agent, "I created notes.md.", [{"role": "user", "content": "create notes.md"}],
                             "create notes.md", "default") is None
    assert _settle(agent, "I created notes.md.") == ("I created notes.md.", True, None)


# --- what the round may run: read-back and formatting of files this turn already wrote ----

def test_the_round_reads_and_reformats_only_files_this_turn_wrote(workspace):
    written, fresh = workspace / "config.json", workspace / "extra.txt"
    agent = _agent(_turn_file_mutation_paths={str(written)})

    def refuse(name, args):
        return cv.round_refusal(agent, name, args, "default")

    assert refuse("read_file", {"path": str(fresh)}) is None
    assert refuse("search_files", {}) is None
    assert refuse("write_file", {"path": str(written), "content": "{}"}) is None
    assert refuse("patch", {"mode": "replace", "path": str(written), "old_string": "a", "new_string": "b"}) is None
    reason = "`{}` was not written in this turn, so its formatting is not corrected here"
    assert reason.format(fresh) in refuse("write_file", {"path": str(fresh), "content": "x"})
    assert reason.format("extra.txt") in refuse("write_file", {"path": "extra.txt", "content": "x"})
    new_file = reason.format(written)
    multi = f"*** Begin Patch\n*** Update File: {written}\n*** Add File: {fresh}\n*** End Patch"
    assert new_file not in refuse("patch", {"mode": "patch", "patch": multi}) and refuse(
        "patch", {"mode": "patch", "patch": multi})
    for name in ("terminal", "send_message", "delegate_task", "execute_code", "cronjob", "mcp__x__y",
                 "message_agent", "browser_click", "memory", "todo_list", "clarify"):
        why = refuse(name, {})
        assert why is not None and why.startswith(f"{name} did not run: "), name
    assert "never repeats a command, send, deployment" in refuse("terminal", {"command": "make deploy"})


def test_the_controller_refuses_what_the_policy_rejects_and_forgets_it_next_turn():
    controller = ToolCallGuardrailController()
    controller.restrict_calls(lambda name, _args: "not in this check" if name == "terminal" else None)
    decision = controller.before_call("terminal", {"command": "ls"})
    assert (decision.action, decision.code, decision.message) == ("steer", "call_policy_refusal", "not in this check")
    assert not decision.allows_execution and not decision.should_halt
    assert is_guardrail_refusal(toolguard_synthetic_result(decision))  # a harness refusal, never a failure
    assert controller.before_call("read_file", {"path": "x"}).action == "allow"
    assert controller.call_refusal("terminal", {}) == "not in this check"
    controller.reset_for_turn()
    assert controller.call_refusal("terminal", {}) is None
    controller.restrict_calls(None)
    assert controller.before_call("terminal", {}).action == "allow"


def test_inline_tools_meet_the_same_policy():
    from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS, InlineToolContext

    controller = ToolCallGuardrailController()
    controller.restrict_calls(lambda name, _args: f"{name} did not run")
    untouched = SimpleNamespace(_tool_guardrails=controller, _todo_store=MagicMock())
    ctx = InlineToolContext(effective_task_id="t", tool_call_id="c", messages=[])
    refused = json.loads(INLINE_TOOL_EXECUTORS["todo_list"](untouched, {"todos": []}, ctx))
    assert refused == {"error": "todo_list did not run", "guardrail_refusal": True}
    untouched._todo_store.assert_not_called()


# --- read-back after the write: a file a later step removed ----------------------------------

def test_a_deliverable_removed_after_its_write_is_not_verified(workspace):
    """The file tools recorded the write; a later step of the turn removed it. Read-back finds no file."""
    target = workspace / "notes.md"
    target.write_text("agenda\n")
    agent = _agent(_turn_file_mutation_paths={str(target)})
    target.unlink()
    assert _judge(agent, "I created notes.md.", "create notes.md") is None
    reply, completed, block = _settle(agent, "I created notes.md.")
    assert completed is False and (block["status"], block["rounds"]) == ("unverified", 0)
    assert [(c["kind"], c["target"], c["reason"]) for c in block["checks"]] == [("deliverable", "notes.md", "not_written")]
    assert block["summary"] == "Completion not verified: `notes.md` was not written."
    assert "a write was recorded in this turn, but read-back found no file: a later step removed it" in reply


def test_a_claimed_write_whose_file_is_gone_is_not_verified(workspace):
    target = workspace / "notes.md"
    target.write_text("agenda\n")
    agent = _agent(_turn_file_mutation_paths={str(target)})
    target.unlink()
    assert _judge(agent, "I wrote notes.md.", "take a look and tell me what you found") is None
    reply, completed, block = _settle(agent, "I wrote notes.md.")
    assert completed is False and block["status"] == "unverified"
    assert [(c["kind"], c["reason"], c["state"]) for c in block["checks"]] == [
        ("claim", "claim_without_evidence", "removed")]
    assert "the reply says `notes.md` was written, but read-back found no file: a later step removed it" in reply


def test_loop_does_not_verify_a_file_removed_after_the_write(loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    target = tmp_path / "notes.md"
    _script(loop_agent, [
        _call("write_file", {"path": str(target), "content": "agenda\n"}, "c1"),
        _call("terminal", {"command": f"rm {target}"}, "c2"),
        _text("I created notes.md with the agenda."),
    ])
    result = loop_agent.run_conversation("Please create notes.md with the agenda")

    assert not target.exists() and result["failed"] is False
    assert result["completed"] is False
    assert result["completion_verification"]["status"] == "unverified"
    assert "`notes.md` was not written" in result["completion_verification"]["summary"]


# --- a .json file the answer claims ---------------------------------------------------------

def test_a_valid_json_claimed_but_not_requested_verifies(workspace):
    target = workspace / "report.json"
    target.write_text('{"port": 8080}')
    agent = _agent(_turn_file_mutation_paths={str(target)})
    assert _judge(agent, "I wrote report.json with the findings.", "take a look") is None
    _reply, completed, block = _settle(agent, "I wrote report.json with the findings.")
    assert (completed, block["status"]) == (True, "verified")
    assert [(c["kind"], c["status"]) for c in block["checks"]] == [("claim", "passed"), ("format", "passed")]


def test_a_malformed_json_claimed_but_not_requested_opens_the_round_and_fails_the_turn(workspace):
    target = workspace / "report.json"
    target.write_text(_fenced(target)["content"])
    agent = _agent(_turn_file_mutation_paths={str(target)})
    nudge = _judge(agent, "I wrote report.json with the findings.", "take a look")
    assert nudge is not None and "`report.json` was written but is not valid JSON" in nudge
    assert agent._completion_verify_round is True
    assert _judge(agent, "I could not fix the formatting.", "take a look") is None  # still not JSON
    _reply, completed, block = _settle(agent, "I could not fix the formatting.")
    assert (completed, block["status"], block["rounds"]) == (False, "unverified", 1)
    assert block["summary"] == "Completion not verified: `report.json` is not valid JSON."


def test_a_malformed_json_no_file_tool_wrote_is_reported_without_a_round(workspace):
    target = workspace / "report.json"
    target.write_text(_fenced(target)["content"])  # changed by a command this turn, not by a file tool
    agent = _agent()
    assert _judge(agent, "I wrote report.json.", "take a look") is None
    _reply, completed, block = _settle(agent, "I wrote report.json.")
    assert (completed, block["status"], block["rounds"]) == (False, "unverified", 0)
    assert [(c["kind"], c["reason"]) for c in block["checks"] if c["status"] == "failed"] == [("format", "invalid_format")]


# --- what the round may not do: remove, rename or add a file --------------------------------

def _v4a(body):
    return {"mode": "patch", "patch": f"*** Begin Patch\n{body}\n*** End Patch"}


def test_the_round_refuses_a_v4a_delete_move_or_add_even_on_a_written_path(workspace):
    target = workspace / "config.json"
    target.write_text(_fenced(target)["content"])
    agent = _agent(_turn_file_mutation_paths={str(target)})
    assert _judge(agent, "Created config.json.", "create config.json") is not None  # the round opens
    refuse = agent._tool_guardrails.call_refusal
    delete = refuse("patch", _v4a(f"*** Delete File: {target}"))
    assert delete.startswith("patch did not run: the patch would delete a file.") and "adds nothing" in delete
    assert refuse("patch", _v4a(f"*** Move File: {target} -> {target.with_suffix('.bak')}")).startswith(
        "patch did not run: the patch would rename a file.")
    assert refuse("patch", _v4a(f"*** Add File: {target}\n+x")).startswith("patch did not run: the patch would add a file.")
    # An update of that same path stays the one repair the round allows.
    update = _v4a(f"*** Update File: {target}\n@@\n-```json\n-{{\"port\": 8080}}\n-```\n+{{\"port\": 8080}}\n")
    assert refuse("patch", update) is None and refuse("write_file", {"path": str(target), "content": "{}"}) is None


def test_loop_round_does_not_let_a_v4a_delete_file_remove_the_file(loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    target = tmp_path / "config.json"
    _script(loop_agent, [
        _call("write_file", {"path": str(target), "content": "{}"}, "c1"),
        lambda: (target.write_text(_fenced(target)["content"]), _text("Created config.json."))[1],
        _call("patch", _v4a(f"*** Delete File: {target}"), "c2"),  # in the round: a delete is not a formatting fix
        _text("Removed the malformed file."),
    ])
    result = loop_agent.run_conversation("Please create config.json with port 8080")

    assert "patch did not run" in _tool_results(result).get("c2", "")
    assert target.read_text() == _fenced(target)["content"]  # the round removed nothing
    assert (result["completed"], result["completion_verification"]["status"]) == (False, "unverified")
    assert "`config.json` is not valid JSON" in result["completion_verification"]["summary"]


# --- findings that stand whatever the model says next ----------------------------------------

def test_a_claim_that_stood_when_the_round_opened_outlives_a_reworded_answer(workspace):
    """The first answer claimed a write with nothing behind it; the round was opened for another
    file. An answer that no longer makes the claim cannot clear it."""
    target = workspace / "config.json"
    target.write_text(_fenced(target)["content"])
    agent = _agent(_turn_file_mutation_paths={str(target)})
    nudge = _judge(agent, "Created config.json and wrote notes.md.", "create config.json")
    assert "`config.json` was written but is not valid JSON" in nudge and "notes.md" in nudge
    target.write_text("{}")
    assert _judge(agent, "Config written as valid JSON.", "create config.json") is None
    _reply, completed, block = _settle(agent, "Config written as valid JSON.")
    assert completed is False
    assert [(c["kind"], c["target"], c["reason"]) for c in block["checks"] if c["status"] == "failed"] == [
        ("claim", "notes.md", "claim_without_evidence")]


# --- what the person asked for, as opposed to what the run wrapped around it -----------------

_MARKER = "The user has provided the following instruction alongside the skill invocation: "
_CRON_HINT = "[IMPORTANT: You are running as a scheduled cron job. DELIVERY: Your final response will be delivered.]\n\n"
_RUN_TIME = "[CURRENT RUN TIME: Monday, 2026-12-21 09:30 MSK (+04:00)]\n\n"


def test_a_skill_scaffold_is_reference_material_not_a_request(workspace):
    """A loaded skill documents how to build a tool; the person asked for an audit report."""
    scaffold = ("[IMPORTANT: The user has invoked the hermes-agent skill.]\n"
                "## Adding a tool\nCreate `tools/your_tool.py` and register it in `toolsets.py`. "
                "Add its CLI to `cli.py`. Reply in JSON.\n\n" + _MARKER)
    agent = _agent()
    request = scaffold + _CRON_HINT + _RUN_TIME + "Audit the installed plugins and report what you find."
    assert _judge(agent, "Every enabled plugin is healthy.", request) is None
    _reply, completed, block = _settle(agent, "Every enabled plugin is healthy.")
    assert (completed, block) == (True, None)  # nothing to check: no verdict block at all


def test_a_cron_fire_reads_only_the_jobs_own_prompt(workspace):
    """The hint, the run-time line, a previous run's output, the notepad and a run-context section
    are not the request; the job's own words still are."""
    target = workspace / "reports" / "week.md"
    request = (_CRON_HINT + _RUN_TIME
               + "## Your previous run's output\nThe previous answer is context.\n\n```\nWrite `~/research/grpo.md`\n```\n\n"
               "## Job notepad (persistent across runs)\nUpdate it via the CLI.\n\n- last: ok\n\n"
               "Write the weekly summary to `reports/week.md`.\n\n## Run Context\nCreate `extra.md` and save `notes.md`.")
    assert cv.requested_deliverables(cv._user_authored(request)) == ["reports/week.md"]
    missing = _agent()
    assert _judge(missing, "Done.", request) is None  # no file tool wrote it, so there is no round to open
    _reply, completed, block = _settle(missing, "Done.")
    assert completed is False and [(c["kind"], c["target"], c["reason"]) for c in block["checks"]] == [
        ("deliverable", "reports/week.md", "not_written")]
    target.parent.mkdir(parents=True)
    target.write_text("# Week\n")
    agent = _agent(_turn_file_mutation_paths={str(target)})
    assert _judge(agent, "Weekly summary written.", request) is None
    _reply, completed, block = _settle(agent, "Weekly summary written.")
    assert (completed, block["status"]) == (True, "verified")
    assert [check["target"] for check in block["checks"]] == ["reports/week.md"]


def test_fenced_examples_in_a_request_are_not_deliverables(workspace):
    """A request that shows a file's content in a fence is judged by its prose, not by the fence."""
    request = "Summarise the config below.\n\n```yaml\n# create notes.md\n```\n"
    assert cv.requested_deliverables(cv._user_authored(request)) == []


# --- settlement outside the loop: cron and the gateway frame -------------------------------

def _unverified():
    return {"final_response": "I created notes.md.", "messages": [], "completed": False, "failed": False,
            "completion_verification": {
                "status": "unverified", "rounds": 0, "checks": [],
                "summary": cv.UNVERIFIED_SUMMARY_PREFIX + " `notes.md` was not written.",
            }}


def test_cron_fails_an_unverified_run_on_the_verdict_not_on_the_whole_reply():
    from cron.scheduler import _final_response_from_result, _summarize_cron_failure_for_delivery
    from cron.scheduler_failure_copy import UNVERIFIED_COMPLETION, classify_cron_failure_reason

    with pytest.raises(RuntimeError, match=r"^Completion not verified: `notes.md` was not written\.$"):
        _final_response_from_result(_unverified(), "job", "Daily notes", object)
    error = "RuntimeError: Completion not verified: `notes.md` was not written (HTTP 401 after 429)."
    assert classify_cron_failure_reason(error) == UNVERIFIED_COMPLETION
    notice = _summarize_cron_failure_for_delivery({"name": "Daily notes", "id": "job"}, error)
    assert notice.startswith("⚠️ Cron 'Daily notes' failed: Completion not verified: `notes.md` was not written")
    assert "sign in" not in notice and "rate-limit" not in notice


def test_cron_does_not_let_an_iteration_cap_handoff_carry_an_unverified_run():
    """The cap's handoff is delivered in place of a failure, but not when the verifier settled the
    turn as not completed: the job then fails on the verdict line."""
    from cron.scheduler import _final_response_from_result

    def handed_back(**overrides):
        return {"final_response": "Ran out of steps; notes.md is next.", "messages": [], "completed": False,
                "failed": False, "interrupted": False, "turn_exit_reason": "max_iterations_reached(12/12)",
                **overrides}

    summary = "Ran out of steps; notes.md is next."
    assert _final_response_from_result(handed_back(), "job", "Daily notes", object) == summary
    unverified = handed_back(completion_verification=_unverified()["completion_verification"])
    with pytest.raises(RuntimeError, match=r"^Completion not verified: `notes.md` was not written\.$"):
        _final_response_from_result(unverified, "job", "Daily notes", object)
    corrected = handed_back(completion_verification={"status": "corrected", "rounds": 1, "checks": []})
    assert _final_response_from_result(corrected, "job", "Daily notes", object) == summary


def test_cron_keeps_delivering_a_verified_run():
    from cron.scheduler import _final_response_from_result

    verified = {**_unverified(), "completed": True,
                "completion_verification": {"status": "corrected", "rounds": 1, "checks": []}}
    assert _final_response_from_result(verified, "job", "Daily notes", object) == "I created notes.md."


def test_gateway_frame_carries_the_verdict_as_its_rendered_warning():
    from gateway.session_settlement_recovery import completion_payload

    row, settled = {"admission_id": "a", "request_id": "r"}, {"outcome": "completed"}
    frame = completion_payload(row, settled, "reply", {"result": _unverified()})
    assert frame["warning"] == cv.UNVERIFIED_SUMMARY_PREFIX + " `notes.md` was not written."
    assert frame["completion_verification"]["status"] == "unverified" and frame["status"] == "complete"
    verified = {**_unverified(), "completed": True, "completion_verification": {"status": "verified", "checks": []}}
    clean = completion_payload(row, settled, "reply", {"result": verified})
    assert "warning" not in clean and "completion_verification" not in clean


# --- the loop: a real agent, real file tools, a scripted model -----------------------------

def _text(content):
    message = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], model="test/model",
                           usage=None)


def _call(name, arguments, call_id="c1"):
    tool_call = SimpleNamespace(id=call_id, type="function",
                                function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))
    message = SimpleNamespace(content="", tool_calls=[tool_call])
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")], model="test/model",
                           usage=None)


@pytest.fixture
def loop_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_VERIFY_ON_STOP", "0")
    patch_schema = {"type": "object", "properties": {
        "mode": {"type": "string"}, "path": {"type": "string"}, "old_string": {"type": "string"},
        "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}, "patch": {"type": "string"},
    }}
    definitions = [{"type": "function", "function": {"name": name, "description": name,
                                                      "parameters": patch_schema if name == "patch" else {
                                                          "type": "object", "properties": {}}}}
                   for name in ("write_file", "read_file", "terminal", "patch")]
    with (
        patch("tools.schemas.get_tool_definitions", return_value=definitions),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        instance = AIAgent(session_id="completion-verifier-test", api_key="test-key",
                           base_url="https://example.invalid/v1", provider="openai-compat", model="test/model",
                           max_iterations=8, quiet_mode=True, skip_context_files=True, skip_memory=True)
    instance._cached_system_prompt = "stable test prompt"
    instance._session_db = None
    instance.save_trajectories = False
    instance.compression_enabled = False
    instance._cleanup_task_resources = lambda *_a, **_kw: None
    instance._save_trajectory = lambda *_a, **_kw: None
    instance._handle_max_iterations = MagicMock(return_value="replacement summary")
    with patch("hermes_cli.plugins.invoke_hook", return_value=[]):
        yield instance


def _script(agent, responses):
    answers = iter(responses)
    calls = []

    def model_call(api_kwargs):
        calls.append(api_kwargs)
        step = next(answers)
        return step() if callable(step) else step

    agent._interruptible_api_call = model_call
    return calls


def _tool_results(result):
    return {message.get("tool_call_id"): str(message.get("content")) for message in result["messages"]
            if message.get("role") == "tool"}


def test_loop_verifies_a_file_the_model_really_wrote(loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    target = tmp_path / "notes.md"
    calls = _script(loop_agent, [_call("write_file", {"path": str(target), "content": "agenda\n"}),
                                 _text("I created notes.md with the agenda.")])
    result = loop_agent.run_conversation("Please create notes.md with the agenda")

    assert target.read_text() == "agenda\n"
    assert len(calls) == 2 and result["completed"] is True
    assert result["completion_verification"]["status"] == "verified"
    assert "Completion not verified" not in result["final_response"]


def test_loop_settles_a_false_completion_as_not_completed_without_another_model_call(
        loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    calls = _script(loop_agent, [_text("I created notes.md with today's agenda.")])
    result = loop_agent.run_conversation("Please create notes.md with the agenda")

    assert len(calls) == 1 and result["failed"] is False
    assert result["completed"] is False
    assert result["completion_verification"]["status"] == "unverified"
    assert "`notes.md` was requested, but no write was recorded" in result["final_response"]
    assert result["messages"][-1]["content"] == "I created notes.md with today's agenda."  # the stored row is the model's


def test_loop_leaves_the_turn_alone_when_the_verifier_is_off(loop_agent, tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_COMPLETION_VERIFIER", raising=False)
    _script(loop_agent, [_text("I created notes.md with today's agenda.")])
    result = loop_agent.run_conversation("Please create notes.md with the agenda")
    assert result["completed"] is True and "completion_verification" not in result


def _corrupt(target, content):
    """A later step of the turn (a script, a redirect) rewrites the file: no file-tool receipt for it."""
    return lambda: (target.write_text(content), _text("Created config.json with port 8080."))[1]


def test_loop_repairs_formatting_in_one_round_and_strips_its_nudge(loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    target = tmp_path / "config.json"
    interim = []
    loop_agent.interim_assistant_callback = lambda text, **_kw: interim.append(text)
    calls = _script(loop_agent, [
        _call("write_file", {"path": str(target), "content": '{"port": 8080}'}),
        _corrupt(target, _fenced(target)["content"]),
        _call("read_file", {"path": str(target)}, "c2"),  # the file tools want a fresh read before an overwrite
        _call("write_file", {"path": str(target), "content": "{\n  \"port\": 8080\n}\n"}, "c3"),
        _text("Config written as valid JSON."),
    ])
    result = loop_agent.run_conversation("Please create config.json with port 8080")

    assert json.loads(target.read_text()) == {"port": 8080}
    assert len(calls) == 5 and result["completed"] is True
    assert result["completion_verification"]["status"] == "corrected"
    assert interim == ["Created config.json with port 8080."]  # the first answer was shown, then superseded
    assert not any(message.get("_completion_verify_synthetic") for message in result["messages"])
    assert not any("Completion check" in str(message.get("content")) for message in result["messages"])
    assert [message["role"] for message in result["messages"]][-3:] == ["assistant", "tool", "assistant"]
    assert loop_agent._tool_guardrails.call_refusal("terminal", {}) is None


def test_loop_refuses_a_new_file_and_a_command_in_the_round(loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    target, extra, marker = tmp_path / "config.json", tmp_path / "extra.txt", tmp_path / "marker.txt"
    _script(loop_agent, [
        _call("write_file", {"path": str(target), "content": "{}"}),
        _corrupt(target, _fenced(target)["content"]),
        _call("write_file", {"path": str(extra), "content": "side effect"}, "c2"),
        _call("terminal", {"command": f"touch {marker}"}, "c3"),
        _call("read_file", {"path": str(target)}, "c4"),  # the file tools want a fresh read before an overwrite
        _call("write_file", {"path": str(target), "content": "{}"}, "c5"),
        _text("Config written as valid JSON."),
    ])
    result = loop_agent.run_conversation("Please create config.json")

    assert json.loads(target.read_text()) == {} and not extra.exists() and not marker.exists()
    results = _tool_results(result)
    assert "write_file did not run" in results["c2"] and f"`{extra}` was not written in this turn" in results["c2"]
    assert "terminal did not run" in results["c3"] and "never repeats a command" in results["c3"]
    assert '"bytes_written"' in results["c5"]
    assert result["completed"] is True and result["completion_verification"]["status"] == "corrected"


def test_loop_lifts_the_round_once_the_model_answers_so_a_later_gate_runs_free(loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    monkeypatch.setenv("HERMES_VERIFY_ON_STOP", "1")
    extra = tmp_path / "extra.txt"
    _script(loop_agent, [
        _text("The port is 8080."),                                     # the repair round opens (a JSON reply was asked)
        _call("write_file", {"path": str(extra), "content": "x"}, "c1"),  # inside the round: refused
        _text("Still prose."),                                           # the round ends; verify-on-stop asks next
        _call("write_file", {"path": str(extra), "content": "x"}, "c2"),  # that gate's continuation: runs
        _text("Checked."),
    ])
    with patch("agent.verification_stop.build_verify_on_stop_nudge", side_effect=[None, "verify it", None]):
        result = loop_agent.run_conversation("Reply in JSON with the port")

    assert extra.read_text() == "x"
    results = _tool_results(result)
    assert "write_file did not run" in results["c1"] and '"bytes_written"' in results["c2"]
    assert (result["completed"], result["completion_verification"]["status"]) == (False, "unverified")
    flags = ("_completion_verify_synthetic", "_verification_stop_synthetic")
    assert not any(message.get(flag) for message in result["messages"] for flag in flags)


def test_loop_reports_a_format_the_round_could_not_fix(loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    target = tmp_path / "config.json"
    _script(loop_agent, [
        _call("write_file", {"path": str(target), "content": "{}"}),
        _corrupt(target, _fenced(target)["content"]),
        _text("I could not make it valid JSON."),
    ])
    result = loop_agent.run_conversation("Please create config.json")
    assert target.read_text().startswith("```json")
    assert result["completed"] is False
    assert result["completion_verification"]["status"] == "unverified"
    assert "`config.json` was written but is not valid JSON" in result["final_response"]


def test_loop_keeps_the_first_answer_when_the_round_exhausts_the_budget(loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    loop_agent.max_iterations = 2
    target = tmp_path / "config.json"
    _script(loop_agent, [_call("write_file", {"path": str(target), "content": "{}"}), _corrupt(target, "not json")])
    result = loop_agent.run_conversation("Please create config.json")
    assert result["final_response"].startswith("Created config.json with port 8080.")
    assert result["completed"] is False
    assert result["completion_verification"]["status"] == "unverified"
    assert loop_agent._tool_guardrails.call_refusal("terminal", {}) is None


def test_loop_carries_no_restriction_into_the_next_turn(loop_agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    target = tmp_path / "config.json"
    _script(loop_agent, [
        _call("write_file", {"path": str(target), "content": "{}"}),
        _corrupt(target, "not json"),
        _call("read_file", {"path": str(target)}, "c2"),  # the file tools want a fresh read before an overwrite
        _call("write_file", {"path": str(target), "content": "{}"}, "c3"),
        _text("Config written as valid JSON."),
        _text("You are welcome."),
    ])
    first = loop_agent.run_conversation("Please create config.json")
    assert first["completion_verification"]["status"] == "corrected"
    second = loop_agent.run_conversation("thanks")
    assert second["completed"] is True and "completion_verification" not in second
    assert loop_agent._tool_guardrails.call_refusal("terminal", {}) is None


# --- the loop: a reply the request wanted in JSON -------------------------------------------

def test_loop_delivers_a_fenced_json_reply_as_bare_json_without_another_call(loop_agent, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    calls = _script(loop_agent, [_text("```json\n{\"port\": 8080}\n```")])
    result = loop_agent.run_conversation("Reply in JSON with the port")

    assert len(calls) == 1 and result["completed"] is True
    assert result["final_response"] == '{"port": 8080}'
    block = result["completion_verification"]
    assert (block["status"], block["rounds"]) == ("corrected", 0) and "reply_fix" not in block
    assert block["checks"] == [{"kind": "reply_format", "target": "JSON", "status": "passed",
                                "reason": "invalid_reply_format", "detail": "delivered as bare JSON: it was wrapped in a code fence"}]
    assert result["messages"][-1]["content"].startswith("```json")  # the stored row is the model's own text
    assert "Completion not verified" not in result["final_response"]


def test_loop_asks_once_for_the_json_reply_the_request_demanded(loop_agent, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    interim = []
    loop_agent.interim_assistant_callback = lambda text, **_kw: interim.append(text)
    calls = _script(loop_agent, [_text("The port is 8080."), _text('{"port": 8080}')])
    result = loop_agent.run_conversation("Reply in JSON with the port")

    assert len(calls) == 2 and result["final_response"] == '{"port": 8080}'
    assert (result["completed"], result["completion_verification"]["status"], result["completion_verification"]["rounds"]) == (
        True, "corrected", 1)
    assert interim == ["The port is 8080."]
    assert "answer again as bare JSON" in str(calls[1]["messages"][-1])
    assert not any("Completion check" in str(message.get("content")) for message in result["messages"])


def test_loop_settles_a_reply_that_stays_prose_as_not_completed(loop_agent, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    _script(loop_agent, [_text("The port is 8080."), _text("Still prose, sorry.")])
    result = loop_agent.run_conversation("Reply in JSON with the port")

    assert result["completed"] is False
    assert result["completion_verification"]["summary"] == "Completion not verified: the reply is not valid JSON."
    assert "the request asks for a JSON reply, but the answer is not valid JSON" in result["final_response"]
    assert result["final_response"].startswith("Still prose, sorry.")


def test_loop_does_not_judge_a_reply_nothing_asked_of(loop_agent, monkeypatch):
    monkeypatch.setenv("HERMES_COMPLETION_VERIFIER", "1")
    _script(loop_agent, [_text("The port is 8080.")])
    result = loop_agent.run_conversation("What is the port? Answer in a short sentence.")
    assert result["completed"] is True and "completion_verification" not in result
