"""Capacity admission only; not dependency or fleet transaction preparation."""
from __future__ import annotations
import os
import shutil
from pathlib import Path


def storage_refusal(paths, *, required_bytes=512 * 1024 * 1024, required_inodes=4096):
    """Fixed headroom on supplied filesystems, not complete build/restore sizing."""
    for path in paths:
        parent = Path(path).resolve()
        while not parent.exists():
            parent = parent.parent
        try:
            free_bytes = shutil.disk_usage(parent).free
            # Windows exposes free bytes but has no POSIX inode quota API.
            stat = os.statvfs(parent) if hasattr(os, "statvfs") else None
        except OSError as exc:
            return f"cannot inspect update storage {parent}: {exc}"
        if free_bytes < required_bytes:
            return f"insufficient free space for update at {parent} (need {required_bytes} bytes)"
        if stat is not None and stat.f_files and stat.f_favail < required_inodes:
            return f"insufficient free inodes for update at {parent} (need {required_inodes})"
    return None


def refuse_insufficient_storage(paths):
    """Refuse before update mutation when the installation lacks capacity."""
    from hermes_cli.update_cmd import _record_stop

    if reason := storage_refusal(paths):
        _record_stop("storage_preflight_refused")
        print(f"✗ {reason}")
        raise SystemExit(1)


def verify_noop_head(git_cmd, root, completion_request, windows_gateway_resume):
    """Refuse a no-op update whose observed HEAD does not match the selected commit."""
    from hermes_cli import update_cmd

    observed = update_cmd._capture_head_sha(git_cmd, root)
    pinned = completion_request.get("expected_sha")
    if not observed or (pinned and observed != pinned):
        print("✗ Cannot verify the selected no-op checkout. No completion was applied.")
        update_cmd._resume_paused_gateways_at_exit(windows_gateway_resume, completion_request)
        update_cmd._record_stop("head_moved" if observed else "head_unresolved")
        update_cmd.sys.exit(1)
    completion_request["expected_sha"] = pinned or observed
