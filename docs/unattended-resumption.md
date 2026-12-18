# Unattended gateway resumption

Set `HERMES_UNATTENDED_RESUME=1` in the gateway service environment before starting the gateway. Use the normal graceful restart procedure. The default is off. Remove the variable and restart to disable future recovery. Disabling does not cancel work already queued. Use Stop for active work.

On SQLite, a gateway restart can return an interrupted text request or agent-only scheduled fire to its original queue. The next owner checks the request, generation, age, worker state and checkpoint evidence. The original request keeps its place ahead of later messages. Look for `Resuming interrupted model request` in the gateway log and verify the terminal result under the same admission ID.

The retry window covers a model request or a verified delegation round. A new model request can incur another provider charge. Local file and skill reads can satisfy a matching tool request once after their results are recorded. Recovery stays off while a read is in flight. Browser and network tools disable retries. Completed child results are supplied as bounded context. After restoring a child, the turn cannot launch another delegation, even for new work. The model may choose different next steps. Recovery is limited to two retries per admission and waits expire after seven days.

Commands, media, scripts, monitors, active managed workers, unverified children, stopped turns, visible streamed replies and potentially mutating tools are excluded. Existing interruption handling applies when proof is missing. Do not use this to retry an uncertain external action. This mechanism requires a gateway restart and does not itself supervise the process.

Run `scripts/run_tests.sh tests/persistence_sqlite/authority/test_model_resumption.py tests/gateway/test_session_authority.py tests/gateway/test_session_cron.py` in an isolated test environment.

## Recovery watchdog for live turns

With unattended resumption enabled, an eligible gateway turn can reconnect to a silent model while the gateway stays up. This includes agent-only cron fires. The request runs under the original admission and authorization. The watchdog never starts a second conversation or fires the scheduled job again.

The implicit request deadline is capped at half the shorter positive inactivity limit (turn liveness and gateway or cron inactivity). With the usual 600-second turn limit this gives the transport up to 300 seconds of silence. A shorter native timeout still wins. The stream timer measures gaps between chunks. A non-streaming request has no visible progress until it returns. Codex Responses retains its own progress timers. Provider-specific stale timeouts and explicit transport overrides retain precedence. Set `agent.turn_liveness.timeout_s` to zero to opt out of the liveness watchdog and this early deadline. That setting also disables the existing turn-liveness abort. The normal transport retry policy remains in effect.

Hermes retires the failed request through its transport, then applies existing retry, fallback, cancellation and billing limits. A retry can incur another model charge. A user Stop remains final. A stuck tool, script, pending approval or uncertain side effect cannot be restarted by this watchdog. The existing inactivity handlers can interrupt stalled work. Check the gateway log for `Recovery watchdog admission=` and the committed outcome. Completed recoveries and user cancellations log at INFO. Failed recovery or an inactivity abort logs at ERROR. There is no separate outbound alert. A completed admission verifies execution, not delivery by a third-party messaging service.
