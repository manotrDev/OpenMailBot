"""
agent_backend/providers.py
=======================================================================
Google + Zoho OAuth config and token helpers, shared by agent_backend/main.py
(connect / callback routes) and agent/connectors.py (the chat agent's Gmail
and Zoho tools). Tokens live in agent_backend/database/oauth_tokens.db.
=======================================================================
"""

import os
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow

from agent_backend.database import db

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_BACKEND_DIR, ".env"))
load_dotenv(os.path.join(os.path.dirname(_BACKEND_DIR), ".env"))

HTTP_TIMEOUT = 15


# ============================================================
# GOOGLE
# ============================================================
# ----- MnaotrDEV -------------------------
CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
GOOGLE_CLIENT_ID = CLIENT_ID
GOOGLE_CLIENT_SECRET =CLIENT_SECRET

# "https://0hweh9ls.pagekite.me/auth/google/callback"
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI")
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/contacts.readonly",
]




def create_google_flow(code_verifier=None, autogenerate_code_verifier=True) -> Flow:
    return Flow.from_client_config(
        {
            "web": {
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": GOOGLE_TOKEN_URI,
                "redirect_uris": [GOOGLE_REDIRECT_URI],
            }
        },
        scopes=GOOGLE_SCOPES,
        redirect_uri=GOOGLE_REDIRECT_URI,
        code_verifier=code_verifier,
        autogenerate_code_verifier=autogenerate_code_verifier,
    )


def get_valid_google_credentials(email: str) -> Credentials:
    """Usable Credentials for `email`, refreshing + persisting if expired."""
    account = db.get_account_by_email(email)
    if not account:
        raise ValueError(f"No connected Gmail account found for '{email}'")

    creds = Credentials(
        token=account["access_token"],
        refresh_token=account["refresh_token"],
        token_uri=GOOGLE_TOKEN_URI,
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        scopes=GOOGLE_SCOPES,
    )
    if account["token_expiry"]:
        # google-auth compares expiry as naive UTC
        creds.expiry = datetime.fromisoformat(account["token_expiry"]).replace(tzinfo=None)

    if creds.expired:
        creds.refresh(GoogleAuthRequest())
        db.update_tokens(email, creds.token, creds.expiry.isoformat())

    return creds


# ============================================================
# ZOHO
# ============================================================

ZOHO_CLIENT_ID = os.getenv("ZOHO_CLIENT_ID", "")
ZOHO_CLIENT_SECRET = os.getenv("ZOHO_CLIENT_SECRET", "")
ZOHO_REDIRECT_URI = os.getenv("ZOHO_REDIRECT_URI")
ZOHO_ACCOUNTS_BASE_URL = os.getenv("ZOHO_ACCOUNTS_BASE_URL", "https://accounts.zoho.com")
ZOHO_MAIL_API_BASE = os.getenv("ZOHO_MAIL_API_BASE", "https://mail.zoho.com/api")
# folders.READ is needed by the agent's folder-aware tools.
ZOHO_SCOPES ="ZohoMail.accounts.READ,ZohoMail.messages.ALL,ZohoMail.folders.READ,ZohoCalendar.calendar.READ,ZohoCalendar.event.CREATE"


def zoho_headers(access_token: str) -> dict:
    return {
        "Authorization": f"Zoho-oauthtoken {access_token}",
        "Content-Type": "application/json",
    }


def get_valid_zoho_access_token(email: str) -> tuple[str, str]:
    """(access_token, zoho account_id) for `email`, refreshing + persisting if expired."""
    account = db.get_zoho_account_by_email(email)
    if not account:
        raise ValueError(f"No connected Zoho account found for '{email}'")

    expiry = datetime.fromisoformat(account["token_expiry"])
    now = datetime.now(timezone.utc)

    # Refresh a little early (60s buffer) to avoid racing an in-flight request.
    if expiry <= now + timedelta(seconds=60):
        resp = requests.post(
            f"{ZOHO_ACCOUNTS_BASE_URL}/oauth/v2/token",
            data={
                "grant_type": "refresh_token",
                "client_id": ZOHO_CLIENT_ID,
                "client_secret": ZOHO_CLIENT_SECRET,
                "refresh_token": account["refresh_token"],
            },
            timeout=HTTP_TIMEOUT,
        )
        data = resp.json()
        if "access_token" not in data:
            raise RuntimeError(f"Zoho token refresh failed: {data}")

        new_expiry = (now + timedelta(seconds=int(data.get("expires_in", 3600)))).isoformat()
        db.update_zoho_tokens(email, data["access_token"], new_expiry)
        return data["access_token"], account["account_id"]

    return account["access_token"], account["account_id"]
