"""Small helpers shared by gateway session authority and its sibling modules."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import asdict


def admission_row(record):
    """The admission row dict of *record* (None stays None) that the drain, the settlement and the
    producers read; a claim's row keeps its ``transcript_mark``."""
    if record is None:
        return None
    row = asdict(record)
    row.pop('queued_owner_epoch', None)
    row.pop('batch', None)
    return row


@contextlib.asynccontextmanager
async def keyed_turn(table, key, *, queued=None):
    """One FIFO turn per *key*: ``table[key]`` is ``[asyncio.Lock(), holder + waiters]``, created on
    first use and deleted when the last one leaves. asyncio's Lock is FIFO and a cancelled waiter gives
    up only its own place. *queued* runs (before waiting) when an earlier turn holds or awaits the key."""
    entry = table.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    if queued is not None and entry[1] > 1:
        queued()
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if not entry[1]:
            del table[key]
