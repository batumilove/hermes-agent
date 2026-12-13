"""Gateway command dispatch within lifecycle restart ownership."""
import sys
from contextvars import ContextVar
from pathlib import Path
from hermes_cli._startup_fast import project_root_str
_GATEWAY_RESTART_LEASE_HELD = ContextVar("gateway_restart_lease_held", default=False)


def _restart_lease_home(args):
    from hermes_cli import gateway as gw, gateway_service_owner
    from hermes_constants import account_default_hermes_home

    home = gw.get_hermes_home()
    if gw.supports_systemd_services() and gw._select_systemd_scope(getattr(args, "system", False)):
        pinned = gw._hermes_home_from_systemd_unit_file(system=True)
        if pinned:
            gateway_service_owner.note_system_unit_home(pinned)
            if gateway_service_owner.foreign_service_home_account(home):
                from gateway.lifecycle_lease import inspect_lifecycle_lease
                from hermes_cli.lifecycle_coordination import LifecycleCoordinationBlocked

                caller = account_default_hermes_home()
                if caller.resolve() == home.resolve():
                    from hermes_cli.gateway_lifecycle_guards import refuse_while_sessions_live

                    refuse_while_sessions_live("restart", args)
                    raise LifecycleCoordinationBlocked("the system unit shares the caller's default lease home")
                if inspect_lifecycle_lease(home=home)["status"] != "absent":
                    raise LifecycleCoordinationBlocked("cannot claim another service account's lifecycle lease")
                return caller
    return home


def _gateway_command_inner(args):
    from hermes_cli.gateway import (
        _GATEWAY_SUBCOMMANDS, print_error, print_warning,
    )
    subcmd = getattr(args, "gateway_command", None)
    if subcmd == "restart" and not _GATEWAY_RESTART_LEASE_HELD.get():
        from gateway.systemd_scope import _is_supervised_gateway_process

        if _is_supervised_gateway_process():
            print_error(
                "Refusing to restart the gateway from inside the gateway process.\n"
                "This command was blocked to prevent restart loops.\n"
                "Use `hermes gateway restart` from a shell outside the running gateway."
            )
            sys.exit(1)

        from hermes_cli.lifecycle_coordination import (
            LifecycleCoordinationBlocked,
            acquire_cli_lifecycle_transaction,
            lifecycle_coordination_available,
        )

        try:
            lease = None
            if lifecycle_coordination_available():
                lease = acquire_cli_lifecycle_transaction(
                    home=_restart_lease_home(args),
                    repo_root=Path(project_root_str()),
                    purpose="gateway-restart",
                    operation="hermes-gateway-restart",
                )
            else:
                print_warning(
                    "Lifecycle coordination is unavailable on this platform; "
                    "continuing with the existing restart path."
                )
        except LifecycleCoordinationBlocked as exc:
            print_error(
                f"Gateway restart blocked by lifecycle coordination: {exc}\n"
                "Inspect ownership with `hermes lifecycle-lease inspect`."
            )
            sys.exit(2)

        token = _GATEWAY_RESTART_LEASE_HELD.set(True)
        primary: BaseException | None = None
        try:
            return _gateway_command_inner(args)
        except BaseException as exc:
            primary = exc
            raise
        finally:
            _GATEWAY_RESTART_LEASE_HELD.reset(token)
            try:
                if lease is not None:
                    lease.release()
            except BaseException as release_exc:
                if primary is not None:
                    raise release_exc from primary
                raise

    handler = _GATEWAY_SUBCOMMANDS.get(getattr(args, "gateway_command", None))
    if handler is not None:
        handler(args)
