"""
user_emails_db.py
=================
SQLite store for IMAP-fetched emails.

DB: agent_backend/database/user_emails/emails.db
Retention: 2 days per user (by stored_at).

Thread awareness
----------------
Every email row carries:
  thread_id      â root message_id of the conversation (= first References entry,
                   or In-Reply-To, or the email's own message_id for root emails)
  in_reply_to    â direct parent message_id (empty for root emails)
  references_ids â raw References header value (space-separated message-ids)

When a new reply arrives (in_reply_to set), store_email_and_cleanup() inherits
the thread_id from any already-stored parent so the whole chain shares one id.

Cache access
------------
get_cached_emails() is called by the fetch_email agent tool to serve recent
emails from the local DB, avoiding unnecessary IMAP round-trips.
"""

import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Set

from agent.sqlite_db import connect

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
USER_EMAILS_DIR = os.path.join(_THIS_DIR, "user_emails")
USER_EMAILS_DB_PATH = os.path.join(USER_EMAILS_DIR, "emails.db")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS user_emails (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          INTEGER,
    username         TEXT NOT NULL,
    message_id       TEXT NOT NULL,
    thread_id        TEXT NOT NULL DEFAULT '',
    in_reply_to      TEXT NOT NULL DEFAULT '',
    references_ids   TEXT NOT NULL DEFAULT '',
    from_address     TEXT NOT NULL DEFAULT '',
    to_address       TEXT NOT NULL DEFAULT '',
    cc               TEXT NOT NULL DEFAULT '',
    subject          TEXT NOT NULL DEFAULT '',
    body             TEXT NOT NULL DEFAULT '',
    email_timestamp  TEXT NOT NULL DEFAULT '',
    stored_at        TEXT NOT NULL,
    account_type     TEXT NOT NULL DEFAULT 'imap',
    folder           TEXT NOT NULL DEFAULT 'INBOX',
    uid              TEXT NOT NULL DEFAULT '',
    UNIQUE(username, message_id)
);

CREATE INDEX IF NOT EXISTS idx_ue_username   ON user_emails(username);
CREATE INDEX IF NOT EXISTS idx_ue_stored_at  ON user_emails(stored_at);
CREATE INDEX IF NOT EXISTS idx_ue_thread     ON user_emails(username, thread_id);
CREATE INDEX IF NOT EXISTS idx_ue_ts         ON user_emails(username, email_timestamp);
"""

_RETENTION_DAYS = 2
_log = logging.getLogger("user_emails_db")


# ââ helpers ââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cutoff_iso() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=_RETENTION_DAYS)).isoformat()


def init_db() -> None:
    """Create the DB and tables if they don't exist. Safe to call repeatedly."""
    os.makedirs(USER_EMAILS_DIR, exist_ok=True)
    with connect(USER_EMAILS_DB_PATH) as conn:
        conn.executescript(SCHEMA_SQL)


@contextmanager
def _get_conn():
    with connect(USER_EMAILS_DB_PATH, row_factory=sqlite3.Row, create_dirs=False) as conn:
        yield conn


def _lookup_user_id(username: str) -> Optional[int]:
    try:
        from agent_backend.database.db import get_user_id_by_account_email
        return get_user_id_by_account_email(username)
    except Exception:
        return None


# ââ thread helpers ââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

def compute_thread_id(message_id: str, in_reply_to: str = "", references_raw: str = "") -> str:
    """
    Determine the root message_id for a thread.
    Priority: first References entry â In-Reply-To â own message_id.
    """
    if references_raw:
        parts = references_raw.split()
        if parts:
            root = parts[0].strip("<>")
            if root:
                return root
    if in_reply_to:
        return in_reply_to.strip("<>")
    return (message_id or "").strip("<>")


def get_message_ids_in_db(username: str, message_ids: List[str]) -> Set[str]:
    """Return the subset of message_ids already stored for this user."""
    if not message_ids:
        return set()
    username = username.strip().lower()
    init_db()
    placeholders = ",".join("?" * len(message_ids))
    with _get_conn() as conn:
        rows = conn.execute(
            f"SELECT message_id FROM user_emails WHERE username = ? AND message_id IN ({placeholders})",
            [username] + list(message_ids),
        ).fetchall()
        return {r["message_id"] for r in rows}


def get_thread_id_by_message_id(username: str, message_id: str) -> Optional[str]:
    """Look up the thread_id for a message already in the DB."""
    username = username.strip().lower()
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT thread_id FROM user_emails WHERE username = ? AND message_id = ?",
            (username, message_id),
        ).fetchone()
        return row["thread_id"] if row else None


# ââ write âââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

def cleanup_old_emails(username: str) -> int:
    """Delete rows older than 2 days for this user. Returns count deleted."""
    username = username.strip().lower()
    cutoff = _cutoff_iso()
    with _get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM user_emails WHERE username = ? AND stored_at < ?",
            (username, cutoff),
        )
        conn.commit()
        return cur.rowcount


def store_email(
    username: str,
    message_id: str,
    thread_id: str = "",
    in_reply_to: str = "",
    references_ids: str = "",
    from_address: str = "",
    to_address: str = "",
    cc: str = "",
    subject: str = "",
    body: str = "",
    email_timestamp: str = "",
    folder: str = "INBOX",
    uid: str = "",
    account_type: str = "imap",
) -> bool:
    """
    Insert one email row. Silently ignores duplicates (username + message_id).
    Returns True if a new row was inserted.
    """
    username = username.strip().lower()
    user_id = _lookup_user_id(username)
    now = _now_iso()
    if not email_timestamp:
        email_timestamp = now
    if not thread_id:
        thread_id = compute_thread_id(message_id, in_reply_to, references_ids)

    with _get_conn() as conn:
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO user_emails
                    (user_id, username, message_id, thread_id, in_reply_to, references_ids,
                     from_address, to_address, cc, subject, body,
                     email_timestamp, stored_at, account_type, folder, uid)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, username, message_id, thread_id, in_reply_to, references_ids,
                    from_address, to_address, cc, subject, body,
                    email_timestamp, now, account_type, folder, uid,
                ),
            )
            conn.commit()
            return conn.execute("SELECT changes()").fetchone()[0] > 0
        except Exception as exc:
            _log.warning(f"store_email error for {username}/{message_id}: {exc}")
            return False


def store_email_and_cleanup(
    username: str,
    email_data: dict,
    account_type: str = "imap",
) -> None:
    username = username.strip().lower()
    """
    Called right before the label pipeline for each incoming email.
    1. Prune rows older than 2 days for this user.
    2. Resolve thread_id (inherit from stored parent if available).
    3. Store the new email.

    email_data keys: message_id, in_reply_to, references_ids, from_address,
      to_address, cc, subject, body, timestamp, folder, uid.
    """
    init_db()

    deleted = cleanup_old_emails(username)
    if deleted:
        _log.debug(f"Deleted {deleted} email(s) older than {_RETENTION_DAYS}d for {username}")

    message_id    = email_data.get("message_id", "")
    in_reply_to   = email_data.get("in_reply_to", "")
    references_ids = email_data.get("references_ids", "")
    thread_id     = compute_thread_id(message_id, in_reply_to, references_ids)

    # Inherit thread_id from a stored parent (handles multi-level chains)
    if in_reply_to:
        existing_tid = get_thread_id_by_message_id(username, in_reply_to)
        if existing_tid:
            thread_id = existing_tid

    inserted = store_email(
        username=username,
        message_id=message_id,
        thread_id=thread_id,
        in_reply_to=in_reply_to,
        references_ids=references_ids,
        from_address=email_data.get("from_address", ""),
        to_address=email_data.get("to_address", username),
        cc=email_data.get("cc", ""),
        subject=email_data.get("subject", ""),
        body=email_data.get("body", ""),
        email_timestamp=email_data.get("timestamp", ""),
        folder=email_data.get("folder", "INBOX"),
        uid=str(email_data.get("uid", "")),
        account_type=account_type,
    )
    if inserted:
        _log.info(f"[user_emails_db] stored {message_id} (thread {thread_id}) for {username}")
    else:
        _log.debug(f"[user_emails_db] duplicate skipped {message_id} for {username}")


# ââ read (cache for fetch_email tool) ââââââââââââââââââââââââââââââââââââââââ

def _row_to_email_dict(row: dict) -> dict:
    """
    Convert a DB row to the same format _imap_get_emails() returns, so the
    fetch_email tool can merge cache hits with live IMAP results transparently.
    """
    ts = row.get("email_timestamp", "")
    # Convert 'YYYY-MM-DD HH:MM:SS' â RFC 2822 so _date_sort_key() works
    try:
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        date_str = dt.strftime("%a, %d %b %Y %H:%M:%S +0000")
    except Exception:
        date_str = ts

    # The id must be fetchable by agent/imap_utils.fetch_message() (forward,
    # open original): the row's IMAP UID, or its Message-ID header when the
    # fetcher didn't record a UID. A bare row id is meaningless to IMAP.
    uid = str(row.get("uid") or "").strip()
    msg_ref = uid if uid.isdigit() else "msgid:" + (row.get("message_id") or "").strip()

    return {
        "id":             msg_ref,
        "folder":         row.get("folder", "INBOX"),
        "from":           row.get("from_address", ""),
        "to":             row.get("to_address", ""),
        "cc":             row.get("cc", ""),
        "subject":        row.get("subject", ""),
        "date":           date_str,
        "unread":         False,    # not tracked in cache
        "has_attachment": False,    # not tracked in cache
        "body":           row.get("body", ""),
        "thread_id":      row.get("thread_id", ""),
        "_from_cache":    True,
    }


def get_cached_emails(
    username: str,
    from_ts: Optional[str] = None,
    to_ts: Optional[str] = None,
    from_address: Optional[str] = None,
    subject: Optional[str] = None,
    limit: int = 30,
) -> List[dict]:
    """
    Query the cache for the fetch_email tool.

    from_ts / to_ts: 'YYYY-MM-DD' date strings (inclusive), or None to use
        the full 2-day retention window.

    Returns email dicts in the same format as _imap_get_emails() so they can
    be merged with live IMAP results without any conversion on the caller side.
    """
    username = username.strip().lower()
    init_db()

    conditions = ["username = ?"]
    params: list = [username]

    if from_ts:
        # Append time suffix if only a date was given
        ts_from = from_ts + " 00:00:00" if len(from_ts) == 10 else from_ts
        conditions.append("email_timestamp >= ?")
        params.append(ts_from)

    if to_ts:
        ts_to = to_ts + " 23:59:59" if len(to_ts) == 10 else to_ts
        conditions.append("email_timestamp <= ?")
        params.append(ts_to)

    if from_address:
        conditions.append("lower(from_address) LIKE lower(?)")
        params.append(f"%{from_address}%")

    if subject:
        conditions.append("lower(subject) LIKE lower(?)")
        params.append(f"%{subject}%")

    where = " AND ".join(conditions)
    with _get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM user_emails WHERE {where} ORDER BY email_timestamp DESC LIMIT ?",
            params + [limit],
        ).fetchall()
        return [_row_to_email_dict(dict(r)) for r in rows]


def delete_cached_email(username: str, ref: str) -> int:
    """Drop one cached row after the email was deleted on the server, so the
    2-day cache doesn't keep serving it. `ref` is the id fetch_email handed out:
    an IMAP UID or "msgid:<Message-ID>"."""
    username = (username or "").strip().lower()
    ref = (ref or "").strip()
    if not username or not ref or not os.path.exists(USER_EMAILS_DB_PATH):
        return 0
    if ref.startswith("msgid:"):
        mid = ref[len("msgid:"):].strip()
        sql, params = "DELETE FROM user_emails WHERE username = ? AND message_id IN (?, ?, ?)", (
            username, mid, mid.strip("<>"), "<" + mid.strip("<>") + ">")
    else:
        sql, params = "DELETE FROM user_emails WHERE username = ? AND uid = ?", (username, ref)
    with _get_conn() as conn:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount
