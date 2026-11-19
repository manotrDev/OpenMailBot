"""
Device keys and pairing for mail-client add-ons (Thunderbird).

An add-on never asks the user to copy a key. Instead:

1. The add-on makes up a random secret (the "verifier"), keeps it, and sends
   only its SHA-256 (the "challenge") to POST /api/pair/start together with
   the mailboxes it wants to act for. It gets back a pair id and a short code,
   and shows the code to the user.
2. The add-on opens the server's approval page. The person at the server
   types the code they see in the add-on and approves.
3. The add-on, polling POST /api/pair/{id}/claim with the verifier, receives
   its key exactly once.

Why each piece is there:
- challenge/verifier: knowing the pair id (it is in a URL) is not enough to
  collect the key; only whoever started the pairing holds the verifier.
- typed code: the approver has to be looking at the add-on that asked, so a
  link sent by someone else ("click to approve") does not pair their device.
- one-time claim, short expiry, attempt limit: a pairing cannot be replayed
  or brute-forced.

Keys are stored as SHA-256 hashes; the plain key exists only in the add-on.
"""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from typing import Dict, List, Optional

try:
    from agent.sqlite_db import connect
except ImportError:
    # Loaded without the repo root on sys.path: add it.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from agent.sqlite_db import connect


def _ensure_private_file(path: str) -> None:
    """Make sure the database file exists with mode 600 before SQLite touches it.

    SQLite creates the ``-wal`` and ``-shm`` files with the permission bits of
    the database file, and creates a new database file with the process umask
    (typically 644). Creating the file here first closes the window in which
    any of the three could be group/world readable. Errors are left for the
    connection attempt to report, as before."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return
    try:
        if (os.fstat(fd).st_mode & 0o777) != 0o600:
            os.fchmod(fd, 0o600)
    except OSError:
        pass
    finally:
        os.close(fd)


KEY_PREFIX = "omb_dk_"
PAIRING_TTL_SECONDS = 10 * 60
MAX_CODE_ATTEMPTS = 5
MAX_PENDING_PAIRINGS = 50
# No 0/O/1/I/L: the code is read off one screen and typed into another.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def generate_pairing_key() -> str:
    """A server pairing key such as "K7QF2-9MXTD-4HRWB-6PNCA": about 99 bits,
    yet short enough to read off one screen and type on another."""
    groups = ["".join(secrets.choice(_CODE_ALPHABET) for _ in range(5)) for _ in range(4)]
    return "-".join(groups)


def normalize_pairing_key(typed: str) -> str:
    """Forgive case, spaces and dashes when a pairing key is typed."""
    return "".join(ch for ch in (typed or "").upper() if ch.isalnum())


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalize_user_ids(user_ids: List[str]) -> List[str]:
    seen, out = set(), []
    for uid in user_ids or []:
        uid = str(uid or "").strip().lower()
        if uid and uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


class PairingError(Exception):
    """Carries an HTTP status and a message safe to show the user."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class DeviceKeyStore:
    """Issued device keys, hashed, in SQLite."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            db_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "device_keys.db")
        self.db_path = db_path
        self._lock = threading.Lock()
        with self._lock, self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS device_keys (
                    id TEXT PRIMARY KEY,
                    key_hash TEXT NOT NULL UNIQUE,
                    user_ids TEXT NOT NULL,          -- JSON list of mailbox addresses
                    device_name TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_used_at REAL,
                    revoked INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("CREATE TABLE IF NOT EXISTS server_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def _connect(self, immediate: bool = False):
        """Context manager: commit on success, roll back on error, always close."""
        _ensure_private_file(self.db_path)   # holds the pairing key in the clear: mode 600 before SQLite creates -wal/-shm
        return connect(self.db_path, row_factory=sqlite3.Row, immediate=immediate, create_dirs=False)

    # -- server pairing key ---------------------------------------------------
    # Proves that whoever approves a pairing from another machine is allowed to.
    # Unlike device keys it has to be shown to the operator, so it is stored as is.

    def get_pairing_key(self) -> str:
        """The server's pairing key, created on first use."""
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute("SELECT value FROM server_settings WHERE name = 'pairing_key'").fetchone()
            if row:
                return row["value"]
            key = generate_pairing_key()
            conn.execute("INSERT INTO server_settings (name, value) VALUES ('pairing_key', ?)", (key,))
            return key

    def regenerate_pairing_key(self) -> str:
        """Replace the pairing key. Devices that are already paired are unaffected."""
        key = generate_pairing_key()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO server_settings (name, value) VALUES ('pairing_key', ?) "
                "ON CONFLICT(name) DO UPDATE SET value = excluded.value", (key,))
        return key

    def issue(self, user_ids: List[str], device_name: str) -> str:
        """Create a key for these mailboxes and return it. It is not recoverable later."""
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO device_keys (id, key_hash, user_ids, device_name, created_at) VALUES (?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, _sha256(key), json.dumps(_normalize_user_ids(user_ids)),
                 device_name[:80], time.time()),
            )
        return key

    def lookup(self, key: str) -> Optional[Dict]:
        """{"id", "user_ids", "device_name"} for a valid, unrevoked key; else None."""
        if not key or not key.startswith(KEY_PREFIX):
            return None
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT id, user_ids, device_name FROM device_keys WHERE key_hash = ? AND revoked = 0",
                (_sha256(key),),
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE device_keys SET last_used_at = ? WHERE id = ?", (time.time(), row["id"]))
        return {"id": row["id"], "user_ids": json.loads(row["user_ids"]), "device_name": row["device_name"]}

    def list_for_users(self, user_ids: List[str]) -> List[Dict]:
        """Unrevoked devices that can act for any of these mailboxes."""
        wanted = set(_normalize_user_ids(user_ids))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, user_ids, device_name, created_at, last_used_at FROM device_keys "
                "WHERE revoked = 0 ORDER BY created_at"
            ).fetchall()
        return [
            {"id": r["id"], "user_ids": json.loads(r["user_ids"]), "device_name": r["device_name"],
             "created_at": r["created_at"], "last_used_at": r["last_used_at"]}
            for r in rows if wanted & set(json.loads(r["user_ids"]))
        ]

    def revoke(self, device_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("UPDATE device_keys SET revoked = 1 WHERE id = ? AND revoked = 0", (device_id,))
            return cur.rowcount > 0


class PairingManager:
    """Pairings in progress. In memory: a restart simply means pairing again."""

    def __init__(self, store: DeviceKeyStore):
        self._store = store
        self._pending: Dict[str, Dict] = {}
        self._lock = threading.Lock()

    def _purge_locked(self):
        now = time.time()
        for pair_id in [p for p, v in self._pending.items() if v["expires_at"] < now]:
            del self._pending[pair_id]

    def _get_locked(self, pair_id: str) -> Dict:
        self._purge_locked()
        pairing = self._pending.get(pair_id)
        if not pairing:
            raise PairingError(404, "This pairing request has expired. Start again from the add-on.")
        return pairing

    def start(self, user_ids: List[str], device_name: str, challenge: str, requested_from: str = "") -> Dict:
        user_ids = _normalize_user_ids(user_ids)
        if not user_ids:
            raise PairingError(400, "No mailbox was given to pair.")
        if len(user_ids) > 25:
            raise PairingError(400, "Too many mailboxes in one pairing.")
        challenge = (challenge or "").strip().lower()
        if len(challenge) != 64 or any(c not in "0123456789abcdef" for c in challenge):
            raise PairingError(400, "Invalid pairing challenge.")

        pair_id = secrets.token_urlsafe(18)
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        with self._lock:
            self._purge_locked()
            if len(self._pending) >= MAX_PENDING_PAIRINGS:
                raise PairingError(429, "Too many pairing requests in progress. Try again in a few minutes.")
            self._pending[pair_id] = {
                "user_ids": user_ids,
                "device_name": (device_name or "Mail add-on").strip()[:80] or "Mail add-on",
                "challenge": challenge,
                "code": code,
                "requested_from": requested_from,
                "status": "pending",        # pending | approved | denied
                "attempts": 0,
                "expires_at": time.time() + PAIRING_TTL_SECONDS,
            }
        return {"pair_id": pair_id, "code": code, "expires_in": PAIRING_TTL_SECONDS}

    def describe(self, pair_id: str) -> Dict:
        """What the approval page may show. Never includes the code."""
        with self._lock:
            p = self._get_locked(pair_id)
            return {"user_ids": list(p["user_ids"]), "device_name": p["device_name"],
                    "requested_from": p["requested_from"], "status": p["status"]}

    def approve(self, pair_id: str, typed_code: str) -> None:
        typed = "".join(ch for ch in (typed_code or "").upper() if ch.isalnum())
        with self._lock:
            p = self._get_locked(pair_id)
            if p["status"] != "pending":
                raise PairingError(409, "This request was already answered.")
            if not hmac.compare_digest(typed, p["code"]):
                self._count_failure_locked(pair_id, p)
                raise PairingError(403, "That code does not match the one shown in the add-on.")
            p["status"] = "approved"

    def _count_failure_locked(self, pair_id: str, pairing: Dict) -> None:
        pairing["attempts"] += 1
        if pairing["attempts"] >= MAX_CODE_ATTEMPTS:
            del self._pending[pair_id]
            raise PairingError(403, "Too many wrong attempts. Start again from the add-on.")

    def count_failed_attempt(self, pair_id: str) -> None:
        """A wrong pairing key counts against the request just like a wrong code."""
        with self._lock:
            self._count_failure_locked(pair_id, self._get_locked(pair_id))

    def deny(self, pair_id: str) -> None:
        with self._lock:
            p = self._get_locked(pair_id)
            if p["status"] == "pending":
                p["status"] = "denied"

    def claim(self, pair_id: str, verifier: str) -> Dict:
        """{"status": "pending"|"denied"} or {"status": "approved", "key", "user_ids"} (once)."""
        with self._lock:
            p = self._get_locked(pair_id)
            if not hmac.compare_digest(_sha256(verifier or ""), p["challenge"]):
                raise PairingError(403, "This pairing was started by a different device.")
            if p["status"] == "pending":
                return {"status": "pending"}
            del self._pending[pair_id]       # approved or denied: either way it is finished
            if p["status"] == "denied":
                return {"status": "denied"}
            user_ids, device_name = p["user_ids"], p["device_name"]
        return {"status": "approved", "key": self._store.issue(user_ids, device_name), "user_ids": user_ids}
