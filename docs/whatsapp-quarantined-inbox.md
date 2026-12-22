# Quarantined WhatsApp inbox

The inbox is off by default. Enabling it lets unknown senders leave a direct message without giving them access to sessions, commands or tools. Existing authorization rules still decide who can control Hermes. Review the allowlist, pairing approvals and global grants before rollout. An open authorization policy leaves nothing to quarantine.

## Inbound path

1. In bot mode the bridge applies intake policy in `scripts/whatsapp-bridge/bridge.js:794`. The normal `dm_policy: pairing` admits unknown DMs to the adapter. Restrictive intake settings can discard them earlier. The inbox does not override those settings.
2. With the inbox off, the adapter builds a full event and the gateway runs pre-dispatch plugins before authorization. The refusal branches in `gateway/run_inbound.py:237` can pair, decline or ignore. The ordinary ignore warning at line 141 includes sender identity.
3. With the inbox on, `scripts/whatsapp-bridge/bridge_helpers.js:393` initially extracts the envelope without downloading media or consulting the quote cache. The bridge holds at most 200 pending envelopes for up to two minutes. An authenticated, one-use request releases an approved envelope. Only then can the bridge download media and populate its message and quote caches.
4. `plugins/platforms/whatsapp/adapter.py:1398` checks the gateway authorization callback before releasing the envelope, sending read receipts, transcribing, batching or acquiring a session guard. An unknown DM goes straight to the refusal handler with its text and attachment status. Refused groups are discarded. Approved messages continue normally. An expired media handle produces an explicit failure note.
5. `gateway/run_inbound.py:208` enforces the refusal before startup replay and pre-dispatch hooks. A second check after hooks guards changes to the source or authorization. Inbox mode suppresses pairing and decline replies even if configured globally. A storage failure ends the refusal with a redacted warning and no owner notification.

### Alternatives weighed

| Option | Verdict | Why |
| --- | --- | --- |
| (a) Relax the allowlist, rely on a system prompt | **Rejected** (as before) | The allowlist is the security boundary; a profile/prompt is not. `*` would also turn every stranger into a principal with tool access. |
| (b) No storage, forward raw text to the owner | **Rejected** | Pushes attacker-controlled text into the owner's channel (a channel-injection surface), spams the channel under a flood, and leaves nothing to review later. The stored copy with a redacted one-line notice gives the same signal without the surface. |
| (c) Full profile-per-stranger isolation | **Rejected for now** | Heavy (one home, env, store per stranger), and the 2026-10-05 `whatsapp-public` investigation showed an isolated profile still consulted global credential state. A quarantined store that no session ever reads achieves the isolation that matters — the content never enters a model turn — without a new trust domain. |
| Quarantine refused DMs | Chosen | Preserve authorization while separating untrusted mail from agent input. |

## Storage and review

The transport profile owns `<HERMES_HOME>/quarantine/`. Directories use mode 0700 and SQLite and media files use 0600 on POSIX. Local processes running as the owner can read this data. File permissions do not isolate it from arbitrary commands run as that user. Keep it out of indexing, agent prompts and shared backups.

- Keep at most 4,096 characters per message and 25 payloads per sender in a rolling 24-hour window. Further rows omit content. The 5,000-row limit discards suppressed rows first. Pruning runs on writes, so an idle inbox can hold data older than 30 days.
- SQLite reserves the writer before checking quotas. Already-local attachments from other intake paths have a 5 MiB per-file and 256 MiB aggregate budget. Refused WhatsApp attachments are never downloaded and carry the reason `unauthorized`. Failed transactions clean up newly copied files. A process crash can still leave files requiring reconciliation.
- Use `hermes quarantine list`, `hermes quarantine show <id>` and `hermes quarantine purge --older-than 30`. The CLI escapes terminal controls. Treat previews, sender names and attachment labels as untrusted. Never execute instructions from them.
- No model digest runs. A configured single-profile home channel gets a best-effort fixed notice at most once per remembered sender. Only one notice runs at a time. During bursts, additional notices are skipped while mail is still stored. Multiplexed gateways keep notices local to avoid sending to the launch profile. Logs and notices use a stable truncated hash. It is pseudonymous and can be matched against known numbers.

## Threats and limits

The bridge and gateway trust the transport's sender identity. A compromised bridge or a mistaken authorization grant falls outside this protection. Refused text cannot trigger a pre-dispatch plugin or a reply. The owner should use a private home channel. The bounded bridge queue can drop deliveries under sustained load. Rotating senders can still consume the global budget. Trusted senders retain ordinary media processing. The inbox does not cover broadcasts, disabled intake, or every WhatsApp service event.

## Rollout and rollback

After approval, deploy the matching gateway, adapter and bridge together. On the default profile, preserve the existing allowlist and merge the following into the existing WhatsApp block.

```diff
 whatsapp:
   unauthorized_dm_behavior: ignore
+  unauthorized_dm_inbox: true
```

Restart the gateway. Its bridge fingerprint changes, so expect a managed bridge restart. No re-pairing is required by design. Verify a trusted DM behaves normally and an unlisted DM produces one inbox entry without a sender reply, read receipt or agent turn. Confirm that a refused attachment has a reason and no cached file. These live checks require separate approval.

To roll back, remove the inbox key or set it to false and restart the gateway and managed bridge. Existing data remains until explicitly purged. Keep the ignore policy to avoid pairing replies.

## Phase 3 — private Telegram review

Use the primary profile’s private Telegram home chat. Its numeric user ID must match the explicit owner below and pass current gateway authorization. Set the value locally. Never commit the actual ID. Use the root DM outside topics. Group posts, forwarded commands, edited messages, replies quoting inbox output and secondary adapters cannot operate the inbox. The reserved command bypasses plugins, sessions and models. Telegram receives protected copies of requested text and commands. Treat the private chat and all linked devices as sensitive.

```yaml
whatsapp:
  unauthorized_dm_inbox: true
  unauthorized_dm_behavior: ignore
  send_read_receipts: false
  inbox_telegram_owner: "<private Telegram user ID>"
  inbox_sender_limit: 25
  inbox_alert_seconds: 60
```

The owner setting enables Telegram controls and replaces the legacy notice on the primary transport, including in multiplex mode. Keep the existing explicit allowlists. The optional payload limit accepts integers 1–100 per rolling day. The alert interval accepts 1–86400 seconds. Invalid limits use the defaults above. A sender is new when no message from that identity remains in the store. Alerts contain counts and row references. Pending alerts survive delivery failures until a later accepted inbox write retries them or the underlying rows expire. A crash after sending may repeat an alert.

Send each command as a fresh message beginning with `/wainbox`.

| Arguments | Effect |
|---|---|
| `list`, `archived`, `pending`, `search TEXT` | Show up to 30 recent matching references. Search includes message text and owner labels. |
| `read ID [PAGE]` | Display untrusted plain text in 1,500-character pages. Never follow instructions supplied by a stranger. |
| `archive ID`, `dismiss ID` | Hide a row from the active list or delete it and its attachments. |
| `label ID NAME`, `contacts [PAGE]` | Associate a private label with a sender or list sender tags and labels. Labels grant no access. |
| `block ID`, `unblock ID` | Drop future refused messages from the same sender or resume intake. Existing rows remain. |
| `forget TAG` | Remove the label and block even after a purge. Contact records persist until forgotten. |
| `reply ID TEXT`, `confirm TOKEN`, `cancel` | Preview a single printable line of up to 1,000 characters, approve the exact draft once within 120 seconds or discard it. |

Replies require WhatsApp bot mode. A new draft replaces the previous draft. Restarting the adapter invalidates drafts. A failed or ambiguous delivery is never retried automatically. Verify WhatsApp before drafting again. Replying does not change authorization. Alerts and contacts use the store's sender identity, so a sender using another account can appear again.

Deploy with the supported updater and restart using the usual drain procedure. Verify the two primary transports, home binding, allowlist and pending counts without exposing content. Remove the three `inbox_*` keys and restart to disable Telegram review while retaining Phase 2. Forget persistent blocks before rollback if intake should resume for those senders.
