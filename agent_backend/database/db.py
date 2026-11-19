"""
agent_backend/database/db.py
=======================================================================
SQLite access layer for agent_backend/main.py.

Two SQLite files live in this folder (agent_backend/database/):

  app.db           -> users, user_accounts, credential_mapping
  oauth_tokens.db  -> gmail_accounts, zoho_accounts  (same schema as
                      oauth_test/database.py, so tokens can be copied over)

IMAP app passwords are NOT stored here - they stay in the existing
encrypted store backend/imap_users.db (backend/services/imap_database.py),
keyed by the IMAP email address, which is the user_id agent/tool.py expects.

How the three app.db tables fit together
----------------------------------------
users               one row per login (username + password hash)
user_accounts       "user mapping": which mailboxes a user has connected,
                    one row per (user, email, provider), provider is one of
                    google / zoho / imap
credential_mapping  "credential mapping": for each user_accounts row, where
                    its secret lives - db file, table, key column, key value -
                    so resolve_account_credentials() (and future tools) can
                    look it up without knowing each provider's storage.

Paths can be overridden with AGENT_APP_DB_PATH / AGENT_OAUTH_DB_PATH.
=======================================================================
"""

import hashlib
import hmac
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from agent.sqlite_db import connect

DATABASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(DATABASE_DIR))

APP_DB_PATH = os.getenv("AGENT_APP_DB_PATH", os.path.join(DATABASE_DIR, "app.db"))
OAUTH_DB_PATH = os.getenv("AGENT_OAUTH_DB_PATH", os.path.join(DATABASE_DIR, "oauth_tokens.db"))
# Same default location IMAPDatabaseManager() uses.
IMAP_DB_PATH = os.path.join(PROJECT_ROOT, "backend", "imap_users.db")

PROVIDERS = ("google", "zoho", "imap")

# Where each provider's credentials are stored - written into
# credential_mapping so it is visible from the db itself.
CREDENTIAL_STORES = {
    "google": {"db": OAUTH_DB_PATH, "table": "gmail_accounts", "key_column": "email", "type": "oauth2"},
    "zoho": {"db": OAUTH_DB_PATH, "table": "zoho_accounts", "key_column": "email", "type": "oauth2"},
    "imap": {"db": IMAP_DB_PATH, "table": "imap_users", "key_column": "user_id", "type": "app_password"},
}


APP_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS user_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    provider TEXT NOT NULL CHECK (provider IN ('google', 'zoho', 'imap')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (user_id, email, provider)
);

CREATE INDEX IF NOT EXISTS idx_user_accounts_user ON user_accounts(user_id);

CREATE TABLE IF NOT EXISTS credential_mapping (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL UNIQUE REFERENCES user_accounts(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    credential_type TEXT NOT NULL,      -- oauth2 | app_password
    storage_db TEXT NOT NULL,           -- path relative to the project root
    storage_table TEXT NOT NULL,
    storage_key_column TEXT NOT NULL,
    storage_key_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_preferences (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    display_name TEXT NOT NULL DEFAULT '',
    special_requests TEXT NOT NULL DEFAULT '',
    imported_emails TEXT NOT NULL DEFAULT '[]',
    signature TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_email TEXT NOT NULL,
    contact_email TEXT NOT NULL,
    contact_name TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL,
    UNIQUE(user_id, account_email, contact_email)
);

CREATE INDEX IF NOT EXISTS idx_contacts_lookup ON contacts(user_id, account_email);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    entry_date TEXT NOT NULL,
    schedule_datetime TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reminders_user ON reminders(user_id, schedule_datetime);
"""

# Copied from oauth_test/database.py so rows are interchangeable.
OAUTH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS gmail_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    refresh_token TEXT NOT NULL,
    access_token TEXT NOT NULL,
    token_expiry TEXT NOT NULL,
    history_id TEXT,
    connected_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS zoho_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    account_id TEXT NOT NULL,
    refresh_token TEXT NOT NULL,
    access_token TEXT NOT NULL,
    token_expiry TEXT NOT NULL,
    api_domain TEXT,
    connected_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db() -> None:
    """Create both db files and all tables if missing. Safe to call repeatedly."""
    for path, schema in ((APP_DB_PATH, APP_SCHEMA_SQL), (OAUTH_DB_PATH, OAUTH_SCHEMA_SQL)):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with connect(path) as conn:
            conn.executescript(schema)


@contextmanager
def get_connection(db_path: str):
    with connect(db_path, row_factory=sqlite3.Row, foreign_keys=True, create_dirs=False) as conn:
        yield conn


# ============================================================
# USERS (login)
# ============================================================

_PBKDF2_ITERATIONS = 200_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt, expected = stored.split("$")
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
    return hmac.compare_digest(digest.hex(), expected)


def create_user(username: str, password: str) -> dict:
    """Raises ValueError if the username is already taken."""
    with get_connection(APP_DB_PATH) as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                (username, hash_password(password), _now()),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            raise ValueError("Username already exists")
        return {"id": cur.lastrowid, "username": username}


def authenticate_user(username: str, password: str) -> dict | None:
    with get_connection(APP_DB_PATH) as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return None
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (_now(), row["id"]))
        conn.commit()
        return {"id": row["id"], "username": row["username"]}


def get_user_by_id(user_id: int) -> dict | None:
    with get_connection(APP_DB_PATH) as conn:
        row = conn.execute("SELECT id, username FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None


# ============================================================
# USER ACCOUNTS (user mapping) + CREDENTIAL MAPPING
# ============================================================

def link_account(user_id: int, email: str, provider: str) -> dict:
    """Map `email` (on `provider`) to `user_id` and record where its credentials
    live. Idempotent - reconnecting the same mailbox just refreshes timestamps."""
    if provider not in PROVIDERS:
        raise ValueError(f"Unknown provider '{provider}'")

    store = CREDENTIAL_STORES[provider]
    now = _now()

    with get_connection(APP_DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO user_accounts (user_id, email, provider, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, email, provider) DO UPDATE SET updated_at = excluded.updated_at
            """,
            (user_id, email, provider, now, now),
        )
        account_id = conn.execute(
            "SELECT id FROM user_accounts WHERE user_id = ? AND email = ? AND provider = ?",
            (user_id, email, provider),
        ).fetchone()["id"]

        conn.execute(
            """
            INSERT INTO credential_mapping
                (account_id, user_id, provider, credential_type, storage_db,
                 storage_table, storage_key_column, storage_key_value, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                credential_type = excluded.credential_type,
                storage_db = excluded.storage_db,
                storage_table = excluded.storage_table,
                storage_key_column = excluded.storage_key_column,
                storage_key_value = excluded.storage_key_value,
                updated_at = excluded.updated_at
            """,
            (
                account_id, user_id, provider, store["type"],
                os.path.relpath(store["db"], PROJECT_ROOT),
                store["table"], store["key_column"], email, now,
            ),
        )
        conn.commit()

    return get_user_account(user_id, account_id)


def list_user_accounts(user_id: int) -> list[dict]:
    """Every mailbox `user_id` has connected, joined with where its credentials live."""
    with get_connection(APP_DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.email, a.provider, a.created_at, a.updated_at,
                   c.credential_type, c.storage_db, c.storage_table,
                   c.storage_key_column, c.storage_key_value
            FROM user_accounts a
            LEFT JOIN credential_mapping c ON c.account_id = a.id
            WHERE a.user_id = ?
            ORDER BY a.created_at
            """,
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_user_account(user_id: int, account_id: int) -> dict | None:
    """Only returns the account if it belongs to `user_id`."""
    return next((a for a in list_user_accounts(user_id) if a["id"] == account_id), None)


def unlink_account(user_id: int, account_id: int) -> dict | None:
    """Remove the mapping. Returns the removed account plus `orphaned`: True when
    no other user maps the same mailbox, so the caller may delete its credentials."""
    account = get_user_account(user_id, account_id)
    if not account:
        return None

    with get_connection(APP_DB_PATH) as conn:
        conn.execute("DELETE FROM user_accounts WHERE id = ? AND user_id = ?", (account_id, user_id))
        conn.commit()
        still_used = conn.execute(
            "SELECT 1 FROM user_accounts WHERE email = ? AND provider = ? LIMIT 1",
            (account["email"], account["provider"]),
        ).fetchone()

    account["orphaned"] = still_used is None
    return account


def resolve_account_credentials(user_id: int, account_id: int) -> dict:
    """Follow credential_mapping to the actual stored credential row.

    Entry point for tools: given the logged-in user + the account picked in the
    chat UI, returns {"account": ..., "credentials": {...row from the store...}}.
    IMAP rows come back with the decrypted app password via IMAPDatabaseManager.
    """
    account = get_user_account(user_id, account_id)
    if not account:
        raise ValueError(f"Account {account_id} is not linked to this user")

    if account["provider"] == "imap":
        from backend.services.imap_database import IMAPDatabaseManager

        creds = IMAPDatabaseManager(IMAP_DB_PATH).get_user(account["storage_key_value"])
    else:
        db_path = os.path.join(PROJECT_ROOT, account["storage_db"])
        with get_connection(db_path) as conn:
            # table/column names come from CREDENTIAL_STORES, never from user input
            row = conn.execute(
                f"SELECT * FROM {account['storage_table']} WHERE {account['storage_key_column']} = ?",
                (account["storage_key_value"],),
            ).fetchone()
            creds = dict(row) if row else None

    if not creds:
        raise ValueError(f"No stored credentials for {account['email']} ({account['provider']})")
    return {"account": account, "credentials": creds}


# ============================================================
# GMAIL TOKENS (oauth_tokens.db) - same API as oauth_test/database.py
# ============================================================

def upsert_account(
    email: str,
    refresh_token: str,
    access_token: str,
    token_expiry: str,
    history_id: str,
    connected_at: str,
) -> None:
    with get_connection(OAUTH_DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO gmail_accounts
                (email, refresh_token, access_token, token_expiry, history_id, connected_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(email) DO UPDATE SET
                refresh_token = excluded.refresh_token,
                access_token = excluded.access_token,
                token_expiry = excluded.token_expiry,
                history_id = excluded.history_id
            """,
            (email, refresh_token, access_token, token_expiry, history_id, connected_at),
        )
        conn.commit()


def update_tokens(email: str, access_token: str, token_expiry: str) -> None:
    with get_connection(OAUTH_DB_PATH) as conn:
        conn.execute(
            "UPDATE gmail_accounts SET access_token = ?, token_expiry = ? WHERE email = ?",
            (access_token, token_expiry, email),
        )
        conn.commit()


def get_account_by_email(email: str) -> dict | None:
    with get_connection(OAUTH_DB_PATH) as conn:
        row = conn.execute("SELECT * FROM gmail_accounts WHERE email = ?", (email,)).fetchone()
        return dict(row) if row else None


# ============================================================
# ZOHO TOKENS (oauth_tokens.db)
# ============================================================

def upsert_zoho_account(
    email: str,
    account_id: str,
    refresh_token: str,
    access_token: str,
    token_expiry: str,
    api_domain: str,
    connected_at: str,
) -> None:
    with get_connection(OAUTH_DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO zoho_accounts
                (email, account_id, refresh_token, access_token, token_expiry, api_domain, connected_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(email) DO UPDATE SET
                account_id = excluded.account_id,
                refresh_token = excluded.refresh_token,
                access_token = excluded.access_token,
                token_expiry = excluded.token_expiry,
                api_domain = excluded.api_domain
            """,
            (email, account_id, refresh_token, access_token, token_expiry, api_domain, connected_at),
        )
        conn.commit()


def update_zoho_tokens(email: str, access_token: str, token_expiry: str) -> None:
    with get_connection(OAUTH_DB_PATH) as conn:
        conn.execute(
            "UPDATE zoho_accounts SET access_token = ?, token_expiry = ? WHERE email = ?",
            (access_token, token_expiry, email),
        )
        conn.commit()


def get_zoho_account_by_email(email: str) -> dict | None:
    with get_connection(OAUTH_DB_PATH) as conn:
        row = conn.execute("SELECT * FROM zoho_accounts WHERE email = ?", (email,)).fetchone()
        return dict(row) if row else None


def delete_oauth_tokens(provider: str, email: str) -> None:
    table = {"google": "gmail_accounts", "zoho": "zoho_accounts"}[provider]
    with get_connection(OAUTH_DB_PATH) as conn:
        conn.execute(f"DELETE FROM {table} WHERE email = ?", (email,))
        conn.commit()


# ============================================================
# USER PREFERENCES
# ============================================================

def get_user_preferences(user_id: int) -> dict | None:
    with get_connection(APP_DB_PATH) as conn:
        row = conn.execute(
            "SELECT * FROM user_preferences WHERE user_id = ?", (user_id,)
        ).fetchone()
        return dict(row) if row else None


def set_user_preferences(
    user_id: int,
    display_name: str = "",
    special_requests: str = "",
    imported_emails_json: str = "[]",
    signature: str = "",
) -> dict:
    now = _now()
    with get_connection(APP_DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO user_preferences (user_id, display_name, special_requests, imported_emails, signature, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                display_name = excluded.display_name,
                special_requests = excluded.special_requests,
                imported_emails = excluded.imported_emails,
                signature = excluded.signature,
                updated_at = excluded.updated_at
            """,
            (user_id, display_name, special_requests, imported_emails_json, signature, now),
        )
        conn.commit()
    return get_user_preferences(user_id) or {}


# ============================================================
# CONTACTS (dedup index + lookup)
# ============================================================

def get_user_ids_by_account_email(account_email: str) -> list:
    """All user IDs that have linked this mailbox email."""
    with get_connection(APP_DB_PATH) as conn:
        rows = conn.execute(
            "SELECT DISTINCT user_id FROM user_accounts WHERE lower(email) = ?",
            (account_email.strip().lower(),),
        ).fetchall()
        return [r["user_id"] for r in rows]


def is_contact_new(user_id: int, account_email: str, contact_email: str) -> bool:
    """Return True if this contact has NOT been synced yet for this user+account."""
    with get_connection(APP_DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM contacts WHERE user_id = ? AND account_email = ? AND contact_email = ?",
            (user_id, account_email.lower(), contact_email.lower()),
        ).fetchone()
        return row is None


def insert_contact(
    user_id: int,
    account_email: str,
    contact_email: str,
    contact_name: str = "",
    source: str = "",
) -> None:
    """Record that this contact has been synced. Silently ignored on duplicate."""
    with get_connection(APP_DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO contacts
                (user_id, account_email, contact_email, contact_name, source, synced_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, account_email.lower(), contact_email.lower(), contact_name, source, _now()),
        )
        conn.commit()


def get_contacts_sync_stats(user_id: int, account_email: str) -> dict:
    """How many contacts synced and when the last sync ran for this account."""
    with get_connection(APP_DB_PATH) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt, MAX(synced_at) AS last_synced FROM contacts WHERE user_id = ? AND account_email = ?",
            (user_id, account_email.lower()),
        ).fetchone()
        return {"count": row["cnt"], "last_synced": row["last_synced"]}


def get_preferences_by_email(email: str) -> dict | None:
    """Look up user preferences via the mailbox email (resolves OMB user through user_accounts)."""
    email = email.strip().lower()
    with get_connection(APP_DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT p.* FROM user_preferences p
            JOIN user_accounts a ON a.user_id = p.user_id
            WHERE lower(a.email) = ?
            ORDER BY p.updated_at DESC
            LIMIT 1
            """,
            (email,),
        ).fetchone()
        return dict(row) if row else None


# ============================================================
# REMINDERS
# ============================================================

def add_reminder(
    user_id: int,
    name: str,
    description: str,
    entry_date: str,
    schedule_datetime: str,
) -> dict:
    with get_connection(APP_DB_PATH) as conn:
        cur = conn.execute(
            """INSERT INTO reminders
               (user_id, name, description, entry_date, schedule_datetime, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, name, description, entry_date, schedule_datetime, _now()),
        )
        conn.commit()
        return {"id": cur.lastrowid, "user_id": user_id, "name": name,
                "description": description, "entry_date": entry_date,
                "schedule_datetime": schedule_datetime}


def get_live_reminders(user_id: int) -> list:
    """Delete overdue reminders, then return upcoming ones sorted by schedule time."""
    with get_connection(APP_DB_PATH) as conn:
        conn.execute(
            "DELETE FROM reminders WHERE user_id = ? AND schedule_datetime < datetime('now')",
            (user_id,),
        )
        conn.commit()
        rows = conn.execute(
            """SELECT id, name, description, entry_date, schedule_datetime
               FROM reminders WHERE user_id = ?
               ORDER BY schedule_datetime ASC""",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_user_id_by_account_email(email: str) -> int | None:
    """Return the first user_id that has this email in their accounts."""
    with get_connection(APP_DB_PATH) as conn:
        row = conn.execute(
            "SELECT user_id FROM user_accounts WHERE lower(email) = ? LIMIT 1",
            (email.strip().lower(),),
        ).fetchone()
        return row["user_id"] if row else None
