"""
Google identity tokens from the Gmail add-on.

The Gmail add-on runs on Google's servers and cannot do the typed-code pairing
that Thunderbird does. Instead it sends `Authorization: Bearer <jwt>`, where the
JWT is the OpenID Connect identity token Apps Script gives it for the signed-in
user (`ScriptApp.getIdentityToken()`). Google signs that token; its `aud` is the
OAuth client id of the add-on's Cloud project and its `email` is the user.

A token is accepted when all of these hold:
- it is RS256-signed by one of Google's published keys,
- `iss` is accounts.google.com, `iat`/`exp` are current (30 s clock skew),
- `aud` is listed in GOOGLE_ADDON_CLIENT_IDS (comma-separated; empty = this
  feature is off and identity tokens are not accepted at all),
- `email` is present and `email_verified` is true.
The request is then authenticated for exactly one mailbox: that email.

Telling the two kinds of bearer apart: device keys start with "omb_dk_"
(and admin tokens with "omb_admin_"); an identity token is a compact JWS, three
dot-separated base64url parts whose header begins "eyJ" ('{"' encoded).

Google's keys are cached in memory for the lifetime their Cache-Control header
gives (clamped to 5 min .. 24 h), fetched with a timeout in a worker thread so
the event loop never waits on the network, and refetched early (at most once a
minute) when a token names a key id we have not seen, which is how rotation
shows up. Tokens are never logged.
"""
import asyncio
import base64
import json
import logging
import re
import threading
import time
import urllib.request
from typing import Dict, List, Optional, Tuple

from google.auth import exceptions as google_exceptions
from google.auth import jwt as google_jwt

from agent.config import settings

logger = logging.getLogger(__name__)

CERTS_URL = "https://www.googleapis.com/oauth2/v1/certs"   # {kid: x509 PEM}, as google.oauth2.id_token uses
VALID_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
FETCH_TIMEOUT_SECONDS = 5
CLOCK_SKEW_SECONDS = 30
MIN_CACHE_SECONDS = 5 * 60
MAX_CACHE_SECONDS = 24 * 60 * 60
DEFAULT_CACHE_SECONDS = 60 * 60
UNKNOWN_KID_REFETCH_SECONDS = 60
MAX_TOKEN_LENGTH = 8192


class IdentityError(Exception):
    """`reason` is short and safe to return to the caller."""

    def __init__(self, reason: str, status: int = 401):
        super().__init__(reason)
        self.reason = reason
        self.status = status


def allowed_client_ids() -> List[str]:
    raw = settings.GOOGLE_ADDON_CLIENT_IDS or ""
    return [c.strip() for c in raw.split(",") if c.strip()]


def enabled() -> bool:
    return bool(allowed_client_ids())


def looks_like_identity_token(token: str) -> bool:
    return token.startswith("eyJ") and token.count(".") == 2


# ---------------------------------------------------------------------------
# Google's signing keys
# ---------------------------------------------------------------------------

def _max_age(cache_control: str) -> int:
    match = re.search(r"max-age=(\d+)", cache_control or "")
    seconds = int(match.group(1)) if match else DEFAULT_CACHE_SECONDS
    return max(MIN_CACHE_SECONDS, min(MAX_CACHE_SECONDS, seconds))


def _fetch_certs() -> Tuple[Dict[str, str], int]:
    """Blocking. Returns ({kid: pem}, seconds to cache). Tests replace this."""
    req = urllib.request.Request(CERTS_URL, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SECONDS) as resp:
        certs = json.loads(resp.read().decode("utf-8"))
        max_age = _max_age(resp.headers.get("Cache-Control", ""))
    if not isinstance(certs, dict) or not certs:
        raise ValueError("unexpected certificate document")
    return certs, max_age


class _KeyCache:
    def __init__(self):
        self._lock = threading.Lock()
        self._certs: Dict[str, str] = {}
        self._expires_at = 0.0
        self._last_fetch = 0.0

    def fresh(self, kid: Optional[str]) -> Optional[Dict[str, str]]:
        """The cached keys if they can be used without a fetch, else None."""
        if self._certs and time.time() < self._expires_at and (kid is None or kid in self._certs):
            return self._certs
        return None

    def refresh(self, kid: Optional[str]) -> Dict[str, str]:
        """Blocking; run it in a worker thread. Fetches only if still needed."""
        with self._lock:
            now = time.time()
            expired = not self._certs or now >= self._expires_at
            unknown_kid = kid is not None and kid not in self._certs
            may_refetch = now - self._last_fetch >= UNKNOWN_KID_REFETCH_SECONDS
            if expired or (unknown_kid and may_refetch):
                self._last_fetch = now
                try:
                    certs, max_age = _fetch_certs()
                    self._certs, self._expires_at = certs, now + max_age
                except Exception as e:
                    # Keep using keys we already have; Google retires keys slowly.
                    logger.warning("Could not fetch Google signing keys: %s", type(e).__name__)
                    if not self._certs:
                        raise IdentityError("Could not check the sign-in token right now", status=503)
                    self._expires_at = now + MIN_CACHE_SECONDS
            return self._certs

    def clear(self):
        with self._lock:
            self._certs, self._expires_at, self._last_fetch = {}, 0.0, 0.0


key_cache = _KeyCache()


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

def _header(token: str) -> dict:
    part = token.split(".", 1)[0]
    try:
        header = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        raise IdentityError("Malformed sign-in token")
    if not isinstance(header, dict):
        raise IdentityError("Malformed sign-in token")
    return header


def _check_claims(token: str, certs: Dict[str, str], audiences: List[str]) -> str:
    try:
        payload = google_jwt.decode(token, certs=certs, verify=True, audience=None,
                                    clock_skew_in_seconds=CLOCK_SKEW_SECONDS)
    except (google_exceptions.GoogleAuthError, ValueError, TypeError) as e:
        text = str(e).lower()
        if "expired" in text:
            raise IdentityError("Sign-in token expired")
        if "too early" in text:
            raise IdentityError("Sign-in token not yet valid")
        raise IdentityError("Sign-in token could not be verified")

    if not isinstance(payload, dict):
        raise IdentityError("Malformed sign-in token")
    if payload.get("iss") not in VALID_ISSUERS:
        raise IdentityError("Sign-in token has the wrong issuer")
    if payload.get("aud") not in audiences:
        # The client id is not a secret, and naming it is what the operator needs.
        logger.warning("Rejected a Google identity token for audience %r; it is not in GOOGLE_ADDON_CLIENT_IDS",
                       payload.get("aud"))
        raise IdentityError("Sign-in token is not for this server")
    email = payload.get("email")
    if not isinstance(email, str) or "@" not in email:
        raise IdentityError("Sign-in token has no email address")
    if payload.get("email_verified") not in (True, "true"):
        raise IdentityError("Sign-in email is not verified")
    return email.strip().lower()


async def verify(token: str) -> str:
    """The verified mailbox (lowercased email) for this identity token, or
    IdentityError. The caller has already checked that the feature is enabled."""
    audiences = allowed_client_ids()
    if not audiences:
        raise IdentityError("Sign-in tokens are not accepted by this server")
    if len(token) > MAX_TOKEN_LENGTH:
        raise IdentityError("Malformed sign-in token")
    header = _header(token)
    if header.get("alg") != "RS256":
        raise IdentityError("Sign-in token could not be verified")
    kid = header.get("kid") if isinstance(header.get("kid"), str) else None

    certs = key_cache.fresh(kid)
    if certs is None:
        certs = await asyncio.to_thread(key_cache.refresh, kid)
    # Signature checking is a single RSA verify: cheap enough for the event loop.
    return _check_claims(token, certs, audiences)
