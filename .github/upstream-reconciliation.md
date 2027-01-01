# Reconciliation checks

Fetch official upstream separately before checking patch ownership. The CI job verifies
the canonical base and passes the same trusted ref to the manifest resolver, which
resolves it before fetching any missing import proof:

```sh
git fetch --no-tags https://github.com/NousResearch/hermes-agent.git main:refs/remotes/upstream/main
python scripts/check --full --base "$(cat .github/upstream-base)"
python scripts/check_fork_delta.py --official-tip refs/remotes/upstream/main
scripts/run_tests.sh tests/scripts/test_upstream_sync_workflow.py tests/scripts/test_check_fork_delta.py tests/scripts/test_fork_provenance_v2.py tests/scripts/test_fork_check_base.py tests/scripts/test_ci_workflow.py
```

The tests use disposable Git remotes to exercise linear and squash landings, rewritten
history, missing or mismatched receipts and malformed ownership records. A rejected
batch must not change the remote refs. Patch entries require nonempty paths and tests.

After a base update, compare each proposed claim removal against the fork's
current upstream pin again. Check both the Git mode and the blob ID. Keep any
claim whose path has diverged again, then check the full ownership map.

For document and Photon dependency updates, run the tests listed under
`high-severity-dependency-remediation`. Keep the document lock and sandbox
pins aligned, regenerate the skill pages, and exercise both cached interpreters
and PDF stamping. Test Photon with a clean sidecar install so the selector and
Open Graph checks run. The lock must include the registry `domutils` release
behind the local adapter. Copy the adapter into both the Docker build and the
read-only mirror until the selector consumers support the new API directly.

Before changing component pins, run `python scripts/run_batumi_contracts.py --locked-components`
against the proposed lock with read access to both repositories. This fetches the
exact revisions into a temporary directory and runs their Insights, bounded restart and gateway diagnostics
suites without enabling plugins or installing a controller.

## Merge holds on draft reconciliation PRs

A draft `sync(upstream)` PR can carry an explicit merge hold in its body. The hold
names the verification still owed and is intentional: do not enable auto-merge, do
not supersede the batch with a newer import, and do not treat an open draft across
runs as stale. Record the verification evidence in the PR body and lift the hold
there before normal required checks and review decide landing. Worked example:
[#717](https://github.com/batumilove/hermes-agent/pull/717) held the reconciliation
through `c73b0bd33bd9` pending portable Pillow-fix verification
(`GHSA-rr9w-vmjp-9cg9`) and cross-architecture native bundle proof; after all four
PM Bundle targets (`linux-x64`, `linux-arm64`, `darwin-arm64`, `darwin-x64`) passed
and the hold was cleared in the PR body, it was squash-landed as `d21744893` on
2026-12-27.

## Daily sync and conflict recovery

The daily job runs at 03:17 UTC. GitHub can start it several hours late. Check
the event, head SHA and preparation step in the Actions run before diagnosing a
missed schedule. A push to `main` refreshes an existing review. With no open
batch it exits successfully before fetching upstream.

If preparation reports conflicts, identify the current `main`, the accepted
`.github/upstream-base` and the official commit to import. Reconcile the whole
range in an isolated checkout. Preserve the prior accepted source, create a new
immutable source for the resolved tree and publish a linear import followed by
its version-2 receipt. Keep the receipt out of the source tree. Check that the
catalog matches upstream and that the proposed squash reproduces the review tree.

Run `scripts/check_fork_delta.py` from a checkout of the candidate. Its
`--head` option selects the history to check, but the manifest, base and
receipt come from the working tree. A checkout of an earlier batch can
produce a projected-tree mismatch even when the new receipt is correct.
Use the same checkout for a simulated squash only if its tree is identical.

When CI requires a repair on a hand-built review, keep the old source ref.
Commit the revised projection on top of the published review and write a new
receipt against a fresh immutable source. Push the new source and the
fast-forward review update atomically. Check both the new head and a simulated
squash. A receipt from an earlier commit cannot authenticate a changed squash.

After landing, verify the new pin and source on `main`. When there is no open
review or active preparation, one manual dispatch of `upstream-sync.yml` can
exercise the same preparation as the schedule. Verify either the up-to-date
result against the official tip or the new draft, its source and its receipt.
Leave the draft for the next review.

The fork's base includes the upstream [Pillow correction](https://github.com/python-pillow/Pillow/commit/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08).
Check the [source prerequisites](../apps/docs/content/en/getting-started/installation.md#prerequisites)
on a clean machine. The PM override must retain the Git revision online and select
the locked version from a staged wheelhouse offline. Exercise screenshot resizing
with browser-harness, which still specifies Pillow 13.0.0.

Before lifting the merge hold on a reconciliation, verify the locked release or
equivalent portable fix on each supported architecture. A source build on a
developer Mac can link to Homebrew even when an offline install succeeds. On a
Mac without the build libraries, run the following with the staged bundle's
interpreter and repeat after an offline environment rebuild. Verify the
dependency scan on the same review head. Retire the Git pin when fixed release
wheels cover the supported targets and the browser integration passes.

```sh
"$BUNDLE_PYTHON" -I - <<'PY'
from io import BytesIO
from PIL import Image

for codec in ("JPEG", "PNG", "WEBP"):
    data = BytesIO()
    Image.new("RGB", (12, 6)).save(data, format=codec)
    data.seek(0)
    with Image.open(data) as image:
        image.load()
        assert image.format == codec and image.size == (12, 6)
PY
```

The documents extra and all four sandbox installers use pypdf 7.4.2. The
first release that fixes GHSA-vxwm-8m4v-3m2w is 7.2.0. Check selection with an
older reader in the cache and verify that underlays and overlays preserve
the original page content. Build the test interpreter with the documents
extras so the PDF and Office scripts exercise the installed libraries.
Office skips PDF export with an outdated reader and keeps the other
requested formats available. On a failed sandbox upgrade, check the
installation error and retry before running a helper. The shared cache
keeps working generations for callers already using them. Once those
callers have finished, remove only superseded generations you own after
confirming that the active symlink points elsewhere.

```sh
python -m pm.build_env --source . --group dev --group test --extra documents --extra documents-pdf --out .venv-docs-test
HERMES_PYTHON="$PWD/.venv-docs-test/bin/python" scripts/run_tests.sh skills/productivity/pdf/tests/test_pdf_skill.py skills/productivity/microsoft-office/tests/test_report_export.py
```

Photon's four Cheerio dependencies still expect the domutils 3 API. A
[local adapter](../plugins/platforms/photon/sidecar/README.md#selector-compatibility)
keeps domutils 4.1.2 in the lock and restores the selector predicate. Run
the installed checks after copying the sidecar into a read-only image or
a writable profile mirror.

Exercise the combined behavior with the focused regressions below.

```sh
scripts/run_tests.sh -j 3 tests/hermes_cli/test_goal_loop_rotation_race.py tests/hermes_cli/test_sdk_wrappers.py tests/agent/test_side_effect_evidence_pipeline.py
scripts/run_tests.sh -j 3 tests/gateway/test_abandoned_turn_*.py tests/gateway/test_post_response_delivery.py tests/gateway/test_fallback_chain_reload.py tests/gateway/test_lifecycle_observer_transitions.py tests/agent/test_turn_usage_receipt_route.py
scripts/run_tests.sh -j 3 tests/ci/test_repo_guard_checks.py tests/scripts/test_supply_chain_import_scan.py tests/scripts/test_catalog_upstream_import.py tests/ci/test_prompt_surface.py
scripts/run_tests.sh -j 3 tests/hermes_cli/test_web_server_files.py tests/hermes_cli/test_web_server_fs.py tests/hermes_cli/test_web_server_media_proxy_redirects.py
scripts/run_tests.sh -j 3 tests/hermes_cli/test_sdk_extensions.py tests/hermes_cli/test_sdk_jonny_sdk_contracts.py tests/hermes_cli/test_sdk_oauth.py
scripts/run_tests.sh -j 3 tests/gateway/test_session_client_env.py tests/gateway/test_api_server_active_work_drain.py tests/gateway/test_worker_scope_memory.py tests/gateway/test_systemd_scope_memory.py
scripts/run_tests.sh -j 2 tests/gateway/test_api_run_if_busy.py tests/gateway/test_runner_startup_failures.py
scripts/run_tests.sh tests/gateway/test_command_discovery.py tests/gateway/test_session_hello.py tests/hermes_cli/test_web_server_session_relay.py
scripts/run_tests.sh tests/tools/test_browser_use_harness.py tests/pm/test_pip_check.py tests/test_packaging_metadata.py
pnpm install --frozen-lockfile --ignore-scripts
scripts/run_tests.sh tests/plugins/platforms/photon/test_sidecar_paths.py tests/skills/test_document_env_blocks.py
npm --prefix plugins/platforms/photon/sidecar ci --ignore-scripts
npm --prefix plugins/platforms/photon/sidecar ls domutils --all
npm --prefix plugins/platforms/photon/sidecar audit --audit-level=moderate
pnpm --dir tests-js exec vitest run security-lock-floors.test.ts css-what-compat.test.mjs
nix build .#pnpm-deps --no-link
```

## Restart controller migration

Use the included `hermes update` for ordinary deployments. For separately authorized
bounded restarts, follow `scripts/bounded-restart/README.md` at the locked hermes-ops
commit. Install and verify the reviewed release with the gateway's PM interpreter
before retiring the built-in controller on a host. Check for unfinished transactions
and keep their original controller bytes and manifests available for recovery.
Older skill recipes invoking `python -m hermes_cli.bounded_restart` are obsolete.
For new transactions use the installed release and its printed SHA-256. Never
reuse a manifest sealed for the old module with the new executable.

The ops Linux workflow retains the pre-migration runtime for source parity.
After removing the module, the local locked suite skips those source comparisons
and still exercises the controller, installer and current gateway evidence writer.

# Upstream reconciliation through 953163d0e1c3, 2027-01-01

This batch advances the upstream base from `2cd152806c37567255992932755499694ee45f0d`
to `953163d0e1c3c9210b0eabad24cb8311418c4707` (8,984 commits) in a dedicated
isolated workspace. The merge conflicted on 207 paths. Resolutions keep the fork's
least-privilege workflow permissions and free-runner labels, plugin and desktop
contracts, delivery/ownership checks, and provider and session fixes while taking
upstream's new compaction structure and dependency pins.

The upstream compaction refactor moved the compression implementation under
`agent/compaction/**` and retired rotating-mode compaction in favor of always
in-place compaction. Fork deltas were ported to the new module destinations and
re-pinned where required; the obsolete fork `agent/compression_facade.py` and the
rotation-specific `tests/agent/test_compression_adopted_history_dedup.py` were
removed. The upstream index-backed settled admission scan supersedes the fork
`settled-admission-scan` patch, so its manifest entry, DDL constant/index and
superseded test were removed. The dropped `cron.jobs_output` import and orphaned
`cron/jobs_output.py` were removed with it.

Imported reachable workflows use free runners; the newly imported
`desktop-release-light.yml` is normalized and covered by
`fork-free-runner-labels`, and `stable-release.yml` keeps the Light feed
publication fix for empty ready arrays. The lockfile's duplicate patched
dependencies were normalized, its Nix hash recomputed in Docker Nix, and the
prompt-surface fixture regenerated for the merged source. All workflow YAML files
parse, targeted regression suites pass, and the fork delta ownership and trusted
function/boundary checks are run against the final tree before publication.

# Upstream reconciliation through c73b0bd33bd9, 2026-12-22

This batch advances the upstream base from `6d7a800b0cf3aa68c07c38bc4683a0481af95a0f`
to `c73b0bd33bd93e90d6bc113550aabd2707196305` (760 commits). Sixty-one paths
needed conflict resolution. Keep the immutable source branch named in the review
reachable after the squash; each import revision has a separate version-2 receipt.

The conflict resolutions preserve the fork's delivery and worker ownership checks,
session recovery, operator controls, desktop actions, and fallback episode reset.
Upstream removed the failed-file-edit reply footer and its ledger; the opt-in
completion verifier now keeps that evidence inside `agent/completion_verifier.py`
and reports failed writes without appending a footer. The verifier's own notice
still backticks bare paths so the gateway cannot auto-attach protected files.
Continuity effects keep their local task-resolved path identity. The conversation
loop keeps its recovery-watchdog phase helper in `agent/model_wait.py`.

The ACP in-process server is removed upstream; the fork no longer claims
`acp_adapter/session.py` or its close test in the patch manifest. The prompt
surface fixtures were regenerated from the merged tool schemas. Upstream's
low-value test cleanup removes several gateway and CLI tests; the fork's
topic-recovery and reconnect flake fixes are retained where they remain useful.
The state-and-sqlite contract drops the removed `test_session_handoff.py` entry;
handoff behavior remains covered by the gateway and authority suites.

The batch also carries the dependency repairs that keep the required lockfile
scan green: pypdf 7.4.2 in the documents extra, lock and sandbox installers;
domutils 4.1.2 behind the Photon selector adapter; and the parse5 8.1.1
catalog snapshot. The fork's SDK tests import the plugin CLI registration
module, the browser-harness test exercises the installed Pillow, and the
gateway lifecycle tests keep their explicit legacy-session and cleanup
assertions.

Exercise the affected boundaries with these suites, then run the daily workflow
on main and verify the recorded base or the newly prepared draft.

```sh
scripts/run_tests.sh tests/scripts/test_upstream_sync_workflow.py tests/scripts/test_check_fork_delta.py tests/scripts/test_fork_provenance_v2.py tests/scripts/test_fork_check_base.py tests/scripts/test_ci_workflow.py
scripts/run_tests.sh tests/agent/test_completion_verifier.py tests/agent/test_side_effect_evidence_attribution.py tests/agent/test_file_mutation_bookkeeping.py tests/gateway/test_telegram_protected_approval_and_rendering.py
scripts/run_tests.sh tests/persistence_sqlite/authority/test_continuity_effects.py tests/gateway/test_shutdown_kill_off_loop.py tests/gateway/test_api_server_active_work_drain.py tests/agent/test_tool_executor_checkpoint_paths.py
scripts/run_tests.sh tests/gateway/test_status.py tests/gateway/test_telegram_network.py tests/gateway/test_telegram_network_reconnect.py tests/gateway/test_telegram_text_batching.py tests/gateway/test_whatsapp_connect.py
scripts/run_tests.sh tests/gateway/test_shutdown_forensics.py tests/gateway/test_shutdown_executor_quiesce.py tests/gateway/test_session_store_prune.py tests/hermes_cli/test_kanban_core_functionality.py tests/hermes_cli/test_plugins.py
scripts/run_tests.sh tests/ci/test_prompt_surface.py tests/gateway/test_systemd_scope_memory.py tests/gateway/test_worker_scope_memory.py tests/agent/test_turn_usage_log_line.py tests/agent/test_turn_usage_receipt_route.py
```

# Upstream reconciliation through 6d7a800b0cf3, 2026-12-21

This batch brings in 170 commits after `db230aed6d41`. Eight files needed
conflict resolution. Check the following behavior on the next import.

- Gateway shutdown fences every pool in upstream's `GATEWAY_POOLS` under
  the same lock and drains them against one deadline before closing session
  databases. Turn setup can identify unmodified store calls for its own
  pool. Other store calls keep the fork's detached worker behavior.
- Adding a criterion checks the goal round and clears the rejection count
  in the same save. A stale editor cannot overwrite a replacement goal
  with the same title. Judge evidence uses upstream's truncation helper.
- The read-only launch checks cover `update --check-state-compat`,
  `gateway status` and cron inspection. Stop hooks still leave pending
  completion to a later launch.
- Change detection reads the first compare page and passes rename and
  status fields to the upstream classifier. At 300 files it runs all
  standard lanes. The desktop repeat job uses the same hosted runner
  and checkout as the core job.

Use the PM test environment without installing the project's launcher.
An installed launcher can add its directory to the beginning of a child
process's PATH. On macOS, capture the gateway environment at the launchd
job boundary before system service probes run.

```sh
scripts/run_tests.sh tests/gateway/test_executor_pool_isolation.py tests/gateway/test_session_store_lock_off_io_wave2c.py tests/gateway/test_gateway_command_dispatch_minimal.py
scripts/run_tests.sh tests/gateway/test_session_client_env.py tests/hermes_cli/test_gateway_runtime_ensure.py tests/hermes_cli/test_update_state_compat.py
scripts/run_tests.sh tests/gateway/test_session_control_subgoal_guard.py tests/hermes_cli/test_goal_rejected_claims.py
scripts/run_tests.sh tests/ci/test_detect_changes_compare.py tests/ci/test_update_ci_routing.py tests/ci/test_desktop_core_deflake.py
```

# Upstream reconciliation through db230aed6d41, 2026-12-21

After #691 landed, the next 39 commits introduced an overlap in
`js-tests.yml`. Upstream's TypeScript cache used a shard number. The fork
runs typechecks only in the `other` lane, alongside four isolated UI lanes.
Only `other` restores build info. It saves a new entry on successful non-PR
runs. The coverage receipts, full CI static guards and full CI Ruff check
remain in place. Local `scripts/check` now defaults to the affected files.
Use `--full` for reconciliation and keep the verified upstream comparison.

The pinned terminal backend bundle still uses the fork's
`ctx.register_environment_backend` interface. New providers use upstream's
`ctx.register_terminal_environment_provider`. Before retiring the old registry,
verify the replacement component pin with the old interface absent. Rehearse
the upgrade and rollback in an isolated profile. Back up local provider edits
separately. A native upgrade can preserve data while replacing an edited
provider. Reapplying the pinned component bundle can replace both the provider
and its data, even with activation disabled. A source update does not require
a bundle reinstall. Compare the installed files, plugin metadata and local
edits with the intended component pin before any separate migration.

Exercise the cache policy and lane coverage with these commands.

```sh
scripts/run_tests.sh tests/ci/test_cache_write_scopes.py tests/ci/test_js_tests_vitest_history.py tests/ci/test_ui_required_results.py
node --test .github/scripts/ui-sharding.test.mjs .github/scripts/ui-discovery.test.mjs
pnpm --dir tests-js exec vitest run run-tsrs.test.mjs
```

# Upstream reconciliation through 389370cbe100, 2026-12-21

The daily job stopped on merge conflicts after #681 landed at
`4250b5172ce3d1979dbc5e5b087c48da6bc1c51d`. This batch advances the upstream
base from `02b8f3353462c1c459ea987b9c665aba91518ca3` to
`389370cbe1003618a6dbf48fff8bb5cc24d8e119` (257 commits). Keep the immutable
source branch named in the review reachable after the squash. Each import
revision has a separate version-2 receipt.

The 17 conflict resolutions preserve the fork's delivery and worker ownership
checks, session recovery, operator controls and desktop actions. Stop interrupts
the worker and holds the queue before waiting for storage. Restart recovery
must leave that generation stopped even if the caller is cancelled. The queue
test waits for the tracked write before checking SQLite. Response accounting
retains the context engine lock and uses the session and task captured when
totals were committed. Only the aggregator's usage feeds context estimates.
The ledger also records advisor usage. The plugin catalog is unchanged.

The live control socket now passes optional portal parameters to the status
builder. Its regression test blocks the underlying status read and verifies
that the gateway loop can release the reader before the request completes.

The fork pins electron-builder 27.0.0-alpha.17 with dotenv-expand 13. An empty
`WIN_CSC_LINK` can take a certificate from `electron-builder.env`. The packaging
tests compare the resolver to the installed builder and require signing tools
before validation or launch in that case. The signing code is unchanged.

MCP utility calls acquire the RPC lock before registering for teardown.
Keeping the tracking scope inside the lock preserves that order and lets the
next upstream batch add per-call HTTP diagnostics before lock acquisition.

In addition to the reconciliation checks above, exercise the affected boundaries
with these suites, then run the daily workflow on main and verify the recorded
base or the newly prepared draft. A push with no open batch skips preparation.

```sh
scripts/run_tests.sh tests/gateway/test_session_queue_hold.py tests/persistence_sqlite/authority/test_model_resumption.py
scripts/run_tests.sh tests/gateway/test_control_socket_status_io.py tests/gateway/test_control_socket_portal_drain.py
scripts/run_tests.sh tests/tools/test_mcp_dispatch_recovery.py
scripts/run_tests.sh tests/agent/test_moa_usage_and_context.py tests/agent/test_context_engine_usage_teardown.py tests/agent/test_codex_usage_ledger_parity.py
pnpm --dir apps/desktop exec vitest run --project electron scripts/prepare-packaging-tools.test.mjs scripts/run-electron-builder.test.mjs
```

# Upstream reconciliation candidate, 2026-12-21

This candidate combines fork `main` at `04e2ca055dc5872f7c5227dfe6399babc2187353` with
official upstream `02b8f3353462c1c459ea987b9c665aba91518ca3`, advancing the recorded base
from `0769d6c829d9d38e21cc2e1c7c16a8ee185181ec`. The immutable source records the official
parent; the linear review import carries the same tree and a version-2 receipt in a separate
commit. Keep the source ref reachable after the review lands.

The fork's `main` delta since the previous base is reconciled with the upstream changes,
including the controller's non-generated batch ownership check (#675), the contributor
email map (#676), Telegram gateway test documentation (#677), completion verification
before a turn settles (#678), and the contributor email guidance (#684).
The verifier retains #686, which excludes skill reference material and injected
cron context when identifying the files the user requested. A cron run that the
verifier marks as unverified now includes the verdict and warning in the completion
event (#688). The managed worker test from #690 checks the same verdict
in the saved receipt and completion event, with a successful turn as the control.
Retained fork contracts include the bounded off-loop startup resume (its async
scheduler is now awaited by the authorization mixin and recovery tests),
bounded ACP shutdown, never-inline delegation capacity refusal, and goal/blocker verification
semantics. Upstream now pins `browser-harness==0.1.16` with compatible Pillow metadata, so
the fork's vendored `0.1.13+hermes.1` wheel and `pm/vendor/` are retired. The pnpm
dependency hash is refreshed for the upstream lockfile. The WhatsApp bridge uses the
matching upstream manifest and lockfile. For source checkouts the verified release
is v1.0.8, an annotated upstream tag on the history leading to this batch. Make
its tag object, release commit and immutable source available before the offline
version check so plugin compatibility uses the correct release.

The candidate also carries the PM generation permission fix from #680. A refused
manual cron run settles its unstarted execution and restores only the matching claim.
A delegation whose withdrawal is uncertain retains its original owner. Telegram
approval retries carry the original audience. A goal awaiting a reply requires a new
human message. Delivery recovery and read-only operator queries use the persistence
admin interface, so the live-store import guard needs no exception. The dashboard
ties the Persistent option to the current model lookup. Switching profiles hides
the previous grant immediately, even if the old catalog request finishes late.

The plugin identity test caches parsed versions by manifest text for each plugin.
Every case still scans its own installation. The case count and timeout are unchanged.

Local validation covered the reconciliation suites, goal and delegation tests, gateway
recovery and session authority tests, completion verifier tests, persistence holder and
profile-state tests, `scripts/boundary_lint.py --check`, and
`scripts/check_fork_delta.py --official-tip 02b8f3353462c1c459ea987b9c665aba91518ca3`.

# Upstream reconciliation candidate, 2026-12-13

This candidate combines fork `main` at `463bbd8f2156` (including #569) with
official `7927b03e7f8790966cdc82a7cc921fbb63342622`, 2,264 commits beyond
`a484ba0bd9e7`. The immutable source records the official parent. The linear
review import carries the same tree and a version-2 receipt in a separate
commit. Keep the source ref reachable after the review lands.

## Fork boundaries

The audit reduced 144 patch records to 143 by retiring the obsolete Browserslist
record and removed stale path claims. The plugin catalog matches upstream.

- Kimi Coding handles its own 403 classification through the provider hook. The
  shared error classifier is unchanged from upstream. Telegram owns ephemeral
  private-chat cron topic selection and naming; explicit topics take priority.
- The experimental Kanban launch protocol and reference dispatcher were never
  activated. Their last complete snapshot is `7e9ff6d744`. The live dispatcher
  owns worker launch, claim rollback, PID fencing and required policy skills.
- Turn evidence spans plugin lifetimes. Its host bookkeeping and the verified
  Feishu install overlay stay outside optional plugins. Keep the external Honcho
  overlay and Langfuse fixture pinned. The browser-harness wheel still supplies
  corrected package metadata that a resolver override alone does not change.
- Use upstream replay and compression APIs while preserving scoped delivery
  records, restart persistence and stale-route rejection. Keep fork CI on standard
  Linux and macOS runners; upstream-only jobs remain repository-gated.

## Local validation

All 25 `scripts/check` checks passed against `7927b03e7f87`. The fork contract
run passed 2,257 tests with 69 skips. Follow-up suites covered the final provider,
Kanban, Telegram and workflow changes. The final upstream refresh passed 730
Python tests (56 skipped) and 416 desktop tests, including plugin auto-update,
session routing and live voice coverage. Boundary lint, the Python lock check,
frozen pnpm install, Linux Nix dependency checks and prompt fixtures passed.
These checks do not replace import provenance verification or hosted CI.

# Official upstream reconciliation, 2026-12-10

This batch advances the accepted upstream base from `c55af2c93b9d` to
`a484ba0bd9e78bde069e9218bfb9c39374ccec5f` across 23,579 commits.
The linear review branch starts from `batumi/live` at `6c8f3be679b5`. Its
version-2 receipt identifies the immutable source tree and the official
upstream parent. Keep the source branch reachable after the review lands.

The blocking type and code-health checks share the comparison selected from the
verified import receipt and independently fetched official history. A sync is
compared with its official commit. Once the target contains the import, ordinary
pull requests use the target branch as their baseline.

## Runtime and dependency changes

- Gateway delivery receipts, post-response barriers, and routing use the scoped
  persistence coordination repository. Recovery opens the owning profile's store.
  The hot-path lock budget covers writer admission; a cold store still uses the
  upstream initialization budget.
- Upstream moved terminal backends, subagents, MCP, outbound delivery, and
  standalone cron delivery. The fork's guard and recovery paths now use those
  modules. Telegram strict-topic sends keep the selected topic across retries.
  Telegram uses the raw session key for ordered topic recovery, and Mattermost
  checks the profile's persisted session before hydrating thread history.
  Both use the gateway's session-key builder. WhatsApp setup and the adapter
  share the credential-file check. The module boundary baseline records these
  three retained imports individually.
- Identical tool-call retries now send steering feedback on every surface.
  Unattended runs previously stopped on that condition. Ordinary restarts
  wait for idle, and update pauses go through the service owner.
- Feishu uses the official 2.0.1 plugin at `a2cd37a61a88`. The fork retains
  its webhook protections as a separately verified installation patch. The
  plugin source and the fork patch have distinct provenance.
- The official Langfuse catalog plugin is 2.1.1 at `a42a3b2208a9`. Its
  refreshed fixture records the exact source bytes and pins SDK 4.15.2. Packaged
  plugin admission retains the live branch’s installed provenance module and
  its regression test in an isolated PM workspace.
- The pnpm workspace carries the fork's patched dependencies. The current
  documentation site lives in `apps/docs`. Historical SVGR inputs remain
  available for custody checks. Photon's standalone npm graph retains the
  fork's css-what 8.1.0 fix.
- Linux and macOS are the supported build and install targets. Upstream's
  split release workflows carry the fork's free-runner policy and signed
  bundle update coverage for Apple Silicon and Intel. The live branch's
  bounded CI retry workflow is included.

# Official upstream reconciliation, 2026-10-24

The current import reaches `5894e750c3dba980d43b25aa29e3958149ba2c61`,
including the staged daemon migration below and live security fixes from #425.
The catalog import trust transfer is described at the end of this document.

## Shared-daemon migration, 2026-10-18

This stage imports upstream through `eb75627faf532fa6ffbdae59a0d14b0b385fc780`
after the pre-daemon import and catalog update in #396/#397. The boundary brings
2,031 upstream commits since `d04056d609bb53530843a6c630493243b2ebdc24`.
Later upstream changes remain a separate batch. The version-2 receipt identifies
the immutable reconciliation source; retain that source branch after landing.

The gateway now owns local CLI, TUI, Desktop, API, ACP, bot and cron sessions.
Fork contracts follow those owners:

- `run_turn_hygiene.py` and `run_turn_persistence.py` retain compression route
  compare-and-set, cancellation ownership and post-delivery transcript actions.
- Native session delivery uses the same durable preparation/settlement path as
  platform delivery. Completion events publish plain text, retaining process-local
  handoff ownership only for the native sender.
- `session_execution.py` and `run_agent_cache.py` retain evicted-agent cleanup.
  A session boundary retains its memory/context-engine obligations across retries.
- `run_shutdown_budget.py` settles managed workers before closing shared stores.
  Bootstrap releases process identity only after runtime writers settle.
- `session_authority.py` fences both admission and queued claims during reversible
  external maintenance drain; release wakes committed queues without reopening shutdown.
- `session_kanban.py` loads the mandatory `kanban-worker` and
  `restart-window-bundling` skills in the daemon-owned worker. Missing policy
  refuses the task before model work. Dispatcher claim/run fencing remains intact.
- `hermes_state_runtime.py` carries the fork's durable side-effect evidence marker
  through the closed worker persistence protocol, including compaction handoffs.
- `hermes_state_retained.py` preserves the daemon retirement fence in optimized
  routing reconciliation, so stale mirrors cannot restore deleted session routes.
- `run_runtime.py` gives an in-flight profile database open a bounded startup
  window before parking it; durable-delivery discovery can open the same cache
  concurrently. Profile/path validation remains mandatory after the open settles.
- `run_bootstrap.py` serves live control status alongside the upstream authenticated
  session/ticket protocol. Writable runner initialization lives in `run_runtime_init.py`.
  Obsolete `run_control_socket.py` and `run_turn_response.py` copies are removed;
  tests exercise the actual bootstrap and persistence owners. The obsolete
  `run_turn_recovery.py` copy and duplicated cache lookup helpers are also removed.

Run the canonical `scripts/run_tests.sh` with an isolated home/runtime. Regression
coverage includes real Kanban daemon/worker lifecycle cases, managed shutdown,
maintenance admission, response finalization, cache boundary retries and worker
receipt persistence. Import CI compares fork changes with the recorded upstream
boundary, as authenticated by the provenance receipt; do not weaken required gates.

This is source preparation/publication only. It does not deploy or restart Hermes.
Any later activation uses the installation's included updater and fresh runtime
identity checks. Other open runtime-preservation/capacity PRs require separate
integration and are not silently included by this import.

---

# Upstream reconciliation, 2026-10-13

This candidate reconciles `batumi/live` at
`2c31abf2bcb4a6fa0abc868f707ec09a053cb1f0` with official upstream
`6e7b83a2f1c093e992a8d838ed77ea320fbd8e51`. It is prepared on
`codex/reconcile-upstream-6e7b83` as the initial immutable source branch. CI
follow-ups use separate immutable sources `codex/reconcile-upstream-6e7b83-ci`,
`codex/reconcile-upstream-6e7b83-ci2`, `codex/reconcile-upstream-6e7b83-ci3`,
`codex/reconcile-upstream-6e7b83-ci4`, `codex/reconcile-upstream-6e7b83-ci5`, and
`codex/reconcile-upstream-6e7b83-ci6`; the linear review branch is
`codex/update-fork-6e7b83`. Retain all seven source branches after publication.
The current provenance record identifies the exact accepted source tree.
Runtime deployment is a separate step.

## History and patch ownership

The August imported upstream base was `a08dfab30201abe562953ba3de1e182a355e2465`.
Its source commit and the fork squash have identical trees, and the source includes
that upstream base. An ancestry-only merge first records this verified import
without changing the fork tree. The source branch then merges official upstream
and preserves both histories. The review branch imports that exact source tree
as one commit whose parent is the current live head, followed by a metadata-only
provenance commit.

The `main` GitHub ruleset `19142865` requires both GitHub Actions'
`All required checks pass` (`integration_id: 15368`) and `Sandchest`
(`integration_id: 5643482`) as of 2026-12-08. Pull requests must be up to date
with the base branch and have resolved review threads. The ruleset requires
linear history and permits squash or rebase merges.

Every path that differs from the accepted upstream tree needs an owner: list it
under a record in `.github/batumi-patches.yaml` (`id`, `kind`, `rationale`,
`paths`, `tests`, `retirement`). Fork-only files count, and so does a new test
file. The hosted shadow `policy` job runs `python3 scripts/check_fork_delta.py`
against the accepted upstream base and fails on an "Unexplained paths" line.
`scripts/check` does not run that validator; run the command locally before
pushing a new path. The shadow workflow's `shadow / shadow` check is the
aggregate over `shadow / policy` and `shadow / image`; its `Require all shadow
lanes` step reports only those two results, so read an `Unexplained paths:`
failure from the `shadow / policy` log.

Version 2 provenance records exactly
`version`, `upstream_base`, `source_head`, `import_tree`, and `fetch_depth`.
The projected tree removes **only** `.github/upstream-sync-provenance.json`.
The source must contain the recorded upstream base in its ancestry and base
file, and its projected tree must equal `import_tree`. At least one ancestor of
the checked head, including the head itself, must have that same projected
tree. This verifies both squash and rebase landings without depending on the
commit hash GitHub assigns. Later fork commits may change the tree; the accepted
import remains provable through their ancestor history.

Keep the immutable source branch remotely reachable permanently. CI fetches
`source_head` automatically when the object is missing. Shallow checkouts use
the recorded depth of 8; full checkouts retain their full history. The manifest
always retains its `provenance_file` setting; a missing proof
file is acceptable when the recorded upstream base is an actual ancestor.
Old version 1 metadata needs a reviewed migration if direct ancestry is absent.

Future daily batches first validate the accepted import using trusted inline
Git and jq commands. They synthesize an ancestry-only commit with the unchanged
live tree and parents live plus the accepted upstream base, then compute the
new upstream merge using Git objects. They remove old provenance from the source
tree and prepare a linear tree-import plus new provenance commit on a separate
draft PR branch. Initial publication creates both branches atomically with
create-only leases.

When `main` advances, the controller refreshes the single open same-repository
batch targeting `main`. A push without a batch does nothing. A batch is only
refreshed when its import commit carries the controller committer identity; a
hand-built branch sharing the `sync/upstream-batch-` namespace is announced
and skipped, leaving its branch and pull request untouched. Scheduled and
manual runs can also recover a stale batch. The branch name retains its original
suffix. Read the PR head's provenance file for the current immutable source.
The controller keeps the reviewed upstream commit pinned, verifies the previous
source and two-commit import, and compares the rebuilt tree with the result
of merging the review into current `main`, excluding only the proof file.
It atomically creates a new immutable source and replaces the review branch
only if its head still matches. Every earlier source remains reachable.

For conflicts, manual edits, missing proofs or multiple batches, reconcile
the affected branches before dispatching again. If the base or PR moved
during preparation, retry against the latest refs after checking the PR.
Do not use GitHub's update-branch button to merge `main` into a sync PR.

After a squash, fetch both repositories again. Verify that the squash tree
matches the reviewed head and that the recorded source is reachable. Check
the next merge without checking out or executing incoming files.

```sh
git fetch --no-tags origin main:refs/remotes/origin/main
git fetch --no-tags https://github.com/NousResearch/hermes-agent.git main:refs/remotes/upstream/main
accepted=$(git show origin/main:.github/upstream-base)
git merge-base --is-ancestor "$accepted" upstream/main &&
  git merge-tree --write-tree --merge-base="$accepted" origin/main upstream/main
```

If this reports a conflict, reconcile it on a review branch. A successful
push run with no open batch skips preparation. To verify live recovery,
check for an existing scheduled or manual run and dispatch
`upstream-sync.yml` on `main` if needed. Confirm that the workflow reports
the accepted pin as current or creates one draft. For a new draft, verify
its two linear commits, retained source and projected tree before review.

If draft PR creation fails after publication, retry PR creation against those
existing branches rather than replacing them. The privileged controller
does not check out or execute incoming scripts. Conflicts or invalid proof stop
before publication. Required CI and human review remain necessary before
landing; the workflow neither merges the PR nor changes branch protection.

Before enabling daily automation, configure `UPSTREAM_SYNC_PR_TOKEN` once as a
repository-scoped App or PAT credential with contents read and pull-requests
write permissions, alongside the existing `UPSTREAM_SYNC_DEPLOY_KEY`. The plan
fails before publication if the PR token is missing. PR creation with
`GITHUB_TOKEN` can suppress workflow execution or require additional approval,
depending on GitHub's repository policy. The CI push trigger covers only
`main`; a separate PR credential allows required checks to
start through the normal pull-request authorization path. This declares the
requirement and does not configure a live secret. The controller does not pass its credential
into incoming CI.

Ten patch entries are retired after verification of upstream equivalents:

- gateway E2E post-turn hook isolation;
- Desktop nanoid remediation;
- unversioned Docker config migration;
- obsolete replay-revert preservation, replaced by upstream epoch replay;
- earlier linearization and terminal lifecycle backports;
- compression transcript deduplication and host auxiliary timeout alignment;
- SQLite no-more-rows retry;
- readonly streaming reasoning configuration.

The obsolete ActiveGraph telemetry entry is also removed; its cron fixtures remain
owned by the trigger-provenance contract. The manifest retains those 67 explicit
owners and adds one Feishu callback authentication/quota owner after CI source review.
Ownership follows the new upstream topical modules. Equivalent regression coverage
is retained even where production fork code has been removed.

Upstream now keeps durable sessions without automatic expiry. Explicit finalization,
request cleanup, cache eviction, maintenance admission and shutdown cleanup remain
separate operations. Tests use these current entry points.

## Runtime and external plugins

Python 3.14 and the upstream PM own application and test environments. The fork's
DCF extra remains declared and locked. Toolchain authority is `pm/lock.json`: npm
12.1.0 is published only after applying its hash-pinned brace-expansion 5.0.12
overlay; Nix consumes the same verified artifacts. uv 0.12.5 is hash-pinned
across supported targets; the already newer Termux artifact remains intact.

Honcho moved from core to its exact catalog source commit
`plastic-labs/honcho@e2d2aba182862deeb846e5cd4a30a41bce0ed82a`. The component installer
checks source and overlay hashes, applies the reviewed HTTP lifecycle overlay in a
scratch tree, publishes atomically, records provenance and enables the plugin only
after publication. It preserves rollback recovery on publication failure.

Langfuse uses the exact official plugin at
`NousResearch/hermes-official-plugins@c2a95963c442f3f23e4bc6fe0da898e1dd1fb63d`
and PM-selected SDK 4.15.2. Missing SDK imports remain fail-open; PM repair restores
the dependency. The old special pre-import installer is removed. Plugin source
fixtures are immutable provenance evidence, checked by behavioral harnesses rather
than reformatted by Ruff.

Provider telemetry reads its metrics path from the owning profile's
`provider_telemetry.metrics_file` configuration. Queue and series cardinality are
bounded. No new process-wide behavioral environment setting is introduced.

## Validation and release path

Required CI includes fork-delta ownership, fork contracts and fail-closed advisory
scanning alongside upstream checks. For this import, code health compares fork
ports with the recorded upstream tree after verifying ancestry. Once the target
branch contains that import, later PRs use their normal target-branch comparison,
so improvements remain enforced. Contributor checks exclude the accepted upstream
history while checking new fork authors. The import-tree proof establishes the
accepted upstream baseline; subsequent ordinary PRs retain the normal target
branch health ratchet.

Validation uses PM-managed Python 3.14, the repository test runner, strict code
health, portability guards, frontend checks and a production web build. External
plugin acceptance uses disposable profile homes. Langfuse is installed and repaired
through PM and exports an actual OTLP trace to a loopback test service.

The initial retained Python regression coverage passed 4,557 tests across 234 files
with zero failures and 22 genuine platform skips. The stable runtime lane ran
230 files and the provenance lane ran four files. Historical updater, real PM
worker/TLS bootstrap, and fresh-source installer acceptance passed another
188 tests across nine files using exact PM tools and disposable verified caches.
The repository check passed all 12 gates with zero unallowed code-health findings;
26 narrow, reviewed boundary allowances remain visible. Frontend typechecks,
desktop/TUI behavioral tests, and production renderer, web and documentation
bundles passed. Native desktop packaging requires an environment that can download
Electron headers.

Root, website, Photon, WhatsApp and the production Nix node-gyp npm scopes have
zero vulnerabilities at every npm-audit severity. The unpatched public braces
nesting advisory uses a separately named, licensed derivative with reviewed
depth/cycle guards, original and patched hashes, and installed consumer tests.
Its one frozen tarball is the only hash-checked archive-boundary exception.
There is no registry-advisory suppression or global release-age relaxation.

## CI follow-ups

After the maintainer resolved GitHub's fork workflow blocker, a fresh PR event
started the CI graph. Blob-size and critical-pattern checks now use the same
verified import comparison as code health. They compare this initial import
against its official upstream tree and retain ordinary target-branch gates for
later PRs. The existing blob limits and critical expressions are unchanged.

The root npm lock restores missing registry URLs and integrity values from
exact-version registry metadata without changing existing package versions.
Missing optional native bindings are restored for cross-platform SDK tests.
A clean PM-owned npm install and the pinned Nix full-lock importer pass. Generated
DCF docs match their source. JS jobs prepare desktop and website test inputs;
script permissions reflect exact reviewed versions in the locks. JS installs
enforce those decisions strictly, and installed-tree cache keys include script
policy and toolchain inputs. Standard-runner file concurrency is bounded to
four Linux and two Windows workers; all test selectors and deadlines remain.

The next Nix build exposed an offline manifest defect: dropping root overrides
made npm try to resolve the older transitive KaTeX range from the registry.
The offline manifest now preserves the security overrides and refers to each
direct dependency's imported tarball spec through npm's `$name` syntax.
An actual empty-cache npm consumer reproduces both the missing-cache failure
with dropped overrides and the direct-spec conflict with unchanged overrides;
the adapted overrides install the exact patched packages offline. The registry
manifests, dependency locks, integrity hashes and release-age policy are unchanged.
Full Nix realization and the wired offline regression passed on the repaired
predecessor; the final successor still requires its own CI acceptance.

The repaired predecessor passed Termux, the running-stack shadow and both
Windows ARM64 cold SDK jobs. The Windows jobs provisioned and executed the SDK
from an empty cache; the Azure signing service boundary remains stubbed.
This is ARM64 acceptance, without an x64 execution claim. CI and PM Bundle were
individually disabled at that point; the maintainer subsequently enabled both.

After those workflow identities were enabled, the required dependency scan
reported no issues across all seven lockfiles. Full Nix realization, all ten
JS/TypeScript workspace checks, the native Windows SDK jobs and all four PM
bundles passed on the repaired predecessor. Linux test jobs and Windows x64
reached their unchanged 30-minute limits before completing. Linux now uses
eight four-worker slices and Windows x64 four two-worker slices; canonical
partition checks prove complete, disjoint coverage with the same selectors.
macOS and Windows ARM64 keep their existing slice layout and deadlines.

Three Windows desktop-update files exceeded their 300-second file budget from
cumulative native PowerShell startup; ARM64 even reported all twelve commit
cases passing just before that file was terminated. Those portfolios now keep
the original 41 native cases, helpers, embedded programs and assertions across
sixteen topical files, with at most four cases per file. The file and job limits
remain unchanged. Shared test isolation rebinds both import-time DB defaults,
so profile-scoped tests use their actual profile while later explicit DB pins
continue to work. Lifecycle fixtures use current async deadlines and real
shutdown ordering rather than obsolete internal interfaces.

The source review also restores hosted-room dispatch grant validation before
body parsing or admission, records the retained side-effect column in recovery
schema history, and preserves ordered post-response actions in normal recovery
and lost-and-found copies. Recovery regressions verify receiver identity, action
order, attempt compare-and-swap, and unchanged source data. Native Relay scopes
retain sequential request freshness while overlapping calls remain independent;
committed compaction refreshes the owning main request history. These repairs
retain the accepted todo snapshot behavior and its separate advisory disposition.
Raw-page recovery also recognizes the live fork's fresh 24-column layout,
its earlier 23-column stores with the evidence column appended, and their
31-column physical upgrades. Common fields retain their column identity.
Some anonymous legacy tail cells are indistinguishable from an official
summary flag; consensus leaves those cells unknown instead of inventing
successful side-effect evidence. Schema-aware recovery preserves named evidence
exactly. The mapper accepts SQLite's integral on-disk encoding of REAL-affinity
values while retaining its other candidate, timestamp and consensus checks.

PM locks patched multidict, OAuthlib, PyJWT, Tornado and urllib3 within bounded
constraints, retaining the three-day release-age policy. Consumer acceptance
includes real OAuth/Google PKCE flows, native multidict, Telegram and a Chronos
JWKS regression that fails with the old PyJWT and passes with the update while
preserving key rotation. The test dependency group declares aiohttp so the
mandatory Feishu HTTP regressions execute in the CI test environment.

OSV receives all seven dependency scopes. The staged root uv lock removes only
the exact first-party editable checkout entry; its placeholder version is not a
published PyPI release. Registry dependencies and nonlocal same-named packages
remain scanned. First-party findings were separately checked against source.
The published Feishu finding GHSA-pmqc-57g8-c22c is addressed by callback
authentication before delivery quota, authenticated plaintext challenges and
bounded parsing/anomaly state, with real HTTP regression coverage.

GHSA-xq8w-9jvx-gm3v (CVE-2026-10221) remains prompt-injection hardening under
`SECURITY.md` section 3.2. The accepted upstream todo-tail merge, synthetic
provenance and stale snapshot refresh are retained and their twelve contracts
pass. Raw todo text can still appear in user-role API messages; no chained
security-boundary outcome or model execution was established. This records the
remaining behavior and policy scope; it does not claim that source finding fixed.

## Remaining release acceptance

The full dispatch on review revision `7ed0775` completed every Linux partition
within the unchanged job limits. PM Bundle passed all four native targets;
macOS Python, the ten JS workspace checks, Nix, SDK, documentation and Rust
checks also passed. The complete dispatch exposed additional fixture and
end-to-end failures that the earlier partial run had not reached.

The next source corrects premature shutdown completion and stops the durable
action worker before database closure, preserving an open database when that
worker remains live. Empty child-constructor errors now remain explicit
failures. Real browser evidence also distinguishes old-document socket records
left by reload from an actual second live connection; the recorder retires
only entries from the successfully reloaded document. Assertions against
genuine duplicate connections remain intact.

Failed durable final responses retain the existing bounded delivery retry
policy, including a visible marker when an acknowledgement may have been
lost. Recovery carries the receiving adapter identity, exact database and
attempt compare-and-swap through scheduling, reconnect and restart. Permanent
dead-target rejection is recorded as abandonment rather than successful
delivery, allowing the ordered finalization barrier to finish truthfully.
Explicit recovery opens an existing database without creating a removed
profile's store. Transport errors retain only safe retry classification and
opaque digests in durable state.

The remaining eleven-case Windows Python handoff portfolio is partitioned
without changing its cases, programs, assertions or deadlines. Test-only
process birth observation uses the native limited-rights process-time API
instead of a slow WMI query. Native acceptance on the successor is still
required. Fixed-credential mocks explicitly declare no credential pool;
genuine credential leases and their fail-closed ownership checks remain.

The Windows install/update journey now limits cold PM installation/build
pipelines to two concurrent file workers. Six independent cold stores on the
standard runner exhausted the unchanged 1,500-second installation deadline
before the update assertions ran. The ten journey files, native markers,
strict-mode input, zero retries, 3,600-second file limit and 75-minute job limit
are retained. This capacity adjustment still requires native timing acceptance.

Historical upgrade rehearsal validates the exact import before checking out
its immutable ancestry-preserving source. The authenticated pre-PM release
`v2026.9.24` at `f97608f178d1ffeca59860195ab7da295f7c8e5f` supplies the
unchanged historical manifest and lock. That release fast-forwards to the
source, while live fork `2c31abf2` fast-forwards to the linear review; the
official release cannot fast-forward directly to that linear review.
Ordinary later fork commits retain their own checkout and normal comparison
instead of being replaced by an older import. Their historical-release
baseline remains a separate validation requirement; this rehearsal does not
claim to solve all later linear-fork upgrade scenarios.

Interrupted-update coverage respects the retained lifecycle lease policy:
ordinary retry fails closed on orphaned ownership, then explicit operator
reconciliation of the exact SHA, token and purpose precedes retry. Automatic
orphan removal is not introduced. Required Kanban policy skill assets are a
separate dependency: neither required name is present in the original pinned
skills, operations or extensions sources. Both authentic skill trees were
located in `batumilove/hermes-skills` at
`8474d463f4fcd2608f5deeb0ad0a26f731ceb36c`, now pinned by the skills component.
Provisioning and full worker/handoff acceptance must use verified source
assets; the missing-skill gate is not disabled to obtain a passing result.
The external validator's full self-test has a Python 3.14 diagnostic mismatch
for a deeply nested malformed list: it still blocks the input but reports a
different error and exit code. Authentic source bytes are retained. Fixture
acceptance checks the real valid/invalid manifest CLI behavior separately;
it does not claim the external self-test passed.

The next full dispatch, on review `db2551c7` and immutable source `a1daf073`,
passed all four native PM bundles, seven Linux partitions, both macOS lanes,
Windows ARM64, native Windows gateway E2E, JS and desktop checks, and the
seven-scope dependency scan. A Linux partition failed during a bootstrap DNS
lookup before testing. The graph also exposed additional contract, Windows
custody, PM exclusion, historical handoff/Git recovery, cron contention and
plugin-parity failures. Those results require a successor and fresh full CI;
passing predecessor jobs do not accept new source bytes.

The `-ci5` source fences owning lazy update completion with the common lifecycle
lease before PM/source mutations. Exact `lifecycle-lease inspect` and `reconcile`
commands remain reachable without completing the pending update. Ordinary
mutation under an orphan remains blocked. Namespace fixture cleanup now tracks
actual PID births and descendants even without the optional namespace backend,
and collects their exits rather than accepting surviving zombies. Native
Windows finish custody uses a ready/release handshake around the unchanged
handoff phase, instead of a fixture lock that expires during cold startup.

Cron contention rendezvous occurs before exclusive maintenance admission and
retries only a witnessed admission refusal. Actual claim decisions, twelve
rounds, both real contenders, deliveries and terminal audit rows remain checked.
Rejected manual/external attempts again produce upstream's failed audit record
without mutating the winning slot or creating a scheduled occurrence.

Plugin reload eviction snapshots the process module registry before filtering
the exact plugin namespace. A genuine concurrent import reproduced the lost
plugin with `dictionary changed size during iteration`; the regression now
preserves unrelated modules while evicting the package and its submodules.
The eight-entrypoint parity matrix retains every hook and context assertion
and includes bounded isolated startup diagnostics. The original hosted one-shot
failure did not retain a traceback, so its exact cause remains unbound until
fresh successor acceptance.

The native Windows install/update dispatch reached its unchanged 75-minute job
limit after eight journey files completed with 32 passes, one known expected
failure and no failures; two files remained unfinished. Measured completed
worker time alone consumed 69 minutes with two workers. The ten whole journey
files now run as separate native jobs, at most two concurrently. Each keeps
the 75-minute job, 1,500-second stage and 3,600-second file limits, configured
two workers, zero retries and every original case/cold-store assertion. Matrix
coverage is complete and disjoint; crash manifest checks stay with the crash
journey. All ten require fresh native successor acceptance.

The contract runner applies mandatory serial-worker options after forwarded
caller options. CI's `-j 4` previously overrode the declared `serial: true`
contract and ran its update files concurrently. Caller-selected concurrency
remains effective for the parallel lane; serial files now use one worker,
with selectors and deadlines unchanged.

Paused-gateway startup recovery also takes the common lease before restarting
or retiring debt. Operator inspection/reconciliation leaves both pause and
lease records untouched until the explicit action. A finish child inherits
only its acquired kernel lease descriptor: parent death leaves that lease busy
until the last child closes it, then leaves metadata for exact operator
reconciliation. The delegated modern-update branch releases preparation
ownership first so its own CLI can acquire the lease. Existing modern fleet
recovery keeps its caller-profile lease plus checkout custody. A restart
controller using another profile's lease does not take that checkout lock;
exclusion against those other-home controllers remains a preexisting limit.
This successor does not claim an all-profile lease or change modern fleet
recovery into a foreign-home refusal.

Historical POSIX takeover pauses authenticated, captured manual Linux gateways
in the launch profile home before dependency preparation and records restart
debt before sending the old control protocol request. Selected-runtime finish
resumes them before slow UI builds. Original no-restart intent is retained.
Captured other profile homes, unsupported supervisors, platforms or changed
identity fail closed with the already-swapped update still
unfinished; normal modern supervised updates retain their existing path. This
cannot prevent the immutable old updater's initial Git-swap-to-takeover window,
and does not claim universal mixed-generation or supervised upgrade acceptance.

The full dispatch on review `6b9e4594` and source `baa37433` completed with
58 successful jobs, six failures including the aggregate, and seven skips.
All ten native Windows install/update journey jobs passed their actual test
steps, closing the predecessor's capacity gap for that head. Retained contracts
passed 1,831 parallel and 171 serial tests, including all five Docker cases
blocked locally. Core E2E passed 819 tests with zero failures, including cron
contention and all eight entrypoint-parity cases. PM bundles passed macOS ARM64
and both Windows targets; macOS x64 failed Chromium download DNS before
compilation. A retry after completion was rejected as a disabled workflow.

The `-ci6` source corrects three fixture mismatches without changing their
production contracts: the non-checkout branch removes its genuine temporary
Git directory, Chronos mocks the current execution keyword API while checking
exact force/manual provenance, and the sliced PM takeover fixture includes
actual gateway coordination modules and genuine Git provenance. Interrupted
Git-tail fixtures prove ordinary startup remains blocked by orphaned lifecycle
ownership, then reconcile only their exact killed controller before checking
the original moved-tree completion obligations.

Historical takeover accepts the release's valid zero-second chat-interruption
budget. Authentication, finite bounds, durable stop debt, actual incarnation
exit and the existing ten-second completion tail remain required. Historical
restart debt additionally requires an actual selected store Python and current
PM generation before replay, including when its baseline already names the
target Git HEAD. Missing or unknown currency keeps that debt outstanding;
generic developer, Nix and modern pre-swap recovery retain their existing
semantics. Full historical handoff and Git journeys still require fresh
acceptance on this successor; the earlier Windows and contract results do not
accept its new tree.

The local digest-pinned OSV query was blocked by this environment's network
policy. The repaired predecessor's hosted scan reported no issues across all
seven lockfile scopes. The final successor requires a fresh hosted result;
npm audit remains separate evidence.

A container build was attempted with the session CA mounted transiently and TLS
verification enabled. SQLite's primary and fallback download hosts returned HTTP
403 under this environment's network policy. The repaired predecessor's
running-stack shadow built and exercised the production image, and its macOS
Python lanes passed. The final successor requires the complete CI graph,
including native Windows acceptance for the split portfolios. Production
rollout remains a separate release action.

After review and required CI, land the linear review branch into `main`
using either permitted squash or rebase method. Retain its immutable source
branch so later imports can verify their provenance. Source installs then use
`hermes update --branch main`; this
fork's default source channel also resolves to `main`. Container installs
pull and recreate from the tested immutable image digest with the existing data
mount. Use the separate staging/soak and production promotion workflow for rollout.

## Image acceptance repair after ci6

PR #387 landed the accepted ci6 tree at
`a562062c3c29354bab5cb04ac4fa583a7128173b`. The source-SHA image was uploaded,
but its fixable HIGH/CRITICAL Trivy gate rejected thirteen HIGH library findings;
candidate promotion and staging deployment did not run. All seven earlier source
refs remain immutable. `codex/reconcile-upstream-6e7b83-ci7` is an ordinary
repair descendant of the accepted merge and retains its ci6 import proof.

The application locks already resolve patched packages. The additional copies
were in Node's redundant npm bundle, the independently selected npm's Undici,
and pip's vendored libraries in the managed interpreter. PM now removes the
redundant installer payloads before recording store digests. Its selected npm
bootstraps from its own verified tarball, offline with lifecycle scripts disabled;
a third hash-pinned artifact supplies Undici 6.29.0 to the shared npm/Nix overlay.
The interpreter retains the archive's licensed distlib 0.4.2 as a standalone
launcher supplier. PM continues to create unseeded environments through its
pinned UV; managed Python no longer supplies pip or ensurepip bootstrap wheels.
Native Windows launcher and install/update acceptance is required for this tree.

The image's `hermes-agent` finding also matched placeholder metadata `0.0.0`.
The published DNS-rebinding repair is present in the accepted upstream ancestry,
and the existing WebSocket Host/Origin regressions pass. Image publication must
prepare an install stamp while Git is available: authenticate the pinned release
object and accepted import, derive a PEP 440 source version, and bind it to the
actual source SHA. The shared assembler accepts that image-only metadata override
and removes stale metadata for its own distribution. Source manifests, dependency
selection, and global release allocation retain their existing semantics.

The application publication caller pins the companion image-identity workflow
repair by immutable ops commit. Deployment and promotion callers retain their
previous tooling pins. The scanner severity, fixable filter, and candidate gate
remain enforced. Local tests and source checks do not accept a rebuilt image:
the new source needs fresh full CI and the actual image scan before deployment.

The immutable ci7 candidate `78007da94bff89f3b38cf82d6751677a001e70fa`
passed hosted running-stack image validation, Nix, and prebuilt TUI checks. Its
native Termux contract job found one remaining test prerequisite: the wheelhouse
fixture created a pip-seeded stdlib venv. The managed interpreter now deliberately
has no ensurepip wheels. `codex/reconcile-upstream-6e7b83-ci8` retains the ci7
source ref and prepares that disposable build environment through PM from a
manifest and frozen lock declaring the same mature pip 26.2.1 wheel and its
verified SHA-256. It still builds the exact Git
revision and installs the resulting wheel offline after removing its source URL.
The production Termux wheel builder continues to use the container's own native
Python/pip; only its isolated test prerequisite changes. The successor still needs
fresh hosted checks and rebuilt-image scanner acceptance.

Full CI on immutable ci8 commit
`2f026dce70e39cf3bab7aa4ad7c25814d1a7eeb3` passed the hosted Termux
contracts but exposed a native macOS setup failure. On a case-insensitive
filesystem, `Lib` aliases the parent `lib` directory; the bootstrap verifier
counted its nonexistent distlib path alongside the real versioned library's
supplier. `codex/reconcile-upstream-6e7b83-ci9` counts only present suppliers
while retaining exact-one, containment, version, license, and bootstrap-payload
checks. The retained ci8 branch remains unchanged. Fresh successor native
macOS and full CI acceptance are required before rebuilt-image acceptance.
The same run found that the fresh-install fixture's copied stdlib omitted
standalone distlib, and that the ops workflow contract still required publication
and deployment to share one revision. The successor carries the authentic host
launcher supplier in the fixture archive and verifies immutable publication inputs
separately from the locked deployment revision. The original installer fault and
warm-path assertions remain enforced; deployment pins are unchanged.
Custom cold-runtime, activation, startup-recovery, takeover, and pin-update
fixtures now carry complete runnable Python libraries and the authentic launcher
supplier before recording facts or archive digests. Their installed-fact checks,
GC selection, recovery, dependency isolation, and lifecycle oracles stay intact.
The handoff lane also exposed a baseline routing gap: ordinary descendants kept
their candidate checkout but stopped publishing the authenticated N-1 release,
so the fixture selected an older fork tag whose lock could not be installed.
The successor authenticates and publishes the pinned release baseline on both
import and descendant routes, retaining the descendant's actual HEAD and branch.
The historical baseline lock remains enforced with `--locked`.
The lock-probe concurrency fixture now ends after its required acquisition
sample completes rather than imposing a four-second throughput floor. It still
requires more than 50 real acquire/release attempts, zero refusals, and a live
concurrent prober, with bounded failure and shutdown guards.
The staged-Git desktop integration case receives an explicit 30-second test
timeout for its real Git and Python subprocesses. Its source SHA, isolated Git
configuration, staged-main, foreign-checkout, and launcher assertions are unchanged.

Full manual CI on immutable ci9 commit
`4fc72862e582e26ab9a7bd89bc8d516e920356e1` passed the upgrade and
handoff lanes and the previously interrupted TUI check. Desktop UI reported
10,816 passing cases but failed on a delayed Radix close-focus event after
component cleanup. The ci10 fixture waits for its actual close-focus callback
before allowing JSDOM teardown, retaining the model-selection and search
assertions. Event errors remain fatal; no test skip, global event substitution,
or timeout increase is used. Fresh successor CI and image scanner acceptance
remain required.

Full manual ci10 CI on `405445ebcfad1792df90bde680cfb4ad7d0d9d5c`
passed JS/TS, all ten Windows install/update E2E lanes and all six upgrade
shards. Two Windows Git-trampoline unit cases failed; the owner waived further
Windows investigation for this update. This does not make the CI aggregate green.
Image publication uses the existing exact-source `shadow / shadow` gate, not
that aggregate. Candidate builds still enforce provenance and the fixable
HIGH/CRITICAL Trivy scan. Staging deployment now additionally requires the
`batumi/live` ref so a manual `rebuild/batumi-live` candidate build cannot deploy
to staging even when the staging enable variable is set.
The candidate ref retains its historical security-layer refresh commit
`f5333d3d2eb0ca8fd0198cb097ba03fe99dd848d` through a merge; its Dockerfile
and regression changes are already present in the reconciled source, so their
current implementations are retained when resolving the historical conflicts.

## Official catalog imports

A bulk official import changes runtime code and catalog entries together. Catalog
CI accepts that combination only when `scripts/ci/catalog_upstream_import.py`
verifies a version-2 immutable source receipt, an exact projected import head,
an advancing upstream base in separately fetched official history, and complete
`plugin-catalog` tree identity with that official commit. Git tree identity covers
all filenames, bytes, symlinks and modes, including the removal list and policy.
No PR label or branch name grants this path. Missing or invalid proof fails closed.

These pins have already passed official upstream admission, so this path verifies
that trust transfer instead of executing every third-party plugin again. The
structural catalog check still runs. Data-only submissions continue to clone,
scan and validate each changed pin under the ordinary admission gate. A later
mixed code/catalog PR cannot reuse an old receipt: its head must still be the
exact initial import and its upstream base must advance.

### Reviewing changes on main

`main` is the protected default branch. Open fork changes and upstream sync PRs
directly against it. The initial import must match its immutable source exactly,
including the official catalog. Later changes use the target branch comparison
after verifying the accepted import in its history. Keep follow-up changes in
separate PRs. No branch alignment or promotion exception is needed.

For a source installation still using the retired `batumi/live` feed, verify
the service binding and review the change of branch first. Preserve local
changes before using the installed updater with `--branch main`.

### Deploying accepted runtime fixes to the Hermes VM

The shared gateway uses `main` from `batumilove/hermes-agent`. The former
`deploy/hermes-vm-20261106` feed and its [bulk port](https://github.com/batumilove/hermes-agent/pull/562)
and [release pin](https://github.com/batumilove/hermes-agent/pull/563) are historical.
Review runtime fixes on `main`. The dashboard has its own installation and can
run a different revision.

1. Identify the gateway's source root, service-bound launcher, install ID,
   profile root and package manager environment. Check the running SHA against
   the checkout and latest receipt. Inspect local changes, including untracked
   files. Preserve any changes and resolve them within the approved scope.
2. Verify the full target SHA against the fork's current `refs/heads/main`,
   review the entire range and confirm its checks. Branch tracking can be
   unset. With `git ls-remote`, match the full ref name in the second field
   because Git also returns suffix matches. Repeat the comparison immediately
   before starting. If the tip has moved, verify the new candidate first.
3. For a squashed upstream import, retain the reviewed immutable source ref.
   Partial clones may lack its objects even after fetching `main`. Verify the
   receipt, projected tree, upstream base, annotated release tag and release
   commit locally. Fetch missing Git objects from the reviewed sources without
   switching the live checkout. See [Reconciliation checks](#reconciliation-checks).
4. Wait for competing backups and maintenance to finish. Save the current
   settings, service files, dependency locks and local customizations. Check
   recovery coverage across profiles, including databases too large for quick
   snapshots. Follow the [SQLite recovery procedure](https://github.com/batumilove/hermes-ops/tree/main/scripts/recovery)
   for generated databases that rotate during rehearsal. If admission is
   delayed, confirm the inventory and store identities still match before
   updating. Keep the private recovery umask scoped to that work. Use the
   service's normal umask for dependency preparation. Capture a
   [private gateway baseline](https://github.com/batumilove/hermes-ops/tree/main/scripts/gateway-diagnostics#check-a-genuine-source-update).
5. From outside the gateway, check foreground, scheduled, API and detached
   work across all served profiles. Once idle and authorized, use the installed
   `hermes update --branch main --yes` from the gateway checkout. If admission
   is refused or the connection drops, check the receipt, pending recovery
   and current process before considering another attempt. Allow the client
   enough time for the full drain and dependency preparation. Leave locks
   and local changes intact.
6. Verify a fresh successful receipt, old and new SHAs, dependency sync and
   graceful restart. Match the first replacement to the receipt, supervisor
   and approved SHA. Verify process start times and drain records. If another
   restart followed, verify each handoff separately through the current
   process. Keep the original receipt and any incomplete cleanup visible.
   Confirm the release, scheduler, session store, profiles, current-process
   adapter set, dashboard health and absence of pending restart or update
   work. Compare preserved customizations, inspect
   delayed jobs and verify delivery on an existing conversation without exposing
   its content. Match the delivery record's owner PID and start time to the
   process that handled the turn. See [Verifying a shared gateway update](../apps/docs/content/en/getting-started/updating.md#verifying-a-shared-gateway-update).

If a restart client times out, inspect the affected profile using
`hermes lifecycle-lease inspect`. Check the owner process and transaction,
the service state and the lock. If the owner has exited and the transaction
has ended, preserve the orphaned metadata privately. Use
`hermes lifecycle-lease reconcile` only for that exact unlocked record with
its metadata SHA-256, owner token and purpose. Verify absence afterwards.
Never remove a lock or retry the restart just to clear a record.

When the npm stream adapter changes without a new npm version, check the
gateway's own runtime store with `hermes pm doctor`. An existing pin can
still select the old adapter. If verification shows stale npm bytes, confirm
which installations share the entry and wait for conflicting users to finish.
Use `hermes pm install npm` in the owning installation, verify the adapter and
locked artifacts again, and check the affected bridge. Avoid changing the
dashboard's independently pinned tools.

For an intentional detour to `deploy/hermes-vm-20261106`, review the deploy
diff and ownership separately. Preserve local Kanban edits, including untracked
files, and name the approved branch explicitly. The updater can switch a
[clean parked branch to main](../apps/docs/content/en/getting-started/updating.md#checkout-parked-on-a-feature-branch).
Do not infer the target from the checkout name alone.

If systemd starts a replacement during dependency preparation, check its
start time and journal. A bridge can miss its install while the runtime is
changing. After the update exits, check the service's `HERMES_RUNTIME_DIR`,
its own `pm/lock.json` and the failed bridge. A separate restart within the
approved scope uses `hermes gateway restart` after all profiles are idle.
Verify the replacement and recovery of the affected adapter.

Preserve the gateway's `96-completion-verifier.conf` service drop-in during
updates. It enables [completion verification](../docs/unattended-resumption.md#completion-verification-at-turn-end)
with `HERMES_COMPLETION_VERIFIER=1`. Check the effective setting in the
new process. Changing this policy requires a separate configuration decision.

# Production deployment branch reconciliation

The deployment branch and the loaded production checkout are separate identities. Before a
promotion, record both SHAs, the clean-tree state, service PID, supervisor, and target `HERMES_HOME`.
If the branch is older or historically divergent, do not downgrade a healthy production checkout.
Use a lease-protected branch update from the verified clean production revision, then verify exact
SHA equality between the branch and the loaded runtime. Confirm the gateway health endpoint,
scheduler and session store, connected profiles, and restart count independently.

Normal cron work may remain active during this check. Do not force-interrupt it solely to reach a
zero active-work count. A branch reconciliation is complete when the branch SHA and runtime SHA
match and the runtime health checks pass. Keep shutdown cleanliness and activation health as
separate verdicts.
