# Unattended gateway resumption

Set `HERMES_UNATTENDED_RESUME=1` in the gateway service environment before starting the gateway. Use the normal graceful restart procedure. The default is off. Remove the variable and restart to disable future recovery. Disabling does not cancel work already queued. Use Stop for active work.

On SQLite, a gateway restart can return an interrupted text request or agent-only scheduled fire to its original queue. The next owner checks the request, generation, age, worker state and checkpoint evidence. The original request keeps its place ahead of later messages. Look for `Resuming interrupted model request` in the gateway log and verify the terminal result under the same admission ID.

The retry window covers a model request or a verified delegation round. A new model request can incur another provider charge. Local file and skill reads can satisfy a matching tool request once after their results are recorded. Recovery stays off while a read is in flight. Browser and network tools disable retries. Completed child results are supplied as bounded context. After restoring a child, the turn cannot launch another delegation, even for new work. The model may choose different next steps. Recovery is limited to two retries per admission and waits expire after seven days.

Commands, media, scripts, monitors, active managed workers, unverified children, stopped turns, visible streamed replies and potentially mutating tools are excluded. Existing interruption handling applies when proof is missing. Do not use this to retry an uncertain external action. This mechanism requires a gateway restart and does not itself supervise the process.

Run `scripts/run_tests.sh tests/persistence_sqlite/authority/test_model_resumption.py tests/gateway/test_session_authority.py tests/gateway/test_session_cron.py` in an isolated test environment.
