"""Private Telegram controls. Drafts live only in the receiving adapter's memory."""

import asyncio
import re
import secrets
from time import monotonic as now

from gateway.quarantine_inbox import sender_tag

_HELP = ("list | pending | contacts [PAGE] | forget TAG | archived | search TEXT | read ID [PAGE] | archive ID | dismiss ID | "
         "label ID NAME | block ID | unblock ID | reply ID TEXT | cancel")
_ROWS = "SELECT * FROM wa_review m WHERE 1"


def _header(row):
    tag = sender_tag("whatsapp", row["sender_id"])
    status = " blocked" if row["blocked"] else ""
    return f"#{row['id']} {tag} {row['label']}{status}".rstrip()


def _read(row, page):
    body = row["text"] or "[no text]"
    clean = "".join(c if c.isprintable() else " " for c in body)
    start = (page - 1) * 1500
    return f"{_header(row)} · untrusted · page {page}/{(len(clean)+1499)//1500}\n{clean[start:start+1500]}"


class OwnerInbox:
    def __init__(self, inbox, owner, send):
        self.inbox = inbox
        self.owner = owner
        self.send = send
        self.draft = None
        self.lock = asyncio.Lock()

    async def command(self, user, text):
        if user != self.owner:
            return ""
        async with self.lock:
            response, outbound = await asyncio.to_thread(self._prepare, text.strip())
            if outbound:
                result = await self.send(*outbound)
                return "Sent." if result.success else "Delivery uncertain. Check WhatsApp before retrying."
            return response

    def _prepare(self, text):
        action, _, args = text.partition(" ")
        key, _, value = args.strip().partition(" ")
        if action == "dismiss" and not value and re.fullmatch("[1-9][0-9]{0,17}", key):
            self.inbox.dismiss(int(key))
            return f"Dismissed #{key}.", None
        with self.inbox.owner_transaction() as db:
            if action in ("contacts", "forget"):
                return _contacts(db, action, args), None
            if action in ("", "list", "archived", "search", "pending"):
                rows = db.execute(_ROWS + " AND (? OR archived=?) AND (? OR pending) "
                                  "AND (instr(lower(coalesce(m.text,'')),lower(?)) OR instr(lower(m.label),lower(?))) "
                                  "ORDER BY m.id DESC LIMIT 30",
                                  (action in ("pending", "search"), action == "archived", action != "pending", args, args))
                return "\n".join(map(_header, rows)) or "Empty.", None
            if action == "cancel":
                self.draft = None
                return "Cancelled.", None
            if action == "confirm":
                return self._confirm(db, args)
            if not re.fullmatch("[1-9][0-9]{0,17}", key):
                return _HELP, None
            row = db.execute(_ROWS + " AND m.id=?", (int(key),)).fetchone()
            if not row:
                return "Unavailable.", None
            return self._apply(db, row, action, value), None

    def _confirm(self, db, token):
        if not self.draft or token != self.draft[0]:
            return "No matching draft.", None
        _, expiry, row_id, sender, body = self.draft
        self.draft = None
        row = db.execute(_ROWS + " AND m.id=? AND m.sender_id=?", (row_id, sender)).fetchone()
        if now() >= expiry or not row or row["blocked"]:
            return "Draft expired or unavailable.", None
        return "", (sender, body)

    def _apply(self, db, row, action, value):
        sender, key = row["sender_id"], row["id"]
        if action == "read" and value in ("", "1", "2", "3"):
            return _read(row, int(value or 1))
        if action == "reply":
            if (row["blocked"] or not re.fullmatch(r"[0-9]{5,16}@(s\.whatsapp\.net|lid)", sender)
                    or not value.isprintable() or not value.strip() or len(value) > 1000):
                return "Cannot reply. Check recipient and use one printable line up to 1000 characters."
            token = secrets.token_hex(8)
            self.draft = (token, now() + 120, key, sender, value)
            return f"To {_header(row)}\n{value}\nWithin 120 seconds send /wainbox confirm {token}"
        if action == "label" and re.fullmatch(r"[\w .-]{1,40}", value):
            db.execute("INSERT INTO wa_contacts(sender_id,label) VALUES(?,?) "
                       "ON CONFLICT(sender_id) DO UPDATE SET label=excluded.label", (sender, value))
        elif value:
            return _HELP
        elif action in ("block", "unblock"):
            self.draft = None
            db.execute("INSERT INTO wa_contacts(sender_id,blocked) VALUES(?,?) "
                       "ON CONFLICT(sender_id) DO UPDATE SET blocked=excluded.blocked", (sender, action == "block"))
        elif action == "archive":
            db.execute("INSERT OR IGNORE INTO wa_archive VALUES(?)", (key,))
        else:
            return _HELP
        return f"Updated #{key}."


def _contacts(db, action, args):
    if action == "forget":
        matches = [row[0] for row in db.execute("SELECT sender_id FROM wa_contacts")
                   if sender_tag("whatsapp", row[0]) == args]
        if len(matches) != 1:
            return "No unique contact."
        db.execute("DELETE FROM wa_contacts WHERE sender_id=?", matches)
        return "Label and block removed."
    page = int(args) if re.fullmatch("[1-9][0-9]{0,5}", args) else 1
    rows = db.execute("SELECT sender_id,label,blocked FROM wa_contacts ORDER BY rowid LIMIT 30 OFFSET ?",
                      ((page - 1) * 30,))
    return "\n".join(f"{sender_tag('whatsapp', sid)} {label} {'blocked' if blocked else ''}"
                     for sid, label, blocked in rows) or "Empty."
