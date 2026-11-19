"""
Sign-in for the admin dashboard (/admin and /api/admin/*).

Logging in returns a random token that is valid for this server process only;
every /api/admin/* route except the login itself requires it. Tokens live in
memory, so restarting the server signs the admin out.

The admin password follows the same pattern as the add-on pairing key:
- On first start one is generated and printed to the console (never to the log
  files). Only a salted PBKDF2 hash is stored, in backend/device_keys.db (mode
  600), so that line is the one and only time the password can be read. Write
  it down, or sign in and change it from the dashboard.
- ADMIN_PASSWORD in the environment replaces it, and ADMIN_USERNAME replaces the
  username ("admin" by default). Both are read once, at startup.
- Lost the password? Delete the stored hash and restart; a new one is generated
  and printed:
      sqlite3 backend/device_keys.db "DELETE FROM server_settings WHERE name='admin_password_hash'"
- Wrong passwords are counted across all requests; past the limit, logins are
  refused for a while even with the right password.
"""
import hashlib
import hmac
import os
import secrets
import sys
import threading
import time
from contextlib import contextmanager
from typing import Dict, List, Optional

from fastapi import HTTPException, Request

try:
    from agent.sqlite_db import connect
except ImportError:
    # Loaded without the repo root on sys.path: add it.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from agent.sqlite_db import connect

DEFAULT_ADMIN_USERNAME = "admin"
HASH_SETTING = "admin_password_hash"
PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LENGTH = 12

TOKEN_PREFIX = "omb_admin_"
TOKEN_TTL_SECONDS = 12 * 3600

# Wrong logins across all requests (same idea as the pairing-key lockout).
_FAIL_WINDOW_SECONDS = 10 * 60
_FAIL_LIMIT = 10

_tokens: Dict[str, float] = {}   # token -> expiry
_failures: List[float] = []
_lock = threading.Lock()

_state_lock = threading.Lock()
_initialized = False
_db_path: Optional[str] = None
_username = DEFAULT_ADMIN_USERNAME
_env_password = False
_hash_cache: Optional[str] = None    # "iterations$salt_hex$hash_hex"


def _default_db_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "device_keys.db")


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


@contextmanager
def _connect():
    """Short-lived connection: commit on success, roll back on error, always closed."""
    _ensure_private_file(_db_path)   # holds the admin password hash: mode 600 before SQLite creates -wal/-shm
    with connect(_db_path, create_dirs=False) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS server_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        yield conn


def _hash_password(password: str, salt: Optional[bytes] = None, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"{iterations}${salt.hex()}${digest.hex()}"


def _verify_hash(password: str, stored: str) -> bool:
    try:
        iterations, salt_hex, digest_hex = stored.split("$")
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def _save_hash(stored: str) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO server_settings (name, value) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value = excluded.value", (HASH_SETTING, stored))


def init(db_path: Optional[str] = None, force: bool = False) -> None:
    """Read ADMIN_USERNAME / ADMIN_PASSWORD once and make sure a password exists.
    Safe to call repeatedly; only the first call (or force=True) does anything."""
    global _initialized, _db_path, _username, _env_password, _hash_cache
    with _state_lock:
        if _initialized and not force:
            return
        _db_path = db_path or _db_path or _default_db_path()
        _username = os.environ.get("ADMIN_USERNAME") or DEFAULT_ADMIN_USERNAME
        env_password = os.environ.get("ADMIN_PASSWORD") or ""
        _env_password = bool(env_password)
        if _env_password:
            _hash_cache = _hash_password(env_password)   # memory only
            print("\nAdmin sign-in: using ADMIN_PASSWORD from the environment "
                  f"(username: {_username}).\n", flush=True)
        else:
            with _connect() as conn:
                row = conn.execute("SELECT value FROM server_settings WHERE name = ?", (HASH_SETTING,)).fetchone()
            if row:
                _hash_cache = row[0]
            else:
                password = secrets.token_urlsafe(18)
                _hash_cache = _hash_password(password)
                _save_hash(_hash_cache)
                # stdout only: this must not reach the log files. Only the hash
                # is stored, so this is the one time the password is shown.
                print(
                    "\n" + "=" * 64 + "\n"
                    "ADMIN PASSWORD (generated, shown ONCE, write it down now)\n"
                    f"   username: {_username}\n"
                    f"   password: {password}\n"
                    "Only a hash is stored, so it cannot be shown again. You can change it\n"
                    "after signing in. If it is lost, delete the stored hash and restart:\n"
                    "   sqlite3 backend/device_keys.db \"DELETE FROM server_settings "
                    "WHERE name='admin_password_hash'\"\n"
                    + "=" * 64 + "\n",
                    flush=True,
                )
        _initialized = True


def announce_admin_password() -> None:
    """Startup hook: generates and prints the admin password if needed."""
    init()


def _purge_locked() -> None:
    now = time.time()
    for token in [t for t, expiry in _tokens.items() if expiry < now]:
        del _tokens[token]


def _check_not_locked() -> None:
    now = time.time()
    with _lock:
        _failures[:] = [t for t in _failures if t > now - _FAIL_WINDOW_SECONDS]
        locked = len(_failures) >= _FAIL_LIMIT
    if locked:
        raise HTTPException(status_code=429, detail="Too many wrong admin logins. Wait ten minutes and try again.")


def _record_failure() -> None:
    with _lock:
        _failures.append(time.time())


def _password_ok(password: str) -> bool:
    return _verify_hash(password or "", _hash_cache or "")


def login(username: str, password: str) -> str:
    """Return a new admin token, or raise 401 (429 when locked out)."""
    init()
    _check_not_locked()
    # Both checks always run so timing does not reveal which part was wrong.
    user_ok = hmac.compare_digest((username or "").encode(), _username.encode())
    pass_ok = _password_ok(password)
    if not (user_ok and pass_ok):
        _record_failure()
        raise HTTPException(status_code=401, detail="Invalid admin username or password")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    with _lock:
        _purge_locked()
        _tokens[token] = time.time() + TOKEN_TTL_SECONDS
    return token


def change_password(current_token: str, current_password: str, new_password: str) -> None:
    """Replace the admin password and end every other session."""
    global _hash_cache
    init()
    if _env_password:
        raise HTTPException(status_code=409, detail="ADMIN_PASSWORD is set in the environment; remove it to manage the password here.")
    if len(new_password or "") < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=422, detail=f"The new password must be at least {MIN_PASSWORD_LENGTH} characters.")
    _check_not_locked()
    if not _password_ok(current_password):
        _record_failure()
        raise HTTPException(status_code=403, detail="Current password is wrong.")
    stored = _hash_password(new_password)
    with _state_lock:
        _save_hash(stored)
        _hash_cache = stored
    with _lock:
        for token in [t for t in _tokens if t != current_token]:
            del _tokens[token]


def logout(token: str) -> None:
    with _lock:
        _tokens.pop(token, None)


def _bearer(request: Request) -> str:
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def is_admin(request: Request) -> bool:
    """True when the request carries a live admin token."""
    token = _bearer(request)
    with _lock:
        _purge_locked()
        return bool(token) and token in _tokens


def require_admin(request: Request) -> None:
    """FastAPI dependency: the request must carry a live admin token."""
    token = _bearer(request)
    with _lock:
        _purge_locked()
        valid = bool(token) and token in _tokens
    if not valid:
        raise HTTPException(status_code=401, detail="Admin sign-in required")
