"""Gateway command dispatch within lifecycle restart ownership."""
import sys
from contextlib import ExitStack
from contextvars import ContextVar
from pathlib import Path
from hermes_cli._startup_fast import project_root_str
_GATEWAY_RESTART_LEASE_HELD = ContextVar("gateway_restart_lease_held", default=False)

def _restart_lease_home(args, home, guards):
    if not getattr(args, "system", False):
        return home
    from gateway.lifecycle_lease import guard_foreign_restart
    from hermes_cli import gateway as gateway_cli, gateway_service_owner
    from hermes_constants import account_default_hermes_home

    pinned = gateway_cli._hermes_home_from_systemd_unit_file(system=True)
    if not pinned or Path(pinned).expanduser().resolve() != home.resolve():
        return home
    gateway_service_owner.note_system_unit_home(pinned)
    if gateway_service_owner.foreign_service_home_account(home) is None:
        return home
    guards.enter_context(guard_foreign_restart(home.resolve()))
    caller = account_default_hermes_home()
    if caller.resolve() == home.resolve():
        return caller.with_name(f"{caller.name}-system-lifecycle")
    return caller


def _gateway_command_inner(args):
    with ExitStack() as guards:
        return _dispatch_gateway_command(args, guards)


def _dispatch_gateway_command(args, guards):
    from hermes_cli.gateway import (
        _GATEWAY_SUBCOMMANDS, print_error, print_warning, get_hermes_home,
    )
    subcmd = getattr(args, "gateway_command", None)
    if subcmd == "restart" and not _GATEWAY_RESTART_LEASE_HELD.get():
        from gateway.systemd_scope import _is_supervised_gateway_process
        from gateway.lifecycle_lease import LifecycleLeaseBlocked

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
                    home=_restart_lease_home(args, get_hermes_home(), guards),
                    repo_root=Path(project_root_str()),
                    purpose="gateway-restart",
                    operation="hermes-gateway-restart",
                )
            else:
                print_warning(
                    "Lifecycle coordination is unavailable on this platform; "
                    "continuing with the existing restart path."
                )
        except (LifecycleCoordinationBlocked, LifecycleLeaseBlocked) as exc:
            print_error(
                f"Gateway restart blocked by lifecycle coordination: {exc}\n"
                "Inspect ownership with `hermes lifecycle-lease inspect`."
            )
            sys.exit(2)

        token = _GATEWAY_RESTART_LEASE_HELD.set(True)
        primary: BaseException | None = None
        try:
            return _dispatch_gateway_command(args, guards)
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
