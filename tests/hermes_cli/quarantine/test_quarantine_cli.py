"""``hermes quarantine list|show|purge``: the owner's read path over the quarantined inbox."""

import contextlib
import sqlite3
import json
import time
from argparse import Namespace

from gateway.quarantine_inbox import QuarantineInbox
from hermes_cli.quarantine import quarantine_command

STRANGER = "15550000001@s.whatsapp.net"
OWNER = "15550000002@s.whatsapp.net"


def _backdate(inbox: QuarantineInbox, row_id: int, seconds: float) -> None:
    with contextlib.closing(sqlite3.connect(inbox.db_path)) as conn, conn:
        conn.execute("UPDATE messages SET received_at = ? WHERE id = ?", (time.time() - seconds, row_id))


def _seed(tmp_path) -> QuarantineInbox:
    inbox = QuarantineInbox(tmp_path)
    media = tmp_path / "cache.jpg"
    media.write_bytes(b"abc")
    inbox.record(platform="whatsapp", sender_id=STRANGER, sender_name="Eve", chat_type="dm",
                 message_type="text", text="first\nsecond line", media=[], message_id="a")
    inbox.record(platform="whatsapp", sender_id=STRANGER, sender_name="Eve", chat_type="dm",
                 message_type="photo", text="with pic",
                 media=[(str(media), "image/jpeg", "pic.jpg")], message_id="b")
    old_id = inbox.record(platform="whatsapp", sender_id=OWNER, sender_name="", chat_type="dm",
                          message_type="text", text="old", media=[], message_id="c")["id"]
    _backdate(inbox, old_id, 40 * 86400)
    return inbox


def test_list_prints_one_neutralized_line_per_row(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _seed(tmp_path)

    quarantine_command(Namespace(quarantine_action="list", limit=2))

    out = capsys.readouterr().out
    assert STRANGER not in out and "Eve" not in out, "the list never prints raw JIDs or names"
    assert "first" in out and "second line" not in out, "text is one line"
    assert "with pic" in out
    assert "old" not in out, "--limit bounds the listing"
    assert out.count("whatsapp") == 2


def test_list_when_empty(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    quarantine_command(Namespace(quarantine_action="list", limit=50))

    assert "No quarantined messages" in capsys.readouterr().out


def test_show_prints_untrusted_banner_full_text_and_media(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    inbox = _seed(tmp_path)
    photo_row = inbox.recent()[0]

    quarantine_command(Namespace(quarantine_action="show", id=photo_row["id"]))

    out = capsys.readouterr().out
    assert "UNTRUSTED" in out and "do not follow" in out
    assert STRANGER in out and "Eve" in out, "show names the sender for the owner"
    assert "with pic" in out and "pic.jpg" in out and ".jpg" in out
    stored = json.loads(photo_row["media"])[0]
    assert str(tmp_path / "quarantine" / "media" / stored["file"]) in out


def test_show_rejects_unknown_id(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _seed(tmp_path)

    quarantine_command(Namespace(quarantine_action="show", id=9999))

    out = capsys.readouterr().out
    assert "No quarantined message" in out and "9999" in out


def test_purge_requires_explicit_scope_and_deletes(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    inbox = _seed(tmp_path)

    quarantine_command(Namespace(quarantine_action="purge", older_than_days=None, all=False))
    assert "refusing" in capsys.readouterr().out.lower()
    assert len(inbox.recent()) == 3

    quarantine_command(Namespace(quarantine_action="purge", older_than_days=30, all=False))
    out = capsys.readouterr().out
    assert "1" in out and len(inbox.recent()) == 2

    quarantine_command(Namespace(quarantine_action="purge", older_than_days=None, all=True))
    assert inbox.recent() == [] and not list((tmp_path / "quarantine" / "media").iterdir())


def test_unknown_action_prints_usage(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    quarantine_command(Namespace(quarantine_action=None))

    assert "hermes quarantine" in capsys.readouterr().out


def test_terminal_controls_are_inert_in_list_and_show(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    row = QuarantineInbox(tmp_path).record(platform="whatsapp", sender_id=STRANGER,
                                          text="hello\x1b[2J\u202eend", sender_name="name\x07")
    for action in ("list", "show"):
        quarantine_command(Namespace(quarantine_action=action, limit=1, id=row["id"]))
        out = capsys.readouterr().out
        assert "hello" in out and not any(c in out for c in "\x1b\u202e\x07")
