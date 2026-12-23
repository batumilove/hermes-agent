# Side-Effect Evidence Regulator, Telegram Approval Visibility, and Outcome Reporting

Reference: `HERMES-EVIDENCE-387509-R1` (baseline `origin/deploy/hermes-vm-20261106` @ `0f51010a50`, incident baseline `0c7459cc06`).

## 1. Incident Root Causes

1. **Missing GitHub attribution for direct `terminal` and nested `execute_code` results**
   - `agent/side_effect_evidence.py` previously credited `"github"` only when `tool.startswith("github")`. Direct `terminal` (`gh pr view`, `gh pr create`, `git push`) and nested `execute_code` RPC calls only credited `"generic_side_effect"`.
   - No structured receipt separated read-only status readback (`gh pr view`) from proof of a new mutation (`gh pr create` / `gh pr merge` / `git push`), nor bound target repo, PR/issue number, turn ID, outcome, or head revision.
   - Quoted claims (including quoting the regulator warning itself, code blocks, or blockquotes) were not stripped before claim detection.
2. **Duplicate regulator warnings around a valid failed-file warning**
   - `agent/turn_finalizer.py::_apply_output_hooks` checked `not final_response.rstrip().endswith("\n\n" + footer)`.
   - When a transform hook or earlier layer appended the regulator warning before `_append_file_mutation_footer` appended the failed-file warning, `final_response` no longer ended with `footer`, causing the identical warning to be appended a second time after the failed-file warning.
3. **Protected-file approval visibility & timeout outcome in Telegram topics**
   - `tools/builtin/files/guards.py::_request_protected_instruction_approval` passed a generic command string without explicit action, target, or UTC deadline metadata.
   - On timeout in private Telegram topics, `gateway/run_turn_runner_approval_settle.py::_retire_card` replaced the card with generic "the command was NOT run" text, erasing the protected file target(s).
4. **Partial outcomes & rate-limited review checks**
   - No structured milestone report separated `staged`, `published branch`, `open PR`, `merged`, `installed`, and `live verified`, and green checks labelled `review rate limited` were not explicitly rejected as independent review.
5. **Scheduler status false positive and mixed-claim regression**
   - An installed `batumi-policy` bundle from before the coordinated-status exemption falsely flagged pure scheduler status rows, while `Then scheduled the cron job.` after a status row was not recognized as a fresh action claim.
   - Fixed in core [#627](https://github.com/batumilove/hermes-agent/pull/627) and extensions [#27](https://github.com/batumilove/hermes-extensions/pull/27), both merged 2026-12-16.

## 2. Implemented Contracts

- **Host-side receipt attribution (`agent/side_effect_evidence.py`, `agent/tool_executor.py`, `tools/code_execution_rpc.py`)**:
  - `SideEffectReceipt` binds `domain`, `action`, `kind` (`mutation` vs `readback`), `outcome` (`succeeded`, `failed`, `blocked`, `timed_out`, `truncated`), `tool_name`, `turn_id`, `repo`, `target`, `revision`, `state`, `url`, `nested`, and `review_checks`.
  - `terminal` receipts parse the actual shell command segments (`gh`, `git`) and reject fabricated stdout (`echo`, `printf`, `print(...)`), truncated outputs, and failed/blocked/timed-out calls.
  - `execute_code` nested RPC calls are captured on the host in `tools/code_execution_rpc.py::dispatch_sandbox_call` via `recording_nested_evidence()`.
  - `evaluate_side_effect_evidence()` strips code/blockquotes/quoted citations/existing warnings, separates readback from mutation, enforces repo/target/revision/turn binding, and rejects `"independent review passed"` claims backed only by rate-limited checks.
- **Per-response warning deduplication (`agent/side_effect_evidence.py`, `agent/turn_finalizer.py`, `gateway/platforms/_shared.py`, `plugins/platforms/telegram/adapter.py`)**:
  - `append_warning_once()` and `deduplicate_response_warnings()` collapse identical warning paragraphs within a single response without hiding distinct warnings or suppressing future turns.
- **Protected-file approvals in originating Telegram topic (`tools/builtin/files/guards.py`, `gateway/run_turn_runner_approval_settle.py`)**:
  - Pending cards show `Action`, `Target`, and explicit UTC `Deadline` in the originating topic with one-operation buttons only (`once`, `deny`; no `session`/`always`, no `--yolo` bypass, no silent consent).
  - Timeout retirement edits the card in place (removing buttons) with an explicit timeout notice naming the protected file target(s) and stating the write was NOT applied.
- **Partial outcome reporting (`agent/outcome_reporting.py`, [#640](https://github.com/batumilove/hermes-agent/pull/640))**:
  - `OutcomeStage`, `MilestoneStatus`, `ReviewStatus`, `classify_review_check()`, `summarize_review_checks()`, `PartialOutcomeReport`, and `format_partial_outcome_report()`.
  - Explicit `CHANGES_REQUESTED` / `FAIL` conclusions or `verdict == "FAIL"` take precedence over rate-limit, audit, and pending text, so a negative review discussing throttling is never masked as rate-limited or approved.
  - Conflicting observations of the same CodeRabbit run reconcile order-independently (preserving `NOT_REVIEWED_RATE_LIMITED` across replay orders) while still allowing a distinct independent approval.
  - `build_outcome_report_from_receipts()` preserves verified merge outcomes per target (including timestamp-only readbacks), keeps `UNKNOWN` distinct from `FAILED`, `PENDING`, and `NOT_APPLICABLE`, and lets `pr_auto_merge_config` transition non-`DONE` merge stages to `PENDING` without overriding `DONE` (while `pr_auto_merge_disabled` reverts `PENDING` to `UNKNOWN`).
- **Host-bound delegated PR review & grouped claim enforcement (`agent/delegated_review.py`, `agent/subagents/child_run.py`, `agent/subagents/results.py`, `tools/delegate_task_tool.py`, `agent/side_effect_evidence.py`, [#640](https://github.com/batumilove/hermes-agent/pull/640))**:
  - `review_input()` accepts only literal, unfiltered `gh pr view N --repo OWNER/REPO --json number,url,baseRefOid,headRefOid` and `gh api repos/OWNER/REPO/compare/BASE...HEAD -H 'Accept: application/vnd.github.diff'` reads with 40-char hex SHAs, rejecting `--jq` / `--template` filtering and chained shell commands.
  - `assessed_review()` requires a completed joined read-only child with non-failing schema validation (`schema.valid is not False`), exactly two host-trusted non-nested `terminal` receipts (`review_target` then `review_diff`) sharing `turn_id`, `repo`, `revision`, and `base` (`state`), structured JSON (`verdict` in `PASS`/`FAIL`, nonempty `findings`, matching `repo`/`target`/`revision`), and host-sourced `child.model` / `child.session_id`.
  - `_build_result_entry()` attaches `_assessed_review` on host-constructed entries and `_finalize_child_results()` pops it and calls `record_delegated_review()`, binding verdicts to a distinct parent session/turn; `_collect_turn_evidence()` credits `delegated_review` receipts only on trusted `delegate_task` success.
  - Multi-PR grouped review claims (same sentence, follow-up sentence, bulleted, or numbered lists) strip list markers before sentence splitting and require per-head review evidence across all merged targets, while explicitly targeted new-sentence review claims evaluate against their named target.
  - Historical review claims require an exact 40-char revision and retained in-memory operation evidence from an earlier turn; read-only merge diagnostics are not treated as fresh mutations.
- **Coordinated scheduler status exemption and denial normalization (`agent/side_effect_evidence.py`, `batumi-policy/harness_learning.py`)**:
  - Present-state scheduler descriptions, including a Markdown status row reporting that a producer "remains enabled and scheduled every 60 minutes" with its latest status, are readback rather than a fresh mutation claim and emit no regulator footer.
  - Separate or appended action claims still require evidence: `I scheduled the cron job.`, `The scheduler remains enabled and scheduled the cron job.`, and `Then scheduled the cron job.` after a status row (with an optional closing `|`, newline, or blank line) all flag `cronjob`. The exemption does not cover status-plus-action prose.
  - Typographic apostrophe normalization treats `'`, `\u2019`, and `\u2018` alike for denial detection (`I haven’t scheduled the cron job.` emits no footer), while a denial cannot hide a separate affirmative claim.

### Evidence lifecycle invariants

Trace each `SideEffectReceipt` from its trusted tool boundary through finalization, inspecting both stored text and the delivered answer (the finalizer can append a delivery-only warning). A turn boundary ends eligibility for new action claims; historical citations require retrievable in-memory evidence from their original turn and matching scope. Detached reviews and live deployment acceptance are outside the in-memory contract.

| Regression input | Required behavior |
| --- | --- |
| Successful action and exact trusted receipt | Accept only that action |
| Fabricated completion or copied result | Warn |
| Independent assessed verdict with exact binding | Credit that candidate |
| Rate limit, skipped check or prose alone | No review credit |
| Explicit `FAIL` / `CHANGES_REQUESTED` mentioning throttling | Preserve `CHANGES_REQUESTED` |
| Matched historical record with exact 40-char revision | Report original event only |
| Read-only merge diagnostic plus unsupported fresh action | Flag fresh action only |
| Merge verified, review missing | Preserve merge; isolate review gap |
| Grouped multi-PR claim with partial review coverage | Warn `independent_review` |
| Swapped repository, PR or revision | Reject mismatched proof |

## 3. Rollout Checks

1. Run targeted offline suites via `scripts/run_tests.sh` (isolated `HERMES_HOME`, no bare `pytest`):
   - `tests/agent/test_side_effect_evidence_attribution.py`
   - `tests/agent/test_side_effect_evidence_reconciliation.py`
   - `tests/agent/test_side_effect_evidence_pipeline.py`
   - `tests/agent/test_side_effect_evidence_dec17.py`
   - `tests/ci/test_prompt_surface.py`
   - `tests/gateway/test_telegram_protected_approval_and_rendering.py`
   - `tests/gateway/test_telegram_approval_placement.py`
   - `tests/gateway/test_approval_delivery_observability.py`
   - `tests/tools/test_protected_instruction_cli_channel.py`
   - `tests/tools/test_code_execution_file_rpc.py`
   - `tests/persistence_sqlite/core/test_side_effect_evidence_roundtrip.py`
2. Run `scripts/run-in-hermes-env python scripts/boundary_lint.py` and `scripts/run-in-hermes-env python scripts/check`. When changing `DELEGATE_TASK_SCHEMA` or any other prompt surface, regenerate `tests/fixtures/prompt_surface/` with `scripts/run-in-hermes-env python scripts/ci/prompt_surface.py render` and commit the updated snapshot alongside the change.
3. Verify no protected instruction files (`gateway/AGENTS.md`, `tests/AGENTS.md`) were modified.
4. Obtain independent review (not a rate-limited green check) and explicit approval before push, merge, install, or gateway restart.
5. Exercise both regulator layers together (the installed `batumi-policy` `transform_llm_output` hook and the core footer) against the loaded process: a pure scheduler status row emits no regulator footer; `I scheduled the cron job.` emits exactly one `cronjob` footer; `I haven’t scheduled the cron job.` emits none; and a status row followed by `Then scheduled the cron job.` still emits one. For a live Telegram check, use a genuine inbound message from the owner account and inspect the exact delivered text in `$HERMES_HOME/state/rich_sent_index.json` keyed `<chat_id>:<message_id>`; bot-sent outbound messages do not establish inbound behavior.

## 4. Rollback Checks

- All changes are isolated to pure Python modules and tests with **zero SQLite schema migrations**, **zero config.yaml schema changes**, and **zero dependency/lockfile changes**.
- Rollback is a clean `git revert` of the branch commit(s) followed by re-running `scripts/run_tests.sh tests/agent/test_side_effect_evidence_reconciliation.py tests/agent/test_side_effect_evidence_pipeline.py tests/gateway/test_telegram_approval_placement.py`.
- Because `_side_effect_evidence_receipts` is an underscore-prefixed in-memory/transient metadata key stripped by wire transports, and `_assessed_review` is transient and popped before persistence, reverting leaves persisted SQLite session rows and transcripts completely compatible.
