"""
Signed sign-in tokens for the agent backend.

The session cookie only works when the UI and this server share a site. When
the UI is hosted elsewhere (agent.openmailbot.com acting as the front door to
someone's self-hosted server) browsers do not send or store that cookie, so
the UI sends "Authorization: Bearer <token>" instead.

Tokens are stateless and signed with the session secret: changing
SESSION_SECRET signs everyone out. There is no per-token revocation yet.
"""
import secrets
import threading
import time
from typing import Dict, Optional

from itsdangerous import BadSignature, URLSafeTimedSerializer

TOKEN_MAX_AGE_SECONDS = 7 * 24 * 3600   # same lifetime as the session cookie
TICKET_MAX_AGE_SECONDS = 60


class TokenAuth:
    def __init__(self, secret: str):
        self._tokens = URLSafeTimedSerializer(secret, salt="omb-api-token")
        self._tickets = URLSafeTimedSerializer(secret, salt="omb-oauth-ticket")
        self._used_tickets: Dict[str, float] = {}   # ticket -> expiry
        self._lock = threading.Lock()

    # -- API tokens ---------------------------------------------------------

    def issue_token(self, user_id: int) -> str:
        return self._tokens.dumps({"uid": user_id})

    def user_id_from_header(self, authorization: Optional[str]) -> Optional[int]:
        """User id from an "Authorization: Bearer ..." header, or None."""
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        try:
            data = self._tokens.loads(token.strip(), max_age=TOKEN_MAX_AGE_SECONDS)
        except BadSignature:   # also covers expired tokens
            return None
        return data.get("uid") if isinstance(data, dict) else None

    # -- one-time tickets ---------------------------------------------------
    # Starting Google/Zoho OAuth is a full-page navigation to this server, which
    # cannot carry an Authorization header. The UI trades its token for a
    # ticket that is valid for one navigation within a minute.

    def issue_ticket(self, user_id: int) -> str:
        return self._tickets.dumps({"uid": user_id, "n": secrets.token_urlsafe(8)})

    def redeem_ticket(self, ticket: Optional[str]) -> Optional[int]:
        if not ticket:
            return None
        try:
            data = self._tickets.loads(ticket, max_age=TICKET_MAX_AGE_SECONDS)
        except BadSignature:
            return None
        now = time.time()
        with self._lock:
            for used, expiry in list(self._used_tickets.items()):
                if expiry < now:
                    del self._used_tickets[used]
            if ticket in self._used_tickets:
                return None
            self._used_tickets[ticket] = now + TICKET_MAX_AGE_SECONDS
        return data.get("uid") if isinstance(data, dict) else None
