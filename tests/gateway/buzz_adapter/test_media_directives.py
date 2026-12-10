"""Buzz delivers generated image and document artifacts through file uploads."""

import asyncio

import pytest
from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.session import SessionSource, build_session_key
from tests.gateway.buzz_adapter.fixtures import (
    CHANNEL, _clean_env, _make_adapter, _ScriptedCli,
)


async def _hold_typing(_chat_id, interval=2.0, metadata=None, stop_event=None):
    if stop_event is not None:
        await stop_event.wait()
    else:
        await asyncio.Event().wait()


def _message_event():
    return MessageEvent(
        text="send the artifact",
        message_type=MessageType.TEXT,
        source=SessionSource(platform=Platform("buzz"), chat_id=CHANNEL, chat_type="dm"),
        message_id="incoming-1",
    )


def _safe_media_file(tmp_path, monkeypatch, name, payload=b"payload"):
    root = tmp_path / "media-cache"
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    monkeypatch.setattr("gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS", (root,))
    return path.resolve()


class TestBuzzAdapterSend:
    @pytest.mark.asyncio
    async def test_media_directive_image_uses_file_upload(self, tmp_path, monkeypatch):
        image = _safe_media_file(tmp_path, monkeypatch, "preview.png", b"\x89PNG fake")
        adapter = _make_adapter()
        adapter._keep_typing = _hold_typing
        cli = _ScriptedCli()
        cli.script("messages", "send", {"accepted": True, "event_id": "evt-image", "message": ""})
        adapter._run_cli = cli

        async def handler(_event):
            return f"Preview attached.\nMEDIA:{image}"

        adapter.set_message_handler(handler)
        event = _message_event()
        await adapter._process_message_background(event, build_session_key(event.source))

        upload_calls = [args for args, _stdin in cli.calls if "--file" in args]
        assert len(upload_calls) == 1
        assert upload_calls[0][upload_calls[0].index("--file") + 1] == str(image)

    @pytest.mark.asyncio
    async def test_media_directive_document_uses_file_upload(self, tmp_path, monkeypatch):
        document = _safe_media_file(tmp_path, monkeypatch, "report.pdf", b"%PDF-1.4 fake")
        adapter = _make_adapter()
        adapter._keep_typing = _hold_typing
        cli = _ScriptedCli()
        cli.script("messages", "send", {"accepted": True, "event_id": "evt-document", "message": ""})
        adapter._run_cli = cli

        async def handler(_event):
            return f"Report attached.\nMEDIA:{document}"

        adapter.set_message_handler(handler)
        event = _message_event()
        await adapter._process_message_background(event, build_session_key(event.source))

        upload_calls = [args for args, _stdin in cli.calls if "--file" in args]
        assert len(upload_calls) == 1
        assert upload_calls[0][upload_calls[0].index("--file") + 1] == str(document)

    @pytest.mark.asyncio
    async def test_send_document_targets_metadata_thread(self, tmp_path):
        document = tmp_path / "report.pdf"
        document.write_bytes(b"%PDF-1.4 fake")
        adapter = _make_adapter()
        cli = _ScriptedCli()
        cli.script("messages", "send", {"accepted": True, "event_id": "evt-thread", "message": ""})
        adapter._run_cli = cli

        result = await adapter.send_document(
            CHANNEL,
            str(document),
            metadata={"thread_id": "thread-event"},
        )

        args, _stdin = cli.calls[0]
        assert args[args.index("--reply-to") + 1] == "thread-event"
        assert result.success is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("file_name", "media_type"),
        [
            ("artifact.html", "text/html"),
            ("artifact.zip", "application/zip"),
        ],
    )
    async def test_send_document_surfaces_relay_file_type_rejection(
        self,
        tmp_path,
        file_name,
        media_type,
    ):
        document = tmp_path / file_name
        document.write_bytes(b"unsupported")
        adapter = _make_adapter()
        cli = _ScriptedCli()
        cli.script(
            "messages",
            "send",
            "",
            code=1,
            stderr=(
                '{"error":"user_error","message":"unsupported file type: '
                f'{media_type}"}}'
            ),
        )
        adapter._run_cli = cli

        result = await adapter.send_document(CHANNEL, str(document), caption="artifact")

        args, _stdin = cli.calls[0]
        assert args[args.index("--file") + 1] == str(document)
        assert result.success is False
        assert f"unsupported file type: {media_type}" in result.error
