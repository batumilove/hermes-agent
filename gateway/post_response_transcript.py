"""Physical transcript row verification for idempotent durable action replay."""
from persistence.conversation.messages import TranscriptRead
from persistence.conversation.codec import canonical_transcript_message

def terminal_row_matches(store, session_id, message) -> bool:
    # Verify the physical SessionDB row, not SessionStore's live
    # replay projection: that projection repairs alternation and
    # can omit session_meta fields, while a queued/spooled write
    # must never count as completion.
    persistence = store._persistence_for_session_id(session_id)
    if persistence is None:
        return False
    rows = persistence.messages.read_transcript(
        session_id, TranscriptRead(latest=True, limit=1)
    )
    if not rows:
        return False
    row = rows[-1].as_wire_row()
    expected = canonical_transcript_message(message)
    for field, value in expected.items():
        if row.get(field) != value:
            return False
    return True
