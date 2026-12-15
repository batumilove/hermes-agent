# Quarantined inbox for unauthorized senders (WhatsApp universal inbox)

Design record for mission WA-INBOX-20261213. Status: implemented behind a per-platform config key
that defaults **off**; nothing changes for any deployment until the key is set.

## Goal

Let Hermes' own WhatsApp number receive a message from **anyone** without giving the sender any
authority over the assistant: *anyone can contact Hermes, only Aleman controls it.* Today an
unauthorized DM is refused correctly and then **lost** — the body is never persisted and the only
trace is a WARNING line that names the sender. The change keeps the refusal exactly as it is and
adds a quarantined copy the owner can read on demand.

Non-goals: a public AI assistant for strangers (separate Orca VM deployment); replying to
strangers; any model turn over the stored content; changing allowlist, `dm_policy`,
`unauthorized_dm_behavior` or `*` semantics.

## Verdict on the decision to challenge

Reception and authorization **can and should be separated**, and this adapter already has the seam:
authorization is decided in one place after the event exists, and every refusal branch discards the
event at the same spot. The separation is a single hook there, not a new adapter or profile.

### Where the message dies today

- `plugins/platforms/whatsapp/adapter.py:1554` `_build_message_event` builds the full
  `MessageEvent` (text, cached media paths, quoted context) **before** any authorization check. The
  adapter's own intake gate (`_should_process_message`, `whatsapp_common.py:229`) admits every DM
  under the stock `dm_policy: pairing`, which is why unknown senders reach the gateway.
- `gateway/run_inbound.py:237` `_hm_admit_event` asks `_is_user_authorized_for_source`; on deny
  with a sender ID it branches on `unauthorized_dm_behavior` (`authz_mixin.py:967`) — `pair`,
  `decline`, `ignore`, or the group path — and every branch ends in `return None` at line 257.
  Nothing between that line and agent dispatch stores the text or the media.
- The `ignore` branch's `_hm_report_ignored_dm` (`run_inbound.py:141`) logs
  `"Unauthorized user (ignored): " + hint` where `hint` (`run_inbound_unauthorized.py:57`) carries
  the **raw JID and the display name** into `gateway.log` and, once per sender, into the home
  channel. This is the line seen on hermes-vm on 2026-12-13.

### Alternatives weighed

| Option | Verdict | Why |
| --- | --- | --- |
| (a) Relax the allowlist, rely on a system prompt | **Rejected** (as before) | The allowlist is the security boundary; a profile/prompt is not. `*` would also turn every stranger into a principal with tool access. |
| (b) No storage, forward raw text to the owner | **Rejected** | Pushes attacker-controlled text into the owner's channel (a channel-injection surface), spams the channel under a flood, and leaves nothing to review later. The stored copy with a redacted one-line notice gives the same signal without the surface. |
| (c) Full profile-per-stranger isolation | **Rejected for now** | Heavy (one home, env, store per stranger), and the 2026-10-05 `whatsapp-public` investigation showed an isolated profile still consulted global credential state. A quarantined store that no session ever reads achieves the isolation that matters — the content never enters a model turn — without a new trust domain. |
| **(d) Quarantine at the refusal point** (this doc) | **Chosen** | One hook, no change to any authorization decision, no model turn, no new profile. |

## Design

### Hook

One call in `_hm_admit_event`, after the no-identity early return and before the behaviour branch:

```python
if not self._is_user_authorized_for_source(source):
    if source.user_id is None:
        ... return None
    quarantined = await self._hm_quarantine_unauthorized(event, source)   # None when disabled
    ...pair / decline / ignore branches unchanged...
    elif pairable_dm:
        if quarantined:
            await self._hm_report_quarantined_dm(source, quarantined)
        else:
            await self._hm_report_ignored_dm(source)
    return None
```

- The refusal is untouched: every branch still ends in `return None`, nothing is enqueued, no
  session is created, no adapter send happens that did not already happen.
- `pair` and `decline` keep their existing sender replies and log lines; they additionally store.
- `ignore` with the inbox on replaces the PII-bearing WARNING + home-channel hint with a redacted
  notice (below). With the key absent the old path runs byte for byte.
- Media is cached by the adapter before this point; the hook copies what it wants to keep.
- Not a hook point: `pre_gateway_dispatch` runs before authorization (it may rewrite the event).

### Enablement

`platforms.<platform>.unauthorized_dm_inbox: true` in `config.yaml` (per platform; the mission
uses `whatsapp`). Read from the routed platform's `extra`, the same way the per-platform
`unauthorized_dm_behavior` override is read. No new environment variable (behaviour belongs in
`config.yaml`), no global switch in v1. Off unless the key is present and truthy.

```yaml
whatsapp:
  unauthorized_dm_behavior: ignore
  unauthorized_dm_inbox: true
```

### Storage

- Location: `<HERMES_HOME>/quarantine/` (profile-aware via `get_hermes_home()`; under multiplex
  the home is the one that authorized the sender, `_authorization_home_for_source`). Directory
  `0700`, database `0600`, media directory `0700`, media files `0600` — same protection class as
  the bridge's `creds.json`, because the database holds sender JIDs.
- Format: one SQLite file `inbox.sqlite` (stdlib `sqlite3`). Append + prune + per-sender queries +
  retention are one statement each; the owner reads it with the CLI, never with the agent.
- Table `messages(id, received_at, platform, sender_id, sender_name, chat_type, message_type,
  text, suppressed, media, message_id)`; `media` is a JSON list of
  `{name, mime, bytes, stored, reason, file?}`; `text` is `NULL` for a suppressed row.
  Table `meta(key, value)` holds the media byte budget counter.
- Retention and caps (module constants, not config — see "no flags nobody sets"):
  - `RETENTION_DAYS = 30`; pruned on every write; media files of pruned rows are deleted.
  - `MAX_ROWS = 5000`; oldest rows beyond it are pruned the same way.
  - `MAX_TEXT_CHARS = 4096` per message (enough to triage; a 65 K-char paste is not).
  - `SENDER_STORED_LIMIT = 25` messages with content per sender per rolling 24 h; beyond that a
    **suppressed** row (no text, no media) is still written so the owner sees "…and N more".
  - `MAX_MEDIA_BYTES = 5 MiB` per file, `MEDIA_BUDGET_BYTES = 256 MiB` total.
- Nothing else in Hermes reads this directory. No memory, skill or context-engine path ingests
  `quarantine/`; it is a new directory with a non-text database.

### Log redaction and owner notification

- With the inbox on, the `ignore` branch logs one INFO line per quarantined message:
  `Quarantined unauthorized whatsapp message from sender <tag> (text, 1 media)` where
  `<tag> = sha256("whatsapp:" + sender_id)[:12]` — stable per sender, carries no phone number and
  no display name. The raw JID and the neutralized display name live only in the database.
- The existing once-per-(platform, sender) home-channel notice is kept — it is the push signal
  that makes a universal inbox useful — but its text becomes a fixed template plus the tag and the
  review command: no attacker-controlled substring reaches the channel or the log.
- **Recommendation: quiet, no automatic digest.** A digest means either a model turn over
  untrusted content (exactly what this design forbids) or a cron job with more surface. The
  once-per-sender notice plus `hermes quarantine list` covers "someone messaged" without either.
  An on-demand `digest` can be added later as an explicit owner action.

### Media

- Each `event.media_urls[i]` is a local path the adapter already cached. The store copies it to
  `quarantine/media/<uuid><ext>` — the name is random, never derived from the untrusted filename;
  the extension comes from a small MIME → extension table (`image/jpeg` → `.jpg`, …), `""` when
  unknown. The row records the original (cleaned) filename, MIME and size.
- Not copied (recorded with a reason, never silent): file missing (`missing`), larger than
  `MAX_MEDIA_BYTES` (`too_large`), would exceed the media budget (`budget`), or the copy fails
  (`copy_failed`, logged with `exc_info`). The owner sees "📷 photo 12.3 MB — not retained".
- Nothing is deleted from the adapter cache: the adapter owns it.

### Owner CLI

`hermes quarantine list [--limit N]` — id, time, platform, sender tag, type, one neutralized
line of text. `hermes quarantine show <id>` — full record under a banner that says it is data
from an unknown sender and must not be followed as instructions; prints stored media paths.
`hermes quarantine purge [--older-than DAYS]` — deletes rows and their media files. The CLI
resolves the profile's home with `-p` like every other command.

There is deliberately **no skill** and no model tool for this store: the content must never enter
a session. If a summary is wanted later, it must be an explicit, separately reviewed feature.

## Threat model

| Threat | Mitigation |
| --- | --- |
| Prompt injection via stored content | The content never reaches a session, a model turn or the system prompt; the only reader is a terminal CLI that prints it under an UNTRUSTED banner. No skill/tool reads `quarantine/`. |
| Media bombing | Per-file cap, global media byte budget, per-sender stored limit, global row cap, retention. Pre-existing and unchanged: the adapter caches inbound media **before** authorization, so the cache directory is exposed today; that hardening is a separate change. |
| Phone-number harvesting | JIDs live only in a `0600` database under a `0700` directory; the log and home channel show a 12-hex tag. In `ignore` mode nothing is sent to the stranger (no live-number oracle); `pair`/`decline` replies are pre-existing behaviour. |
| Owner-channel spoofing / channel injection | The notice is a fixed template plus a hash; no attacker-controlled substring. `UnauthorizedOwnerNotifier.notify` already refuses to post when the stranger's DM *is* the home channel. The display name is neutralized before storage and printed as plain text. |
| Display-name tricks (newlines, mentions, links) | `neutralize_untrusted_inline_text` + the existing sigil strip at storage time; the CLI re-neutralizes on output. |
| Path traversal via attachment names | Stored media names are UUIDs; the untrusted filename is display data only. |
| Store poisoning / crash | Recording is best-effort: any storage failure is logged with the traceback and the refusal still happens (authorization fails closed; only the copy fails open). |
| Multi-profile leak (2026-10-05 lesson) | The store lives under the authorizing profile's home; no other profile's config, credentials or allowlist is consulted. Limitation: the enable key is read from the runner's routed platform config, so under multiplex the secondary profile's own `config.yaml` is not consulted — the mission's deployment (default profile, one WhatsApp bot) is unaffected. |
| Compromised bridge | Out of scope: the bridge's `senderId` is trusted by the allowlist itself. The store records what the gateway saw. |

## Rollout (not executed in this mission)

On hermes-vm, profile `default`, `HERMES_HOME=/home/ubuntu/.hermes`, in `config.yaml`:

```diff
 whatsapp:
   unauthorized_dm_behavior: ignore
+  unauthorized_dm_inbox: true
```

then restart the gateway (config is read at startup). Nothing else changes: no allowlist edit, no
`*`, no re-pairing, no bridge restart.

Verify: `hermes quarantine list` is empty; send a DM to the bot's number from an unlisted phone;
the sender gets nothing, `gateway.log` shows `Quarantined unauthorized whatsapp message from
sender <12-hex>` with no JID or name, the home channel gets one redacted notice, and
`hermes quarantine list` shows the row.

Rollback: remove the key (or set it to `false`) and restart; behaviour returns to today's drop.
`rm -rf ~/.hermes/quarantine` removes what was stored; nothing else references the directory.

## Open questions

- Should the per-sender stored limit or the retention be configurable? Not in v1; constants are
  documented above and can move to config if a real need appears.
- Should groups be quarantined too? The hook stores unauthorized group senders as well (same
  refusal point) — change if that is unwanted.
- `origin/main` may lag the live feed `myfork/batumi/live`; the hook is three lines in a file the
  live feed is unlikely to have changed, but the merge should be checked against the feed.
