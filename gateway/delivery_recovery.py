"""Explicit, audited operator retry for stranded final-response barriers.

CLI requests are consumed by the owning gateway's post-response worker on its
async event loop. Only an acknowledged decision may resend existing content;
no model replay is performed. Cancellation is explicitly unavailable.

Use ``hermes delivery-recovery`` to inspect or request one acknowledged retry.
The canonical command is read-only unless the operator supplies ``--apply``.
No state DB is created, no SessionDB startup/migration is invoked by inspection.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from persistence.core.admin import AdminUnsupported
from persistence_assembly import open_store_admin, profile_scope


def _path(db_path):
    path = Path(db_path).absolute()
    if path.is_symlink() or not path.is_file():
        raise ValueError("an existing non-symlink state DB is required")
    if path.resolve() != path:
        raise ValueError("state DB path must be canonical")
    from hermes_constants import assert_named_profile_home_live
    assert_named_profile_home_live(path)
    return path


@contextmanager
def _connection(db_path, *, write=False):
    path = _path(db_path)
    target = profile_scope(home=path.parent) if path.name == "state.db" else path
    admin = open_store_admin(target, read_only=not write)
    if isinstance(admin, AdminUnsupported):
        raise ValueError("delivery recovery is unavailable for this store")
    with admin.delivery_recovery() as tx:
        yield path, tx


def _snapshot(path, tx, obligation_id):
    receipt, actions = tx.snapshot(obligation_id)
    # Hash the complete rows, including payload, owner generation, attempts and
    # timestamps. Bind the selected profile path and file identity as well.
    st = path.stat()
    material = [str(path), st.st_dev, st.st_ino, receipt, actions]
    fingerprint = hashlib.sha256(json.dumps(
        material, sort_keys=True, separators=(',', ':'), ensure_ascii=True
    ).encode()).hexdigest()
    return receipt, actions, fingerprint


def inspect_obligation(db_path, obligation_id):
    """Read-only exact obligation view without response, routing or payload text."""
    with _connection(db_path) as (path, tx):
        receipt, actions, fingerprint = _snapshot(path, tx, obligation_id)
        return {
            'obligation_id': receipt['obligation_id'], 'fingerprint': fingerprint,
            'state': receipt['state'], 'attempts': receipt['attempts'],
            'created_at': receipt['created_at'], 'updated_at': receipt['updated_at'],
            'age_seconds': max(0, time.time() - receipt['created_at']),
            'owner_pid': receipt['owner_pid'], 'owner_started_at': receipt['owner_started_at'],
            'actions': [{'ordinal': a['ordinal'], 'kind': a['action_kind'],
                         'state': a['state'], 'attempts': a['attempts']} for a in actions],
            'requests': tx.requests(obligation_id),
            'execution_available': True,
            'cancellation_available': False,
        }


def _eligible(receipt, actions):
    profile = receipt.get('adapter_profile')
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError('receipt has no durable delivery adapter owner')
    if receipt['state'] not in ('failed', 'abandoned'):
        raise ValueError('only failed or abandoned receipts permit explicit retry requests')
    remaining = [a for a in actions if a['state'] != 'done']
    if (len(remaining) != 1 or remaining[0]['action_kind'] != 'finalize_turn'
            or remaining[0]['state'] != 'pending' or remaining[0]['attempts'] != 0
            or remaining[0]['owner_pid'] is not None
            or remaining[0]['owner_started_at'] is not None
            or remaining[0]['ordinal'] != max(a['ordinal'] for a in actions)):
        raise ValueError('requires an unclaimed terminal finalizer and completed earlier actions')


def request_retry(db_path, obligation_id, *, fingerprint,
                  acknowledge_possible_duplicate, operator, dry_run=False):
    """Record intent only. Never reset attempts, re-stamp owners or send content."""
    if acknowledge_possible_duplicate is not True:
        raise ValueError('explicit acknowledgement of possible duplicate is required')
    if not isinstance(operator, str) or not operator.strip() or len(operator) > 200:
        raise ValueError('a bounded nonempty operator label is required')
    with _connection(db_path, write=not dry_run) as (path, tx):
        receipt, actions, actual = _snapshot(path, tx, obligation_id)
        if actual != fingerprint:
            raise ValueError('stale or wrong-profile fingerprint; inspect again')
        _eligible(receipt, actions)
        _reject_live_execution(tx, obligation_id)
        if any(r['fingerprint'] == fingerprint for r in tx.requests(obligation_id)):
            raise ValueError('this exact decision is already recorded')
        if dry_run:
            return {'status': 'dry_run', 'fingerprint': actual, 'execution_available': True}
        request_id = uuid.uuid4().hex
        tx.record_request(request_id, obligation_id, actual, operator.strip(), time.time(),
                            (receipt['owner_pid'], receipt['owner_started_at']))
        return {'status': 'requested', 'request_id': request_id, 'execution_available': True}


def _owner_stamp():
    from gateway.delivery_ledger import _owner_stamp as stamp
    return stamp()


def review_retry_request(db_path, request_id):
    """Compatibility audit-only review; execution independently rechecks CAS.

    This optional v1 API neither claims nor sends. The worker consumes both
    requested and reviewed decisions through the same durable send boundary.
    """
    pid, started = _owner_stamp()
    if pid != os.getpid() or started is None:
        raise ValueError('provable current-process owner stamp required')
    with _connection(db_path, write=True) as (path, tx):
        request = tx.request(request_id)
        if request is None or request['status'] != 'requested':
            raise ValueError('request missing or already reviewed')
        receipt, actions, actual = _snapshot(path, tx, request['obligation_id'])
        if actual != request['fingerprint']:
            raise ValueError('receipt changed; inspect and request again')
        _eligible(receipt, actions)
        if (receipt['owner_pid'], receipt['owner_started_at']) != (pid, started):
            raise ValueError('only the exact receipt owner may review this request')
        if not tx.review(request_id, actual, (pid, started), time.time()):
            raise ValueError('request ownership changed')
        return {'request_id': request_id, 'status': 'owner_reviewed', 'execution_available': True}


def _reject_live_execution(tx, obligation_id):
    from gateway.delivery_ledger import _owner_alive
    for owner in tx.active_owners(obligation_id):
        if _owner_alive(*owner):
            raise ValueError('send still owned by a live process; no concurrent decision')


def claim_retry(db_path, request_id):
    """Consume one acknowledged decision, fencing crash outcomes before I/O.

    An abandoned receipt is intentionally NOT startup-redeliverable. A crash
    after this commit requires a fresh decision; the old request is spent.
    """
    from gateway.delivery_ledger import _owner_alive
    pid, started = _owner_stamp()
    if pid != os.getpid() or started is None:
        raise ValueError('provable current-process identity required')
    with _connection(db_path, write=True) as (path, tx):
        request = tx.request(request_id)
        if request is None or tx.execution(request_id) is not None:
            return None
        receipt, actions, actual = _snapshot(path, tx, request['obligation_id'])
        if actual != request['fingerprint']:
            return None
        _eligible(receipt, actions)
        owner = (receipt['owner_pid'], receipt['owner_started_at'])
        if owner != (pid, started) and _owner_alive(*owner):
            return None
        _reject_live_execution(tx, receipt['obligation_id'])
        # Retire dead sends only while consuming a NEW acknowledged decision.
        tx.reserve(receipt['obligation_id'], (pid, started), time.time())
        receipt, _, claimed = _snapshot(path, tx, receipt['obligation_id'])
        tx.record_execution(request_id, receipt['obligation_id'], claimed, (pid, started), time.time())
        return {'request_id': request_id, 'fingerprint': claimed, 'receipt': receipt}


def _owned_execution(row, claim):
    """Bind cleanup to this claim, not merely to a live PID or obligation."""
    receipt = claim['receipt']
    return (row is not None and row['status'] == 'sending'
            and row['request_id'] == claim['request_id']
            and row['obligation_id'] == receipt['obligation_id']
            and row['fingerprint'] == claim['fingerprint']
            and (row['owner_pid'], row['owner_started_at'])
            == (receipt['owner_pid'], receipt['owner_started_at']) == _owner_stamp())


def _retire_completed(db_path, claim):
    """Owner-only completion cleanup. Caller must have finished adapter I/O.

    Deliberately does not inspect or modify the receipt/actions: losing their
    CAS is exactly why a completed execution may need uncertainty retirement.
    """
    with _connection(db_path, write=True) as (_, tx):
        row = tx.execution(claim['request_id'])
        if _owned_execution(row, claim):
            tx.finish(claim['request_id'], time.time())


def settle_retry(db_path, claim, *, delivered):
    """Exact full-row/action CAS; never turn an unproved outcome into delivery."""
    with _connection(db_path, write=True) as (path, tx):
        row = tx.execution(claim['request_id'])
        if not _owned_execution(row, claim):
            return False
        receipt, _, actual = _snapshot(path, tx, row['obligation_id'])
        if actual != claim['fingerprint'] or actual != row['fingerprint']:
            return False
        tx.finish(claim['request_id'], time.time(), obligation_id=receipt['obligation_id'], delivered=delivered)
        return True
