# Reviewed Feishu callback overlay

This directory contains a fork-maintained patch for the external official Feishu
plugin. The canonical installer applies it to the reviewed source before scanning,
dependency preparation, and publication. The same assets ship in git installs and
wheels through `hermes_cli`'s existing `assets/**/*` package-data rule.

The patch is relative to the plugin root. `manifest.json` pins the repository,
version, source commit, patch digest, and the exact input/output SHA-256 of each
changed file. A null input digest denotes a new file. Re-review and regenerate all
hashes when changing the source pin or patch; an unexpected file is an install
failure. Installer provenance records the overlay separately from official catalog
provenance.

## Source provenance

- Repository: <https://github.com/NousResearch/hermes-official-plugins>
- Commit: `a2cd37a61a887b9f82125be046bb7e096e349610`
- Subdirectory: `feishu`; plugin version: `2.0.1`
- Archive: <https://codeload.github.com/NousResearch/hermes-official-plugins/tar.gz/a2cd37a61a887b9f82125be046bb7e096e349610>
- Verified archive SHA-256: `0b4a628e3708916421b896f42404973cf104c6a4cd2ac11878374375a3c4442f`
- Retained fork protections: `batumilove/hermes-agent` commit
  `f326dbfee43e919ee074f802b277b84ce0a6967e`,
  `plugins/platforms/feishu/{adapter.py,webhook_security.py}`.
- Original fork helper SHA-256:
  `6749f01784086aace081aee348d8fdbf72c74d6b55c5475322acbe089a6c10e0`.

All 68 regular Feishu source files were compared byte-for-byte with the supplied
verified archive. The retained helper was compared with the historical fork git
object. The accompanying MIT license preserves the source's notice.

## Resulting behavior

Configured authentication runs before challenge reflection or delivery quota
accounting. URL verification requires its configured verification token and retains
Feishu's unsigned setup protocol. Ordinary events retain signature-only and
token-only configurations, or require both checks when both are configured.
Signatures cover the original body bytes and retain the newer timestamp freshness
check and timing-safe comparison.

A distinct capped parser budget precedes parsing. Envelope/header shape and
container depth are checked; nested message content also has size/depth bounds.
Anomaly accounting has a fixed capacity, TTL expiry, and bounded-frequency sweeps.
The newer event routes, per-profile secret handling, and card authorization remain
in the pinned plugin.

## Verification

The patch was checked and applied with `git apply` in an independent temporary
copy of the exact pinned plugin. Every manifest input/output digest was checked;
all undeclared source files remained byte-identical. No server or remote callback
was used. Unedited adapter function bodies were also compared structurally to the
pinned source. Setuptools' `build_py` package-data discovery, using the actual
`pyproject.toml` patterns, included all four overlay assets.

`tests/test_webhook_callbacks.py`, included in the patch, exercises authenticated
challenges, signed UTF-8 messages, signature-only callbacks, message/read/bot/comment/
meeting/card/reaction dispatch, ordinary nested content, independent accounting
windows, and anomaly bookkeeping using a few direct state operations. It uses the
plugin's existing isolated-home fixtures and mocked event consumers.

Run from a Hermes checkout with the prepared test interpreter:

```sh
HERMES_PYTHON=/path/to/test/python scripts/run_tests.sh /path/to/patched/feishu/tests/test_webhook_callbacks.py
```

Validation on macOS/Python 3.14: all 19 new tests passed. On pristine 2.0.1, 17
passed and two accounting/bounds contracts failed. A broader seven-file benign
suite passed 58 tests; `test_uncached_topic_fetches_newest_message_before_sending`
in `test_feishu_thread_media_routing.py` failed identically on the pristine plugin
(the installed SDK fixture recorded no list call). That unrelated baseline failure
is retained for visibility. The new helper and tests pass Ruff; the adapter retains
four pre-existing Ruff findings outside the edited functions. The helper passes
the project's cyclomatic-complexity ceiling of 20.
