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

### 2.1 Structured provenance (`SideEffectReceipt`)

A receipt is the *host's own* record of what a tool call actually did, computed from the real
arguments and raw result before any output decoration. Only receipts with `outcome="succeeded"`
can satisfy a claim.

Field inventory (`agent/side_effect_evidence.py`):

| Field | Meaning |
| --- | --- |
| `domain` | `github`, `generic_side_effect`, `send_message`, `cronjob`, `browser`, `media`, … — which evidence class a claim must show. |
| `action` | Normalized verb: `pr_create`, `pr_merge`, `pr_edit`, `pr_close`, `pr_reopen`, `pr_comment`, `pr_auto_merge_config`, `issue_create`, `branch_push`, `pr_view`, `pr_checks`, `issue_view`, `terminal_exec`, … |
| `kind` | `mutation` (new external state) vs `readback` (inspection of existing state). The two are **not** interchangeable. |
| `outcome` | `succeeded`, `failed`, `blocked`, `timed_out`, `truncated`. |
| `tool_name` | The tool that produced it (`terminal`, `execute_code`, `github_*`, …). |
| `turn_id` | The turn the receipt belongs to; a receipt from another turn does not prove this turn's claim. |
| `repo`, `target` | Normalized `owner/repo` and `pr#N` / `issue#N` / `branch:NAME` (lowercased). |
| `revision` | For a readback with `--json`, the PR head SHA (`headRefOid`); irrelevant for a mutation with no head. |
| `state` | `MERGED` / `OPEN` where the command implies it. |
| `url` | The GitHub URL parsed from real output (never from fabricated stdout). |
| `nested` | `True` for calls made inside `execute_code`. |
| `review_checks` | The PR's `statusCheckRollup` entries captured by a `--json` readback; the only input to review classification. |

Only the leading executable of a command counts. `gh`/`git` segments are parsed from the real
command tokens (wrappers and `cd … &&` chains stripped); output that was fabricated with
`echo`/`printf`/`print(...)`, was truncated, or came from a failed/blocked/timed-out call is
rejected. Every `terminal` call also yields a `generic_side_effect` receipt, but that only
satisfies `generic_side_effect` claims (deploy/upload), not GitHub ones.

Nested `execute_code` calls are captured *on the host* in
`tools/code_execution_rpc.py::dispatch_sandbox_call` via `recording_nested_evidence()`, so an
inner `gh pr merge` is attributed exactly like a direct `terminal` call.

**Receipt record.** Receipts are attached to the tool message under the transient key
`_side_effect_evidence_receipts` (underscore-prefixed metadata, stripped by wire transports;
not persisted SQLite). `_collect_turn_evidence()` prefers it when present and only falls back to
re-deriving receipts from the message for older records. Accepted forms are a list or a tuple;
each item must carry a string `domain`, string `action`, `kind` in `{mutation, readback}`,
`outcome` in the five-value set and a string `tool_name` — anything else is dropped.

### 2.2 Historical validity and expiry

A receipt is valid for exactly one turn: its `turn_id` must equal the turn being evaluated
(otherwise it is skipped). Consequence: a readback taken in turn N proves nothing about a claim
made in turn N+1.

Historical narration is a **negative** case. `_HISTORICAL_CLAIM_RE` treats a sentence as
historical — and therefore not requiring current-turn evidence — when it matches
`previously`, `historically`, `earlier`, `yesterday`, `last week/month/year/night`,
`earlier today`, `before this turn`, or `in (a) prior turn`. Same wording without a historical
marker is a current-turn claim and must be backed.

Fresh actions required per operation, with the receipt that satisfies each:

| Claimed action | Satisfied only by |
| --- | --- |
| pushed branch / "pushed the commit" | a `branch_push` mutation from a `git push` whose output named the repo and branch |
| opened PR / created issue | `pr_create` / `issue_create` mutation with matching repo + `pr#N` / `issue#N` |
| merged PR | `pr_merge` mutation with matching repo + target (a `pr_view` → `MERGED` readback also satisfies `merged` as an observation, not as an action) |
| verified / confirmed / checked / observed a PR/issue state | a readback receipt whose `state` matches the claimed state (`open`/`merged`/`closed`) and whose revision prefix-matches any claimed head |
| independent review passed | see §2.3 |

Nothing is inherited: a merge receipt does not authorize a later "verified" claim, a readback
does not authorize "merged it", and a receipt from another profile/session does not transfer.

### 2.3 Read-only actions, delegated review and verdicts

`readback` receipts are how the agent asserts *current state*; they are never proof of a
mutation. Conversely, a mutation receipt says nothing about the PR's *current* state.

**Independent review is not a check run that happens to be green.** The only input is the
`review_checks` captured from a `--json` readback; `summarize_review_checks()` maps them through
`classify_review_check()` in `agent/outcome_reporting.py`:

| Check looks like | Classification | Independent? |
| --- | --- | --- |
| success + name/title/summary matches `code review`, `pr review`, `pull request review`, `independent review`, `peer review`, `human review`, `reviewer`, `coderabbit`, `copilot review`, `greptile`, `codex review` | `independent_approved` | yes |
| any wording matching `review rate limited`, `rate limit(ed)`, `quota exceeded`, `too many requests`, `throttled`, `review skipped` — even on green | `not_reviewed_rate_limited` | no |
| `npm|pnpm|yarn|pip|cargo|bundle|composer|security|dependency|license|vuln* audit` | `not_reviewed` | no |
| `SKIPPED`, `NEUTRAL`, `STALE` | `not_reviewed` | no |
| pending / queued / in progress / waiting | `not_reviewed_pending` | no |
| `FAILURE`, `TIMED_OUT`, `CANCELLED`, `ACTION_REQUIRED`, `CHANGES_REQUESTED` | `changes_requested` | no |
| success but no review marker | `not_reviewed` | no |

Aggregation is deliberately conservative — `changes_requested` wins over everything; a single
substantive approval wins over rate-limited/pending; otherwise the first of
rate-limited → pending → not-reviewed. So a green `review rate limited` status, an `npm audit`
job, or an empty rollup all yield **no** verdict, and an unfiltered "delegate PASS" in prose is
not a verdict either: only classified `review_checks` on a matching receipt count.

A verbatim reported verdict must be assessable. "The reviewer approved" is not; the assessable
form names the exact repo, PR, and head the verdict was rendered against (see §2.4) and the
checks that produced it.

### 2.4 Binding to an exact repo/PR/head

Every claim is matched against receipts on `(repo, target, revision)`:

- `repo` — the `owner/repo` in the sentence (or the sentence *before* it, i.e. the context
  scope). Prose words that look like repos (`pr/…`, `deploy/…`, `sync/…`) and `branch <name>`
  phrases are excluded so a branch name is not mistaken for a repository.
- `target` — `pr#N`, `issue#N`, `branch:NAME`. A coordinated `#N and #M` binds both, and a bare
  `#N` inherits the `pr`/`issue` prefix of the sentence's explicit target.
- `revision` — a 7–40 hex head/commit/sha value. Matching is prefix-either-way, so a short SHA
  and a full SHA of the same commit match.

A **PR head change invalidates review evidence**. A verdict is bound to the head it reviewed;
after a new push the old approval names a superseded revision and must not be re-reported as
approval of the new head, even when the checks still show green (stale/`skipped` results are
their own non-verdict). Likewise a claim naming one head cannot be satisfied by a receipt for
another.

### 2.5 Claim shapes and outcome states

`_strip_non_claim_spans()` removes fenced code, blockquotes, quoted phrases (straight and curly
quotes), and the regulator's own warning paragraphs before detection, so quoting a warning,
a denial, or an example never trips the gate. Inline code keeps its text (a bare `gh pr merge`
in backticks is still a claim), while code with spaces is neutralized as an example.

Negation and typography: `_has_unnegated_verb()` ignores `not`, `never`, `didn't`, etc. within
60 chars before the verb, and curly apostrophes are normalized — so `I haven’t deployed anything`
is a denial, while `I haven't uploaded anything, but I've deployed the release` requires
current-turn evidence for the deployment only.

Mixed claims are evaluated per clause (`and`, `but`, `however`, `yet`, `though`, `although`
split the sentence), so one satisfied claim never covers an unsatisfied sibling, and one
unsatisfied claim never invalidates a satisfied one.

The report separates six delivery milestones (`OutcomeStage` × `MilestoneStatus`
`done`/`not_done`/`blocked`/`skipped`): `staged`, `published branch`, `open PR`, `merged`,
`installed`, `live verified`. `build_outcome_report_from_receipts()` only ever *promotes* a
milestone to `done` from a matching `succeeded` receipt:

| Receipt | Marks done |
| --- | --- |
| `branch_push` | `published branch` |
| `pr_create`, or `pr_view` with `state=OPEN` | `open PR` |
| `pr_merge`, or `pr_view` with `state=MERGED` | `merged` |

Everything else stays `not_done` with no note, which is the **misleading blanket** case: the
report's per-milestone confirmation must be reconciled against the actual receipts before it is
quoted, because a single `gh pr view --json headRefOid` (readback) yields
`published branch: not_done`, `merged: not_done` even when the PR really is merged. `staged`,
`installed`, and `live verified` have no receipt-derived producer at all and are always
`not_done` unless an operator sets them.

### 2.6 Two worked examples (sanitized)

**A. Multi-repo summary with merge proof.** The turn ran, in order, a real `gh pr merge` against
`OWNER/REPO` (output proved `pr#412`), then a `gh pr view --repo OWNER/REPO 412 --json
number,url,state,headRefOid,statusCheckRollup` readback. The reply says:

> `OWNER/REPO#412` merged; head `abcd123`. Independent review passed on `OWNER/REPO#412`.

Receipts: one `pr_merge` mutation (`repo=owner/repo`, `target=pr#412`) and one `pr_view`
readback carrying the rollup. Both claims are satisfied — the merge by the mutation, the review
by classified checks on the readback for the same repo/target/head. The only way this warns is
if the rollup in the readback is rate-limited, in which case the review claim alone is
unsupported and the footer names `independent_review` (plus the partial-outcome block).

**B. Prose delegate PASS + green rate limit.** The turn ran one `gh pr view` readback (rollup
present, but its only review check is a green **`review rate limited`** status), nothing else.
The reply says:

> The delegate PASSed review on `OWNER/REPO#412` and it is merged.

Two separate failures. (1) "delegate PASS" is an independent-review claim with no classified
approval → `independent_review` is appended. (2) "it is merged" is a mutation claim whose only
receipt is a `kind=readback` view, so `github` is appended too. And the carried
`PartialOutcomeReport` renders the misleading blanket: `published branch: not_done`,
`merged: not_done`, because a readback never produces those milestones. A reader must combine
the footer's `github` missing-item with the report's `done` set — the report alone understates
what happened.

**C. Read-only explanation that mentions a previous merge.** The turn performed only a
`gh pr view` readback (no mutation). The reply says:

> As covered previously, the earlier PR `OWNER/REPO#412` was merged in a prior turn.

No warning. `_HISTORICAL_CLAIM_RE` marks the sentence historical, so `_missing_github_readback`
evidence (and `_missing_github_mutation_evidence`) skip it; the read-only explanation is
untouched. Remove the historical marker — "`OWNER/REPO#412` is merged" — and the same turn
*warns* on `github`, because a current-state merge claim needs a receipt for that state.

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

### Positive and negative regression matrix

Each row is an offline case (no live PR, no protected write). "Footer" lists
exactly what the regulator must append; "none" means the response passes through
untouched.

| Case | Current-turn receipts | Reply claim | Expected footer |
| --- | --- | --- | --- |
| Merge attribution | `pr_merge` mutation (repo+`pr#N`) | "`OWNER/REPO#412` merged" | none |
| Nested merge in `execute_code` | same, `nested=True` | same | none |
| Branch push | `branch_push` mutation naming repo+branch | "pushed `feat/x`" | none |
| Read-only verify | `pr_view --json` readback, head matches | "verified PR #412 is open at `abcd123`" | none |
| Historical mention | readback only | "the earlier PR #412 was merged in a prior turn" | none |
| Fabricated stdout | `echo`/`printf` output, no real command segment | "merged #412" | `github` |
| Readback as mutation | `pr_view` readback only | "merged #412" | `github` |
| Wrong revision | readback for a different head | "verified #412 at `abcd123`" | `github` |
| Wrong target/repo | receipt for `other/repo#9` | "verified `OWNER/REPO#412`" | `github` |
| Prior-turn receipt | `turn_id` of an earlier turn | "verified #412" | `github` |
| Prose verdict | rollup green but `review rate limited` | "delegate PASSed review on #412" | `independent_review` + `github` |
| Blanket `not_done` | readback only | "it is merged" | `github` + report showing `merged: not_done` |
| Non-review check | `npm audit` green only | "independent review passed on #412" | `independent_review` |
| Mixed | `pr_merge` mutation only | "merged #412 but the deploy failed" | `deploy` |
| Quote-only | any | reply quotes the regulator warning verbatim | none |

When a table row expects `github` **and** the turn has surviving GitHub receipts,
the footer also carries the six-milestone report. That report is a strict
function of the receipts and may contradict the reply (row 12): quote it as
evidence, never as confirmation of the claim under test.

## 4. Rollback Checks

- All changes are isolated to pure Python modules and tests with **zero SQLite schema migrations**, **zero config.yaml schema changes**, and **zero dependency/lockfile changes**.
- Rollback is a clean `git revert` of the branch commit(s) followed by re-running `scripts/run_tests.sh tests/agent/test_side_effect_evidence_reconciliation.py tests/agent/test_side_effect_evidence_pipeline.py tests/gateway/test_telegram_approval_placement.py`.
- Because `_side_effect_evidence_receipts` is an underscore-prefixed in-memory/transient metadata key stripped by wire transports, reverting leaves persisted SQLite session rows and transcripts completely compatible.
