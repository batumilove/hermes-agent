"""ACP v0.9 has no per-session destroy: the last viewer leaving an idle ACP session ends it (#118216).

The in-process adapter stamped ``ended_at`` at its stdio shutdown; under the gateway the ACP process
is only a viewer, so the owner stamps it when the last subscription goes or the gateway stops. Without
a writer, source='acp' rows stay open forever and the ended-session guard keeps prune/archive away.
A later ``session/load`` + prompt reopens the row (``session_local_recovery.reopen_local_session``).
"""
import logging

from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal

ACP_END_REASON = 'acp_disconnect'


def end_idle_acp_session(authority, session_id):
    """End *session_id* iff it is an ACP-created local session with no viewer and an idle FIFO."""
    live = authority.sessions.get(session_id)
    if live is not None and live.subscribers:
        return False
    store = authority_persistence(authority)
    try:
        receipt = store.bindings.receipt(session_id)
    except AuthorityRefusal:
        return False  # not a local session: no ACP policy to end
    if receipt.policy.get('source') != 'acp':
        return False
    try:
        return bool(store.bindings.end_idle(epoch=authority.epoch, session_id=session_id,
                                            target_id=receipt.entry['session_id'], reason=ACP_END_REASON))
    except (AuthorityRefusal, KeyError, TypeError):
        logging.getLogger(__name__).warning('ACP session %s not ended', session_id, exc_info=True)
        return False


def end_idle_viewer_session(authority, session_id, reason):
    """``session.detach {end_reason}`` from the last viewer: end *session_id*'s idle local row with the
    viewer's own reason (main's classic CLI ``end_session(sid, 'cli_close')`` and its switch reasons).
    ACP rows keep their own reason; a busy FIFO keeps the row open, as for ACP."""
    live = authority.sessions.get(session_id)
    if live is not None and live.subscribers:
        return False
    store = authority_persistence(authority)
    try:
        receipt = store.bindings.receipt(session_id)
    except AuthorityRefusal:
        return False  # not a local session: nothing this verb may end
    if receipt.policy.get('source') == 'acp':
        return end_idle_acp_session(authority, session_id)
    try:
        return bool(store.bindings.end_idle(epoch=authority.epoch, session_id=session_id,
                                            target_id=receipt.entry['session_id'], reason=reason))
    except (AuthorityRefusal, KeyError, TypeError):
        logging.getLogger(__name__).warning('local session %s not ended', session_id, exc_info=True)
        return False


async def reopen_if_reattached(authority, session_id, ended):
    """On the owner loop after the close committed: a viewer attached meanwhile, so the session
    it watches is live again (the stamp would make active work prune/archive eligible)."""
    live = authority.sessions.get(session_id)
    if ended and live is not None and live.subscribers:
        import asyncio
        store = authority_persistence(authority)
        target = store.bindings.receipt(session_id).entry['session_id']
        await asyncio.to_thread(store.sessions.reopen, target)
    return ended


async def end_idle_acp_sessions(authority):
    """Keep blocking receipt reads and end stamps off the gateway loop."""
    from gateway.session_runtime_workers import tracked_write

    bindings = authority_persistence(authority).bindings
    def candidates(batch):
        out = []
        for sid in batch:
            try:
                receipt = bindings.receipt(sid)
                if receipt.policy.get('source') == 'acp':
                    out.append((sid, receipt.entry['session_id']))
            except (AuthorityRefusal, KeyError, TypeError):
                continue
        return out

    def open_candidates():
        # Compression redirects the target. Peer refresh can also relabel an ACP row as local.
        targets = bindings.local_session_ids(open_source="acp")
        return list(dict.fromkeys([*targets, *bindings.acp_session_ids()]))

    ids = await tracked_write(authority, open_candidates)
    ended = 0
    # Keep cancellation from leaving a whole profile scan behind in the worker.
    for offset in range(0, len(ids), 32):
        batch = ids[offset:offset + 32]
        for sid, target in await tracked_write(authority, lambda batch=batch: candidates(batch)):
            live = authority.sessions.get(sid)
            if live is not None and live.subscribers:
                continue
            try:
                ended += bool(await tracked_write(authority, lambda sid=sid, target=target: bindings.end_idle(
                    epoch=authority.epoch, session_id=sid, target_id=target, reason=ACP_END_REASON)))
            except (AuthorityRefusal, KeyError, TypeError):
                logging.getLogger(__name__).warning("ACP session %s not ended", sid, exc_info=True)
    return ended
