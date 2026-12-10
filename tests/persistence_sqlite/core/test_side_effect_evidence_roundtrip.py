"""Stable side-effect verdicts survive transcript insertion, replay and replacement."""

import pytest

from persistence.conversation.messages import ConversationRequest, NewMessage, ReplaceMode
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope


@pytest.mark.parametrize("verdict", [True, False, None])
def test_append_and_replace_preserve_side_effect_evidence(tmp_path, verdict):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.sessions.create(NewSession(session_id="s", source="cli"))
        store.messages.append("s", NewMessage(role="user", content="perform action"))
        store.messages.append(
            "s",
            NewMessage(
                role="assistant",
                content="action completed",
                side_effect_evidence_succeeded=verdict,
            ),
        )
        for replace in [False, True]:
            if replace:
                store.messages.replace_transcript(
                    "s",
                    [
                        NewMessage.from_live(message.as_openai_message())
                        for message in store.messages.read_conversation("s", ConversationRequest())
                    ],
                    ReplaceMode.DESTRUCTIVE,
                )
            history = [
                message.as_openai_message()
                for message in store.messages.read_conversation("s", ConversationRequest())
            ]
            if verdict is None:
                assert "_side_effect_evidence_succeeded" not in history[-1]
            else:
                assert history[-1]["_side_effect_evidence_succeeded"] is verdict
