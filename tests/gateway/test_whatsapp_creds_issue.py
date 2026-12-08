"""Tests for whatsapp_creds_issue() — one definition of "creds.json is a session the bridge loads".

The adapter preflight, the dashboard's "already linked" shortcut and the ``hermes whatsapp`` wizard
used to ask only whether the file existed. Baileys falls back to a fresh, unregistered identity
whenever the file cannot be read as a JSON object, so an empty or truncated file (full disk, kill
mid-write) is not a session.
"""
import pytest

from gateway.platforms.whatsapp_common import whatsapp_creds_issue


@pytest.mark.parametrize("payload, issue", [
    (None, "missing"),
    (b"", "empty"),
    (b" \n\t", "empty"),
    (b'{"me":{"id":"15550001111:1@s.whatsapp.net"', "not valid JSON"),
    (b"\xff\xfe\x00", "not valid JSON"),
    (b"[]", "not a JSON object"),
    (b"null", "not a JSON object"),
], ids=["missing", "empty", "whitespace", "truncated", "not-utf8", "array", "null"])
def test_what_the_bridge_will_not_load_names_the_reason(tmp_path, payload, issue):
    creds = tmp_path / "creds.json"
    if payload is not None:
        creds.write_bytes(payload)

    assert whatsapp_creds_issue(creds) == issue


def test_json_object_is_a_session(tmp_path):
    creds = tmp_path / "creds.json"
    creds.write_text('{"me":{"id":"15550001111:1@s.whatsapp.net"},"registered":true}', encoding="utf-8")

    assert whatsapp_creds_issue(creds) is None


def test_unreadable_path_says_so(tmp_path):
    (tmp_path / "creds.json").mkdir()  # a directory cannot be read as a file on any platform

    assert whatsapp_creds_issue(tmp_path / "creds.json").startswith("unreadable (")
