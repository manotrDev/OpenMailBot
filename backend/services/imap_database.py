"""
IMAP Credentials Database Manager
Stores and manages user IMAP credentials (email and app password) in SQLite.
App passwords are encrypted at rest using PBKDF2+Fernet (same pattern as
settings_manager.py).  Set the IMAP_ENCRYPTION_SALT environment variable to a
random, high-entropy string before starting the backend.
"""
import os
import sys
import base64
import logging
from typing import List, Dict, Optional, Tuple
from datetime import datetime
import threading

try:
    from agent.sqlite_db import connect
except ImportError:
    # Loaded as a top-level module (``from imap_database import ...`` with only
    # backend/services or backend/ on sys.path): make the repo root importable.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from agent.sqlite_db import connect

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Encryption helpers
# ---------------------------------------------------------------------------
# Required environment variable – must be set before the backend starts.
# Use a random, high-entropy string (e.g. 32+ bytes, base64-encoded).
# Example:
#   export IMAP_ENCRYPTION_SALT="$(python -c 'import secrets,base64; \
#       print(base64.b64encode(secrets.token_bytes(32)).decode())')"
_imap_salt_raw = os.environ.get("IMAP_ENCRYPTION_SALT", "")
if not _imap_salt_raw:
    raise EnvironmentError(
        "IMAP_ENCRYPTION_SALT environment variable is not set. "
        "This is required to encrypt IMAP app passwords at rest. "
        "Set it to a random high-entropy string before starting the backend."
    )
_IMAP_ENCRYPTION_SALT: bytes = _imap_salt_raw.encode()


def _get_imap_encryption_key(user_id: str) -> bytes:
    """Derive a Fernet-compatible key from user_id + the IMAP salt."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_IMAP_ENCRYPTION_SALT,
        iterations=100_000,
        backend=default_backend(),
    )
    return base64.urlsafe_b64encode(kdf.derive(user_id.encode()))


def _encrypt_password(password: str, user_id: str) -> str:
    """Encrypt an IMAP app password for the given user."""
    key = _get_imap_encryption_key(user_id)
    return Fernet(key).encrypt(password.encode()).decode("utf-8")


def _decrypt_password(stored: str, user_id: str) -> str:
    """Decrypt a stored IMAP app password.

    If decryption fails the value is assumed to be a legacy plaintext entry
    (migration path).  A warning is logged so operators can re-save the
    credential to encrypt it.
    """
    key = _get_imap_encryption_key(user_id)
    try:
        return Fernet(key).decrypt(stored.encode()).decode("utf-8")
    except (InvalidToken, Exception):
        logger.warning(
            "Could not decrypt IMAP password for user '%s' – treating as "
            "plaintext (legacy record).  Re-save the credential to encrypt it.",
            user_id,
        )
        return stored


class IMAPDatabaseManager:
    """
    Manages IMAP user credentials in SQLite database.
    Supports multi-user storage and retrieval.
    """
    
    def __init__(self, db_path: Optional[str] = None):
        """
        Initialize IMAP database manager.
        
        Parameters
        ----------
        db_path : Optional[str]
            Path to SQLite database file. If None, uses default in backend folder.
        """
        if db_path is None:
            # Default: store in backend folder
            backend_dir = os.path.dirname(os.path.dirname(__file__))
            db_path = os.path.join(backend_dir, "imap_users.db")
        
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_database()
    
    def _init_database(self):
        """Create database tables if they don't exist"""
        with self._lock:
            with connect(self.db_path) as conn:
                cursor = conn.cursor()

                # Create users table
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS imap_users (
                        user_id TEXT PRIMARY KEY,
                        email TEXT NOT NULL,
                        app_password TEXT NOT NULL,
                        imap_host TEXT DEFAULT 'imap.gmail.com',
                        imap_port INTEGER DEFAULT 993,
                        enabled BOOLEAN DEFAULT 1,
                        last_check TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                
                # Create index on email for faster lookups
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_email ON imap_users(email)
                """)

                # Sync position per (user, folder): the highest IMAP UID already
                # handled. UIDs are only comparable under the same UIDVALIDITY.
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS imap_folder_state (
                        user_id TEXT NOT NULL,
                        folder TEXT NOT NULL,
                        uidvalidity INTEGER NOT NULL,
                        last_uid INTEGER NOT NULL,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (user_id, folder)
                    )
                """)

                # Messages the server ingested, per (user, folder, UID), so the
                # deletion check (imap_deletions.py) can notice when one is gone.
                # UIDs mean nothing under another UIDVALIDITY.
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS imap_seen_messages (
                        user_id TEXT NOT NULL,
                        folder TEXT NOT NULL,
                        uidvalidity INTEGER NOT NULL,
                        uid INTEGER NOT NULL,
                        message_id TEXT NOT NULL,
                        thread_id TEXT NOT NULL,
                        seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (user_id, folder, uid)
                    )
                """)

            print(f"✅ IMAP database initialized: {self.db_path}")
    
    def add_or_update_user(
        self,
        user_id: str,
        email: str,
        app_password: str,
        imap_host: str = "imap.gmail.com",
        imap_port: int = 993,
        enabled: bool = True
    ) -> bool:
        """
        Add new user or update existing user credentials.
        
        Parameters
        ----------
        user_id : str
            Unique user identifier (usually email)
        email : str
            Email address for IMAP login
        app_password : str
            IMAP app password
        imap_host : str
            IMAP server hostname
        imap_port : int
            IMAP SSL port
        enabled : bool
            Whether IMAP fetching is enabled for this user
        
        Returns
        -------
        bool
            True if successful
        """
        with self._lock:
            try:
                # Encrypt the password before storing
                encrypted_password = _encrypt_password(app_password, user_id)

                # IMMEDIATE: other processes (agent_backend, CLI scripts) open
                # this file too; keep the existence check and the write atomic.
                with connect(self.db_path, immediate=True) as conn:
                    cursor = conn.cursor()

                    # Check if user exists
                    cursor.execute("SELECT user_id FROM imap_users WHERE user_id = ?", (user_id,))
                    exists = cursor.fetchone() is not None

                    if exists:
                        # Update existing user
                        cursor.execute("""
                            UPDATE imap_users
                            SET email = ?,
                                app_password = ?,
                                imap_host = ?,
                                imap_port = ?,
                                enabled = ?,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE user_id = ?
                        """, (email, encrypted_password, imap_host, imap_port, enabled, user_id))
                        print(f"✅ Updated IMAP user: {user_id}")
                    else:
                        # Insert new user
                        cursor.execute("""
                            INSERT INTO imap_users
                            (user_id, email, app_password, imap_host, imap_port, enabled)
                            VALUES (?, ?, ?, ?, ?, ?)
                        """, (user_id, email, encrypted_password, imap_host, imap_port, enabled))
                        print(f"✅ Added new IMAP user: {user_id}")

                return True
            except Exception as e:
                print(f"❌ Error adding/updating IMAP user {user_id}: {e}")
                return False
    
    def get_user(self, user_id: str) -> Optional[Dict]:
        """
        Get user credentials by user_id.
        
        Returns
        -------
        Optional[Dict]
            User data dict or None if not found
        """
        with self._lock:
            with connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT user_id, email, app_password, imap_host, imap_port,
                           enabled, last_check, created_at, updated_at
                    FROM imap_users
                    WHERE user_id = ?
                """, (user_id,))

                row = cursor.fetchone()
                if row:
                    return {
                        "user_id": row[0],
                        "email": row[1],
                        "app_password": _decrypt_password(row[2], row[0]),
                        "imap_host": row[3],
                        "imap_port": row[4],
                        "enabled": bool(row[5]),
                        "last_check": row[6],
                        "created_at": row[7],
                        "updated_at": row[8]
                    }
                return None
    
    def get_all_enabled_users(self) -> List[Dict]:
        """
        Get all users with IMAP enabled.
        
        Returns
        -------
        List[Dict]
            List of user data dictionaries
        """
        with self._lock:
            with connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT user_id, email, app_password, imap_host, imap_port,
                           enabled, last_check, created_at, updated_at
                    FROM imap_users
                    WHERE enabled = 1
                    ORDER BY user_id
                """)
                
                rows = cursor.fetchall()
                users = []
                for row in rows:
                    users.append({
                        "user_id": row[0],
                        "email": row[1],
                        "app_password": _decrypt_password(row[2], row[0]),
                        "imap_host": row[3],
                        "imap_port": row[4],
                        "enabled": bool(row[5]),
                        "last_check": row[6],
                        "created_at": row[7],
                        "updated_at": row[8]
                    })
                return users
    
    def update_last_check(self, user_id: str, timestamp: Optional[datetime] = None):
        """
        Update the last_check timestamp for a user.
        
        Parameters
        ----------
        user_id : str
            User identifier
        timestamp : Optional[datetime]
            Timestamp to set. If None, uses current time.
        """
        if timestamp is None:
            timestamp = datetime.utcnow()
        
        with self._lock:
            with connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    UPDATE imap_users
                    SET last_check = ?
                    WHERE user_id = ?
                """, (timestamp.isoformat(), user_id))
    
    def get_folder_state(self, user_id: str, folder: str) -> Optional[Tuple[int, int]]:
        """Return (uidvalidity, last_uid) for a user's folder, or None if never synced."""
        with self._lock:
            with connect(self.db_path) as conn:
                row = conn.execute(
                    "SELECT uidvalidity, last_uid FROM imap_folder_state "
                    "WHERE user_id = ? AND folder = ?",
                    (user_id, folder),
                ).fetchone()
                return (int(row[0]), int(row[1])) if row else None

    def set_folder_state(self, user_id: str, folder: str, uidvalidity: int, last_uid: int):
        """Record that every UID up to last_uid in this folder has been handled."""
        with self._lock:
            with connect(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO imap_folder_state (user_id, folder, uidvalidity, last_uid)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id, folder) DO UPDATE SET
                        uidvalidity = excluded.uidvalidity,
                        last_uid = excluded.last_uid,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (user_id, folder, int(uidvalidity), int(last_uid)),
                )

    # ------------------------------------------------------------------
    # Ingested messages (deletion detection)
    # ------------------------------------------------------------------

    def record_seen_message(self, user_id: str, folder: str, uidvalidity: int, uid: int,
                            message_id: str, thread_id: str):
        """Remember that the server ingested this message from (folder, uid)."""
        with self._lock:
            with connect(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO imap_seen_messages (user_id, folder, uidvalidity, uid, message_id, thread_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, folder, uid) DO UPDATE SET
                        uidvalidity = excluded.uidvalidity,
                        message_id = excluded.message_id,
                        thread_id = excluded.thread_id,
                        seen_at = CURRENT_TIMESTAMP
                    """,
                    (user_id, folder, int(uidvalidity), int(uid), message_id, thread_id),
                )

    def get_seen_folders(self, user_id: str) -> List[str]:
        with self._lock:
            with connect(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT DISTINCT folder FROM imap_seen_messages WHERE user_id = ? ORDER BY folder",
                    (user_id,),
                ).fetchall()
                return [r[0] for r in rows]

    def get_seen_messages(self, user_id: str, folder: str) -> List[Dict]:
        """[{uidvalidity, uid, message_id, thread_id}] for one folder, by UID."""
        with self._lock:
            with connect(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT uidvalidity, uid, message_id, thread_id FROM imap_seen_messages "
                    "WHERE user_id = ? AND folder = ? ORDER BY uid",
                    (user_id, folder),
                ).fetchall()
                return [{"uidvalidity": int(r[0]), "uid": int(r[1]),
                         "message_id": r[2], "thread_id": r[3]} for r in rows]

    def forget_seen_messages(self, user_id: str, folder: str, uids: Optional[List[int]] = None,
                             except_uidvalidity: Optional[int] = None) -> int:
        """Drop records: the given UIDs, or every record of the folder whose
        UIDVALIDITY differs from except_uidvalidity, or the whole folder."""
        with self._lock:
            with connect(self.db_path) as conn:
                if uids is not None:
                    total = 0
                    for i in range(0, len(uids), 500):
                        chunk = [int(u) for u in uids[i:i + 500]]
                        cur = conn.execute(
                            f"DELETE FROM imap_seen_messages WHERE user_id = ? AND folder = ? "
                            f"AND uid IN ({','.join('?' * len(chunk))})",
                            (user_id, folder, *chunk),
                        )
                        total += cur.rowcount
                    return total
                if except_uidvalidity is not None:
                    cur = conn.execute(
                        "DELETE FROM imap_seen_messages WHERE user_id = ? AND folder = ? AND uidvalidity != ?",
                        (user_id, folder, int(except_uidvalidity)),
                    )
                    return cur.rowcount
                cur = conn.execute(
                    "DELETE FROM imap_seen_messages WHERE user_id = ? AND folder = ?", (user_id, folder)
                )
                return cur.rowcount

    def disable_user(self, user_id: str) -> bool:
        """
        Disable IMAP fetching for a user.
        
        Returns
        -------
        bool
            True if successful
        """
        with self._lock:
            try:
                with connect(self.db_path) as conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        UPDATE imap_users
                        SET enabled = 0, updated_at = CURRENT_TIMESTAMP
                        WHERE user_id = ?
                    """, (user_id,))
                print(f"✅ Disabled IMAP for user: {user_id}")
                return True
            except Exception as e:
                print(f"❌ Error disabling IMAP for user {user_id}: {e}")
                return False
    
    def enable_user(self, user_id: str) -> bool:
        """
        Enable IMAP fetching for a user.
        
        Returns
        -------
        bool
            True if successful
        """
        with self._lock:
            try:
                with connect(self.db_path) as conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        UPDATE imap_users
                        SET enabled = 1, updated_at = CURRENT_TIMESTAMP
                        WHERE user_id = ?
                    """, (user_id,))
                print(f"✅ Enabled IMAP for user: {user_id}")
                return True
            except Exception as e:
                print(f"❌ Error enabling IMAP for user {user_id}: {e}")
                return False
    
    def delete_user(self, user_id: str) -> bool:
        """
        Delete a user from the database.
        
        Returns
        -------
        bool
            True if successful
        """
        with self._lock:
            try:
                with connect(self.db_path) as conn:
                    cursor = conn.cursor()
                    cursor.execute("DELETE FROM imap_users WHERE user_id = ?", (user_id,))
                    cursor.execute("DELETE FROM imap_folder_state WHERE user_id = ?", (user_id,))
                    cursor.execute("DELETE FROM imap_seen_messages WHERE user_id = ?", (user_id,))
                print(f"✅ Deleted IMAP user: {user_id}")
                return True
            except Exception as e:
                print(f"❌ Error deleting IMAP user {user_id}: {e}")
                return False
