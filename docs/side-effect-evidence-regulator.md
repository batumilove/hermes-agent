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
- **Partial outcome reporting (`agent/outcome_reporting.py`)**:
  - `OutcomeStage`, `MilestoneStatus`, `ReviewStatus`, `classify_review_check()`, `summarize_review_checks()`, `PartialOutcomeReport`, and `format_partial_outcome_report()`.

### Evidence lifecycle: baseline versus acceptance criteria

At `adf1f274b6`, inspect `agent/side_effect_evidence.py` and `agent/outcome_reporting.py` together. The former collects turn evidence and checks claims; the latter classifies checks and formats outcomes. Inspect the delivered answer as well as stored text: the finalizer can append a delivery-only warning. The requirements below describe regression targets, not a claim that every producer or installed version supports them.

**Provenance.** Trace a `SideEffectReceipt` from the trusted tool boundary through finalization. Record the originating turn and tool invocation, domain, action kind, outcome, repository, target, revision and review checks. Distinguish direct terminal results from nested calls captured by the host. Printed JSON, a copied receipt and a child summary are not trusted envelopes. A read of PR state can establish the observed state, not who changed it or when.

**Review.** For each review claim require an independent reviewer identity, execution handle, explicit assessment of the candidate, verdict and findings tied to the exact repository, PR and head SHA. Check tree identity if tree-based assessment is used. Preserve qualifications; a changed head needs reassessment. Do not count an unrelated scan, skipped review, green rate-limit message or prose PASS. In particular, do not assume the baseline consumes delegated verdicts as native review checks.

**Lifetime.** A turn boundary ends eligibility for a new action claim. Historical evidence can describe only its original operation, with retrievable provenance and matching scope. If the source expires or cannot be verified, mark it unverified. Refresh mutable state before asserting it is current. Evaluate each clause separately, including new actions beside quotations or historical text.

**Outcomes.** At this baseline a filtered report can default missing stages to `not_done`. That is not a negative observation. Track staging, branch publication, PR opening, merge, installation and live verification separately per target. Preserve verified stages; use failed only for an observed failure, pending for work known to be outstanding, unverified for missing proof and not applicable for excluded stages. Keep review status separate.

### Sanitized delivery regressions

* A multi-repository summary says “Independent review passed.” A merge readback exists, but the reviewer returned prose and a green check says “Review rate limited.” A warning about review can be justified; a blanket negative merge report is not. Inspect the receipts selected for the footer separately from the complete tool history.
* A diagnostic says “The earlier tool result reported the merge commit.” A GitHub warning on the diagnosis may be a false positive. Replay the whole response, locate the matching clause and compare with a control that adds “I also merged PR #42 just now.” The new assertion still needs proof.

| Regression input | Required behavior |
| --- | --- |
| Successful action and exact trusted receipt | Accept only that action |
| Fabricated completion or copied result | Warn |
| Independent assessed verdict with exact binding | Credit that candidate |
| Rate limit, skipped check or prose alone | No review credit |
| Matched historical record | Report original event only |
| Read-only explanation plus unsupported fresh action | Flag fresh action only |
| Merge verified, review missing | Preserve merge; isolate review gap |
| Swapped repository, PR or revision | Reject mismatched proof |

Run through the real finalizer with isolated fixtures; compare warning categories, target attribution and rendered milestones, not just warning presence.

## 3. Rollout Checks

1. Run targeted offline suites via `scripts/run_tests.sh` (isolated `HERMES_HOME`, no bare `pytest`):
   - `tests/agent/test_side_effect_evidence_attribution.py`
   - `tests/agent/test_side_effect_evidence_reconciliation.py`
   - `tests/agent/test_side_effect_evidence_pipeline.py`
   - `tests/gateway/test_telegram_protected_approval_and_rendering.py`
   - `tests/gateway/test_telegram_approval_placement.py`
   - `tests/gateway/test_approval_delivery_observability.py`
   - `tests/tools/test_protected_instruction_cli_channel.py`
   - `tests/tools/test_code_execution_file_rpc.py`
   - `tests/persistence_sqlite/core/test_side_effect_evidence_roundtrip.py`
2. Run `scripts/run-in-hermes-env python scripts/boundary_lint.py` and `scripts/run-in-hermes-env python scripts/check`.
3. Verify no protected instruction files (`gateway/AGENTS.md`, `tests/AGENTS.md`) were modified.
4. Obtain independent review (not a rate-limited green check) and explicit approval before push, merge, install, or gateway restart.

### Live acceptance after an authorized rollout

Record the installed revision and gateway start time. Confirm the receiving profile
and private topic before testing. Keep message text, account identifiers and raw
logs private.

1. Ask for the current state and head SHA of a known PR. Compare a successful
   `gh pr view NUMBER --repo OWNER/REPO --json number,url,state,headRefOid,mergedAt`
   result with the saved answer and the outgoing Telegram sent record for that
   turn. Expect matching state and head with no missing-evidence warning.
   A read establishes current state only. A claim that this turn merged the PR
   requires its own successful mutation receipt.
2. Follow the [private-topic card check](../skills/autonomous-ai-agents/hermes-agent/references/troubleshooting.md#telegram-approval-buttons-missing-in-a-private-topic).
   Match the diagnostic start, callback and finish by request ID. Record the
   denial separately from the PR result. The inert card cannot establish that
   a protected write timed out.
3. Keep destructive and negative cases offline. Run the attribution and Telegram
   rendering suites above plus `tests/gateway/test_telegram_approval_diagnostic.py`.
   Check direct and nested receipts in list and tuple form, punctuation immediately
   after a repository name, and wrong-revision rejection. A mixed response must
   retain the failed-file notice and exactly one copy of each distinct warning.
   A later response may warn again. Verify timeout wording with synthetic targets
   without retrying any protected write.

Report publication, merge, installation and each live result separately. Record
the reviewed revision and verdict. Skipped and rate-limited reviews provide no
independent verdict even when their checks are green.

## 4. Rollback Checks

- All changes are isolated to pure Python modules and tests with **zero SQLite schema migrations**, **zero config.yaml schema changes**, and **zero dependency/lockfile changes**.
- Rollback is a clean `git revert` of the branch commit(s) followed by re-running `scripts/run_tests.sh tests/agent/test_side_effect_evidence_reconciliation.py tests/agent/test_side_effect_evidence_pipeline.py tests/gateway/test_telegram_approval_placement.py`.
- Because `_side_effect_evidence_receipts` is an underscore-prefixed in-memory/transient metadata key stripped by wire transports, reverting leaves persisted SQLite session rows and transcripts completely compatible.