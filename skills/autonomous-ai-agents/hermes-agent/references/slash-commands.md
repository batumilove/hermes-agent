# Slash Commands (In-Session)

Registry of record: `hermes_cli/commands.py` (`COMMAND_REGISTRY`) — every
consumer (autocomplete, `/help`, Telegram menu, Slack mapping) derives from
it. New commands land often; `/help` in-session is always authoritative.
(CLI) = interactive CLI/TUI only. (GW) = gateway platforms only.

### Session
```
/new (/reset) [name]     Fresh session
/clear                   Clear screen + new session (CLI)
/retry                   Resend last message
/undo [N]                Back up N user turns and re-prompt
/title [name]            Name the session
/prompt (/compose)       Compose next prompt in $EDITOR (CLI)
/compress (/compact)     Compress context ('here [N]' keeps N turns; --preview)
/stop                    Kill background processes
/rollback [N]            List/restore filesystem checkpoints
/diff [mode] [--stat]    Git changes in cwd (staged|all|session modes)
/backup snapshot [sub]   Create/restore Hermes config+state snapshots (CLI)
/bg <prompt>              Run a prompt in a separate background session
/btw <question>           Ask a side question about the current conversation without interrupting it
/queue (/q) <prompt>     Queue prompt for next turn
/steer <prompt>          Inject a message after the next tool call
/agents (/tasks)         Show active agents and running tasks
/goal [text|sub]         Standing goal across turns (Ralph loop); durable across gateway restarts, fail-closed pause on permanent/unknown errors. Sub: status|show|draft <obj>|pause|resume|clear, add|remove|subgoals, wait <pid> [reason]|unwait, gate add|list|remove|clear
                           status = one-line "N/20 turns" (turns_used/max_turns) + subgoals/contract/gates; show = status + completion contract (render_contract). pause keeps turns_used, drops the wait barrier; resume resets turns_used to 0, rejection/failure counters and advances round (reset_budget default), clears blocker checks — only after you changed the goal/gate/env; a replaced goal starts at round 1 and logs. 3 equivalent unsupported completion claims pause with a `stalled:` reason; the judge's sanitized rejection reason is fed to the next continuation
/goal add|remove|subgoals Add/manage extra criteria on the active goal (/goal add <criterion>; /goal subgoals; /goal remove <N|all>)
/branch (/fork) [name]   Branch the session
/resume [name]           Resume a named session
/handoff <platform>      Hand live session off to a messaging platform (CLI)
/status                  Session, model, token, and context info
/redraw                  Force full UI repaint (CLI)
```

### Configuration
```
/config                  Show config (CLI)
/model [name] [--global] Switch model (session-scoped by default)
/personality [name]      Set a personality
/reasoning [level|show|hide] Reasoning effort/display (none..xhigh|max|ultra)
/fast [normal|fast]      Priority/fast processing tier
/verbose                 Cycle tool progress: off → new → all → verbose → log (CLI); /verbose focus = focus view
/voice [on|off|tts]      Voice mode
/approvals [manual|smart|off] Show or set the persistent approval mode
/yolo                    Toggle approval bypass
/busy [queue|steer|interrupt] How messages behave while working (CLI + gateway)
/footer [on|off]         Gateway runtime-metadata footer on replies
/skin [name]             Change theme (CLI)
/statusbar (/sb)         Toggle status bar (CLI)
/statusbar battery [on|off] Battery indicator in status bar (CLI)
/statusbar indicator [style] TUI busy indicator: kaomoji|emoji|unicode|ascii (CLI)
/timestamps (/ts) [on|off] Message timestamps (CLI)
/model --runtime [auto|codex_app_server] Codex runtime toggle
```

### Tools & Skills
```
/tools [list|enable|disable] Manage tools (CLI)
/toolsets                List toolsets (CLI)
/skills                  Search/install/manage skills (CLI)
/bundles                 List skill bundles (/<name> loads several skills)
/learn <source>          Learn a reusable skill from dirs/URLs/this chat
/memory [pending|approve|reject] Review pending memory writes / approval gate
/pet [toggle|list|<slug>] Petdex mascot control (CLI)
/pet hatch <description> Generate a new pet from a description (CLI)
/cron [sub]              Manage scheduled tasks (CLI)
/suggestions (/suggest)  Review suggested automations
/blueprint (/bp) [name]  Set up an automation from a blueprint
/curator [sub]           Skill maintenance (status, run, pin, archive, …)
/kanban [sub]            Multi-profile collaboration board
/moa <prompt>            One prompt through the Mixture-of-Agents preset
/reload                  Reload .env into the running session (CLI)
/reload mcp              Reload MCP servers
/reload skills           Re-scan skills directory
/browser [connect|status] CDP connection to your live browser (CLI)
/plugins                 List plugins (CLI)
```

### Gateway
```
/approvals test-card      Test inline buttons in a Telegram private topic (GW)
/approve [session|always]  Approve a pending dangerous command (GW)
/deny [all] [reason]       Deny a pending dangerous command (GW)
/restart                   Restart gateway after draining active runs (GW)
/sethome                   Set current chat as home channel (GW)
/topic [off|help]          Telegram DM topic sessions (GW)
/platforms [pause|resume|list] Pause/resume a failing platform (GW)
```

For `/approvals test-card`, the owner sends a new message in the intended private topic while idle. The usual `/approvals` access rules apply. See `references/troubleshooting.md` for the **Deny** check. The CLI's `hermes approvals test` evaluates policy locally and sends no card.

### Info
```
/help [page]             Show commands (/help <page> browses everything, paginated)
/usage [reset]           Token usage and rate limits
/insights [days]         Usage analytics
/whoami                  Slash-command access level (admin/user)
/profile                 Active profile info
/platforms               Platform connection status
/journey (/learning)     Learned skills + memories timeline (CLI)
/billing [topup|upgrade] Nous balance; topup adds credits, upgrade changes plan
/copy [N]                Copy last response to clipboard (CLI)
/paste                   Attach clipboard image (CLI)
/image <path>            Attach a local image file (CLI)
/update                  Update Hermes to latest
/version (/v)            Show version
/debug [upload|nous upload|local]  Privacy notice; `upload` uploads debug report
```

### Exit
```
/quit (/exit) [--delete] Exit CLI; --delete also removes session history
```
