"""
Deactivating and deleting mailbox users from the admin panel.

A "user" here is a mailbox address, the same id the admin account list shows
(a folder under backend/data/, or a row in imap_users).

Deactivate
    The mailbox is recorded in user_status.db. Every non-admin request that
    names it is refused (see backend.pairing.enforce_device_key) and its IMAP
    sync is switched off. Nothing is deleted; reactivating restores IMAP sync
    if it was on before.

Delete
    Removes everything the server holds for the mailbox:

    backend/data/{mailbox}/                     mail, attachments, vectors, settings, drafts, tone
    agent/data/{mailbox}/                       vectors from the old layout
    agent/data/lockbook/label_email_metrics_{mailbox}.json
    backend/imap_users.db                       imap_users, imap_folder_state, imap_seen_messages
    backend/device_keys.db                      the mailbox is taken off every device key;
                                                a key left with no mailbox is deleted
    agent_backend/database/oauth_tokens.db      gmail_accounts, zoho_accounts
    agent_backend/database/app.db               user_accounts (+ credential_mapping), contacts
                                                for that mailbox; the agent-app login whose
                                                username is the mailbox, when it has no other
                                                mailbox linked (with its preferences,
                                                reminders, contacts and chat history)
    agent_backend/database/user_emails/emails.db  user_emails

    Remote vector stores (Pinecone, Weaviate) and Neo4j are not touched; the
    report says when the mailbox's settings point at one.

`preview_delete` returns the same report without changing anything, so the
admin can see what will go before confirming.
"""
import json
import os
import shutil
import sqlite3
import threading
import time
from typing import Dict, List, Optional, Set

from agent import data_paths
from agent.sqlite_db import connect

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(_BACKEND_DIR)


def normalize(user_id: str) -> str:
    return str(user_id or "").strip().lower()


# ---------------------------------------------------------------------------
# Deactivation
# ---------------------------------------------------------------------------

class UserStatusStore:
    """Deactivated mailboxes. Checked on every request, so the set is kept in
    memory and the database is read only at start and written on change."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or os.path.join(_BACKEND_DIR, "user_status.db")
        self._lock = threading.Lock()
        with connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_status (
                    user_id TEXT PRIMARY KEY,
                    deactivated_at REAL NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    imap_was_enabled INTEGER NOT NULL DEFAULT 0
                )
            """)
            rows = conn.execute("SELECT user_id FROM user_status").fetchall()
        self._deactivated: Set[str] = {normalize(r[0]) for r in rows}

    def is_deactivated(self, user_id: str) -> bool:
        return normalize(user_id) in self._deactivated

    def deactivated(self) -> Set[str]:
        return set(self._deactivated)

    def get(self, user_id: str) -> Optional[Dict]:
        with connect(self.db_path, row_factory=sqlite3.Row, create_dirs=False) as conn:
            row = conn.execute(
                "SELECT user_id, deactivated_at, reason, imap_was_enabled FROM user_status WHERE user_id = ?",
                (normalize(user_id),)).fetchone()
        return dict(row) if row else None

    def deactivate(self, user_id: str, reason: str = "", imap_was_enabled: bool = False) -> None:
        uid = normalize(user_id)
        with self._lock:
            with connect(self.db_path, create_dirs=False) as conn:
                # A second deactivate keeps the first imap_was_enabled: by then
                # IMAP is already off, and reading it again would lose the truth.
                conn.execute(
                    "INSERT INTO user_status (user_id, deactivated_at, reason, imap_was_enabled) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET reason = excluded.reason",
                    (uid, time.time(), reason[:500], int(bool(imap_was_enabled))))
            self._deactivated.add(uid)

    def reactivate(self, user_id: str) -> Optional[Dict]:
        """Clears the flag and returns the row that was there (None if it was not)."""
        uid = normalize(user_id)
        with self._lock:
            row = self.get(uid)
            with connect(self.db_path, create_dirs=False) as conn:
                conn.execute("DELETE FROM user_status WHERE user_id = ?", (uid,))
            self._deactivated.discard(uid)
        return row


# ---------------------------------------------------------------------------
# Deletion
# ---------------------------------------------------------------------------

def _agent_backend_paths() -> Dict[str, str]:
    """Paths the agent app (agent_backend) uses, honouring its env overrides."""
    try:
        from agent_backend.database import db as agent_db
        app_db, oauth_db = agent_db.APP_DB_PATH, agent_db.OAUTH_DB_PATH
    except Exception:
        base = os.path.join(_REPO_ROOT, "agent_backend", "database")
        app_db = os.getenv("AGENT_APP_DB_PATH", os.path.join(base, "app.db"))
        oauth_db = os.getenv("AGENT_OAUTH_DB_PATH", os.path.join(base, "oauth_tokens.db"))
    try:
        from agent_backend.database import user_emails_db
        emails_db = user_emails_db.USER_EMAILS_DB_PATH
    except Exception:
        emails_db = os.path.join(_REPO_ROOT, "agent_backend", "database", "user_emails", "emails.db")
    return {"app_db": app_db, "oauth_db": oauth_db, "emails_db": emails_db}


def _table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _count_or_delete(conn, table: str, where: str, params, delete: bool) -> int:
    if not _table_exists(conn, table):
        return 0
    if delete:
        return conn.execute(f"DELETE FROM {table} WHERE {where}", params).rowcount
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _release_chroma_clients(under: str) -> None:
    """ChromaDB keeps one open system per persist path for the whole process.
    Drop the ones inside a folder we are about to delete, so a later client for
    the same path (a re-added mailbox) starts clean instead of on a deleted file."""
    try:
        from chromadb.api.shared_system_client import SharedSystemClient
    except Exception:
        return
    under = os.path.abspath(under) + os.sep
    systems = getattr(SharedSystemClient, "_identifier_to_system", {}) or {}
    for ident in list(systems):
        try:
            if os.path.abspath(str(ident)).startswith(under) or os.path.abspath(str(ident)) + os.sep == under:
                system = systems.pop(ident)
                getattr(SharedSystemClient, "_identifier_to_refcount", {}).pop(ident, None)
                try:
                    system.stop()
                except Exception:
                    pass
        except Exception:
            continue


class UserPurger:
    def __init__(self, imap_db=None, device_keys=None, status_store: Optional[UserStatusStore] = None):
        self.imap_db = imap_db            # IMAPDatabaseManager or None
        self.device_keys = device_keys    # DeviceKeyStore
        self.status_store = status_store

    # -- folders ------------------------------------------------------------

    def _folders(self, mailbox: str, raw_id: str) -> List[str]:
        """Folders that belong to this mailbox. Both the id as listed and its
        lower-case form, since older folders were not always lower-cased."""
        out = []
        for seg in {raw_id.strip(), mailbox}:
            for path in (data_paths.user_dir(seg),
                         os.path.join(data_paths.AGENT_DATA_DIR, data_paths._safe_segment(seg))):
                if os.path.isdir(path) and path not in out:
                    out.append(path)
        return out

    def _files(self, mailbox: str, raw_id: str) -> List[str]:
        out = []
        for seg in {raw_id.strip(), mailbox}:
            p = os.path.join(data_paths.lockbook_dir(), f"label_email_metrics_{data_paths._safe_segment(seg)}.json")
            if os.path.isfile(p) and p not in out:
                out.append(p)
        return out

    @staticmethod
    def _remote_vector_note(mailbox: str) -> Optional[str]:
        # SettingsManager creates the user's folder and db when they are missing;
        # a preview must not do that.
        if not os.path.isfile(os.path.join(data_paths.sql_dir(mailbox), "chat_thread_processing.db")):
            return None
        try:
            from agent.services.settings_manager import SettingsManager
            provider = (SettingsManager(mailbox).get_settings() or {}).get("vector_provider", "")
        except Exception:
            return None
        provider = str(provider or "").lower()
        if provider in ("pinecone", "weaviate"):
            return (f"This mailbox stores vectors in {provider}. That remote index was not "
                    f"cleared; remove its namespace there if you need it gone.")
        return None

    # -- the work -----------------------------------------------------------

    def run(self, user_id: str, dry_run: bool) -> Dict:
        raw_id = str(user_id or "").strip()
        mailbox = normalize(raw_id)
        if not mailbox or "@" not in mailbox:
            raise ValueError("Not a mailbox address")
        data_paths._safe_segment(raw_id)          # refuses "../", "/" etc.

        report: Dict = {"user_id": mailbox, "dry_run": dry_run,
                        "databases": {}, "folders": [], "files": [], "notes": [], "errors": []}
        dbs = report["databases"]

        def record(db_label: str, table: str, n: int):
            if n:
                tables = dbs.setdefault(db_label, {})
                tables[table] = tables.get(table, 0) + n

        def guarded(label: str, fn):
            try:
                fn()
            except Exception as e:      # keep going: one broken db must not stop the rest
                report["errors"].append(f"{label}: {e}")

        if not dry_run and self.status_store is not None:
            # Block the mailbox first so nothing writes new data while we delete.
            self.status_store.deactivate(mailbox, reason="being deleted")

        note = self._remote_vector_note(mailbox)
        if note:
            report["notes"].append(note)

        # IMAP --------------------------------------------------------------
        def imap():
            if self.imap_db is None or not os.path.exists(self.imap_db.db_path):
                return
            if not dry_run:
                # Stop the monitor picking it up again before the rows go.
                self.imap_db.disable_user(raw_id)
                self.imap_db.disable_user(mailbox)
            with connect(self.imap_db.db_path, create_dirs=False) as conn:
                for t in ("imap_users", "imap_folder_state", "imap_seen_messages"):
                    record("imap_users.db", t, _count_or_delete(
                        conn, t, "lower(user_id) = ?", (mailbox,), not dry_run))
        guarded("imap_users.db", imap)

        # Device keys -------------------------------------------------------
        def devices():
            if self.device_keys is None or not os.path.exists(self.device_keys.db_path):
                return
            with self.device_keys._lock, connect(self.device_keys.db_path, row_factory=sqlite3.Row,
                                                 create_dirs=False) as conn:
                removed = narrowed = 0
                for row in conn.execute("SELECT id, user_ids FROM device_keys").fetchall():
                    ids = json.loads(row["user_ids"] or "[]")
                    if mailbox not in [normalize(i) for i in ids]:
                        continue
                    remaining = [i for i in ids if normalize(i) != mailbox]
                    if remaining:
                        narrowed += 1
                        if not dry_run:
                            conn.execute("UPDATE device_keys SET user_ids = ? WHERE id = ?",
                                         (json.dumps(remaining), row["id"]))
                    else:
                        removed += 1
                        if not dry_run:
                            conn.execute("DELETE FROM device_keys WHERE id = ?", (row["id"],))
                record("device_keys.db", "device_keys (deleted)", removed)
                record("device_keys.db", "device_keys (mailbox removed, key kept for its other mailboxes)", narrowed)
        guarded("device_keys.db", devices)

        paths = _agent_backend_paths()

        # OAuth tokens ------------------------------------------------------
        def oauth():
            if not os.path.exists(paths["oauth_db"]):
                return
            with connect(paths["oauth_db"], create_dirs=False) as conn:
                for t in ("gmail_accounts", "zoho_accounts"):
                    record("oauth_tokens.db", t, _count_or_delete(
                        conn, t, "lower(email) = ?", (mailbox,), not dry_run))
        guarded("oauth_tokens.db", oauth)

        # Agent app (app.db) + stored emails -------------------------------
        app_user_ids: List[int] = []

        def app():
            if not os.path.exists(paths["app_db"]):
                return
            with connect(paths["app_db"], row_factory=sqlite3.Row, create_dirs=False) as conn:
                d = not dry_run
                acct_ids: List[int] = []
                if _table_exists(conn, "user_accounts"):
                    acct_ids = [r["id"] for r in conn.execute(
                        "SELECT id FROM user_accounts WHERE lower(email) = ?", (mailbox,))]
                    if acct_ids:
                        marks = ",".join("?" * len(acct_ids))
                        record("app.db", "credential_mapping", _count_or_delete(
                            conn, "credential_mapping", f"account_id IN ({marks})", acct_ids, d))
                        record("app.db", "user_accounts", _count_or_delete(
                            conn, "user_accounts", f"id IN ({marks})", acct_ids, d))
                record("app.db", "contacts", _count_or_delete(
                    conn, "contacts", "lower(account_email) = ?", (mailbox,), d))

                # The agent-app login named after this mailbox.
                if not _table_exists(conn, "users"):
                    return
                for u in conn.execute("SELECT id, username FROM users WHERE lower(username) = ?",
                                      (mailbox,)).fetchall():
                    others = conn.execute(
                        "SELECT email FROM user_accounts WHERE user_id = ? AND lower(email) != ?",
                        (u["id"], mailbox)).fetchall() if _table_exists(conn, "user_accounts") else []
                    if others:
                        report["notes"].append(
                            f"Agent-app login '{u['username']}' was kept: it still has other mailboxes "
                            f"linked ({', '.join(r['email'] for r in others)}).")
                        continue
                    app_user_ids.append(u["id"])
                    # Its only mailbox links were this mailbox's, already handled
                    # above; leftovers here are orphans. Excluded so a preview
                    # does not count a row twice.
                    not_counted = f" AND account_id NOT IN ({','.join('?' * len(acct_ids))})" if acct_ids else ""
                    record("app.db", "credential_mapping", _count_or_delete(
                        conn, "credential_mapping", "user_id = ?" + not_counted, [u["id"], *acct_ids], d))
                    for t in ("user_preferences", "reminders", "contacts"):
                        record("app.db", t, _count_or_delete(conn, t, "user_id = ?" + (
                            " AND lower(account_email) != ?" if t == "contacts" else ""),
                            (u["id"], mailbox) if t == "contacts" else (u["id"],), d))
                    record("app.db", "users", _count_or_delete(conn, "users", "id = ?", (u["id"],), d))
        guarded("app.db", app)

        def emails():
            if not os.path.exists(paths["emails_db"]):
                return
            with connect(paths["emails_db"], create_dirs=False) as conn:
                where, params = "lower(username) = ?", [mailbox]
                if app_user_ids:
                    where += f" OR user_id IN ({','.join('?' * len(app_user_ids))})"
                    params += app_user_ids
                record("emails.db", "user_emails", _count_or_delete(conn, "user_emails", where, params, not dry_run))
        guarded("emails.db", emails)

        # Folders and files -------------------------------------------------
        folders = self._folders(mailbox, raw_id)
        for uid in app_user_ids:
            p = data_paths.chat_history_dir(uid)
            if os.path.isdir(p):
                folders.append(p)
        for path in folders:
            report["folders"].append({"path": os.path.relpath(path, _REPO_ROOT), "bytes": _dir_size(path)})
            if not dry_run:
                def rm(path=path):
                    _release_chroma_clients(path)
                    shutil.rmtree(path)
                guarded(os.path.relpath(path, _REPO_ROOT), rm)
        for path in self._files(mailbox, raw_id):
            report["files"].append(os.path.relpath(path, _REPO_ROOT))
            if not dry_run:
                guarded(os.path.relpath(path, _REPO_ROOT), lambda path=path: os.remove(path))

        if not dry_run and self.status_store is not None and not report["errors"]:
            # Fully gone: a mailbox re-added later with this address starts fresh.
            # On a partial failure it stays blocked until the admin retries.
            self.status_store.reactivate(mailbox)
        return report


_status_store: Optional[UserStatusStore] = None
_status_store_lock = threading.Lock()


def status_store() -> UserStatusStore:
    """The process-wide store (pairing's request check and the admin routes share it)."""
    global _status_store
    with _status_store_lock:
        if _status_store is None:
            _status_store = UserStatusStore()
        return _status_store
