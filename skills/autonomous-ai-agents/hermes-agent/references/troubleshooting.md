# Troubleshooting

### Voice not working
1. Check `stt.enabled: true` in config.yaml
2. Verify provider: `python -c "import pm; pm.sync_venv(['stt-whisper'], explicit=True)"` or set API key
3. In gateway: `/restart`. In CLI: exit and relaunch.

### Tool not available
1. `hermes tools` — check if toolset is enabled for your platform
2. Some tools need env vars (check `.env`)
3. `/reset` after enabling tools

### Model/provider issues
1. `hermes doctor` — check config and dependencies
2. `hermes auth` — re-authenticate OAuth providers (or `hermes auth add <provider>`)
3. Check `.env` has the right API key
4. **GitHub Copilot** (`copilot` / `copilot-acp`) lives in the `github-copilot` labs plugin (`hermes plugins install github-copilot`); sign in with `hermes auth add copilot` — `gh` CLI logins are not read.

### Changes not taking effect
- **Tools/skills:** `/reset` starts a new session with updated toolset
- **Config changes:** In gateway: `/restart`. In CLI: exit and relaunch.
- **Code changes:** Restart the CLI or gateway process

### web_extract shows a stale page (result caching)
`web_search`/`web_extract` cache results for 20 minutes (PR #94618) — a
repeat fetch of the same URL within the TTL is served from cache, which
can look like "my website changes aren't showing up."

Automatic carveouts (always fetched live, never cached):
- localhost / 127.0.0.1 / `*.local` / `*.localhost` / single-label LAN
  hostnames / private + link-local IP ranges (dev servers, hot-reload
  builds, chat-GUI artifact previews)
- URLs matched by `security.website_blocklist`
- failed responses and keyless-rescue-served responses

Developing a site tested over the PUBLIC internet (Vercel/Netlify
preview, ngrok/cloudflared tunnel, staging domain)? Public DNS isn't
auto-carved-out — list the host in config.yaml:

```yaml
web:
  cache_exempt_hosts:      # always fetched live; effective immediately
    - mysite.vercel.app
    - "*.ngrok-free.app"
    - mysite.dev           # suffix match: also covers preview.mysite.dev
```

Blunt instruments: `web.cache_ttl_minutes: 1` (min) or
`web.cache_enabled: false` disables both caches entirely.

### Skills not showing
1. `hermes skills list` — verify installed
2. `hermes skills config` — check platform enablement
3. Load explicitly: `hermes -s name` (or the skill's own `/<name>` slash command)

### Gateway issues
Check logs first: `read_file` the last page of `~/.hermes/logs/gateway.log` (offset from `total_lines`), or `search_files` it for `[Ff]ailed to send|[Ee]rror` (matches come back oldest first, 50 at a time: for the newest, repeat with `offset` 50, 100, … until a call returns fewer than 50).

Common gateway problems:
- **Gateway dies on SSH logout**: Enable linger: `sudo loginctl enable-linger $USER`
- **Gateway dies on WSL2 close**: WSL2 requires `systemd=true` in `/etc/wsl.conf` for systemd services to work. Without it, gateway falls back to `nohup` (dies when session closes).
- **Gateway crash loop**: Reset the failed state: `systemctl --user reset-failed hermes-gateway`

### Telegram approval buttons missing in a private topic

1. Confirm the receiving bot, profile, topic and approximate time. Look for inline buttons under the message. A working clarification prompt or a test in another topic leaves this approval path unverified.
2. For an authorized live check, wait for the turn and any pending approval to finish. Have the owner send `/approvals test-card` once as a new message in that private topic. Never retry the protected action to reproduce a display issue.
3. Expect one **Telegram approval display test** card with **Once** and **Deny** and no copy in the main chat. If anything differs, stop without tapping or resending. Otherwise have the owner tap **Deny** once and confirm that the decision replaces the buttons.
4. When log access is authorized, filter on the gateway host by time and `request_id`. Share only sanitized results. Keep message bodies, command text, account IDs and raw log lines private.

| Evidence | What it establishes |
| --- | --- |
| Usage reply after `/approvals test` | The gateway parsed a mode command. Leave the mode unchanged. Confirm no card is pending before using `/approvals test-card`. The local CLI policy test sends no card. |
| No diagnostic start found | Intake is unconfirmed. Check whether the owner sent the message and whether the running gateway supports the test. |
| `Telegram approval acknowledged` | Compare `requested_thread` and `returned_thread` with the intended topic. Check `requested_anchor` against `returned_anchor` when replies are enabled. Inspect `placement` and `keyboard` separately. A missing field leaves that detail unknown. Even a match cannot establish that the owner saw the card. |
| `Telegram approval send failed` | If `ambiguous=True`, the card may have arrived. Avoid duplicate sends. If placement failed, check for a notice in the intended topic. |
| `Telegram approval callback received` | A tap reached the gateway. Check for `resolved=1` on the same request and message, then `resolved=True denied=True` on the diagnostic finish record. |
| Timeout or missing callback | No confirmed decision. A timeout leaves the operation blocked. Verify visible button removal separately with the owner. |

### Platform-specific issues
- **Discord bot silent**: Must enable **Message Content Intent** in Bot → Privileged Gateway Intents.
- **Slack bot only works in DMs**: Must subscribe to `message.channels` event. Without it, the bot ignores public channels.
- **Historical upstream Windows issues (unsupported in this fork)** (`Alt+Enter` newline, WinError 10106, UTF-8 BOM config, line endings): see `references/windows-quirks.md`.

### Auxiliary models not working
If `auxiliary` tasks (vision, compression, session_search) fail silently, the `auto` provider can't find a backend. Either set `OPENROUTER_API_KEY` or `GOOGLE_API_KEY`, or explicitly configure each auxiliary task's provider:
```bash
hermes config set auxiliary.vision.provider <your_provider>
hermes config set auxiliary.vision.model <model_name>
```

### "Reset permissions" / auto-approving everything
See `references/security-privacy.md` — wipe the "Always allow" stores, don't touch yolo mode.

