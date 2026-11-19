"""
agent_backend/main.py
=======================================================================
Single FastAPI entrypoint for the OpenMailBot agent UI (agent_ui/), port 9003.

Login (session cookie)
    POST /api/auth/register     {"username", "password"}
    POST /api/auth/login        {"username", "password"}
    POST /api/auth/logout
    GET  /api/auth/me

Connected mailboxes (user mapping + credential mapping, see database/db.py)
    GET    /api/accounts
    POST   /api/accounts/imap   {"email", "app_password", "imap_host", "imap_port"}
    DELETE /api/accounts/{account_id}
    GET    /api/accounts/{account_id}/contacts?source=mail|contacts&limit=200

OAuth 2 (from oauth_test/main.py + oauth_test/zoho_main.py; the logged-in
user is read from the session so the mailbox gets mapped to them)
    GET /auth/google  -> GET /auth/google/callback
    GET /auth/zoho    -> GET /auth/zoho/callback

Chat (agent from agent/chatagent.py)
    POST /chat                  {"account_id": 1 | "all", "query": "show my unread emails"}
    GET  /health

Everything else is served from agent_ui/ (/, /login/, /accounts/).

Run from the project root:
    python -m agent_backend.main
=======================================================================
"""

import os
import sys

from dotenv import load_dotenv

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_BACKEND_DIR)

# Load env before importing anything that reads it at import time
# (backend/services/imap_database.py needs IMAP_ENCRYPTION_SALT).
load_dotenv(os.path.join(_BACKEND_DIR, ".env"))
load_dotenv(os.path.join(_PROJECT_ROOT, ".env"))

# See the note in oauth_test/main.py: Google may return more scopes than
# requested when include_granted_scopes is on; don't treat that as fatal.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import html as html_lib
import imaplib
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
from typing import Any, Dict, Optional, Union
from urllib.parse import urlencode

import requests
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from googleapiclient.discovery import build
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

from agent_backend.database import db
from agent_backend.tokens import TokenAuth
from agent_backend.database.short_term_memory import add_pair, clear as clear_memory, get_context_block, get_pairs as get_memory_pairs
from agent_backend.providers import (
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    HTTP_TIMEOUT,
    ZOHO_ACCOUNTS_BASE_URL,
    ZOHO_CLIENT_ID,
    ZOHO_CLIENT_SECRET,
    ZOHO_MAIL_API_BASE,
    ZOHO_REDIRECT_URI,
    ZOHO_SCOPES,
    create_google_flow,
    get_valid_google_credentials,
    get_valid_zoho_access_token,
    zoho_headers,
)
from agent.chatagent import (
    AGENT_MODEL,
    AGENT_PROVIDER,
    build_agent,
    describe_accounts,
    graph_result_to_response,
)
from agent.connectors import ALL_ACCOUNTS, GmailConnector, ZohoConnector, use_accounts
from agent import contacts_store
from agent.original_render import render_email_page, render_mime_message, extract_mime_attachments
from agent.tool import _fetch_message_by_id
from agent.imap_utils import trash_message as imap_trash_message
from agent.mail_utils import clean_email_body, decode_header_value, get_email_body
from agent_backend.database.user_emails_db import delete_cached_email
from contextlib import contextmanager
from langchain_core.messages import HumanMessage, RemoveMessage
from langgraph.types import Command

_graphs: Dict[str, Any] = {}
from backend.services.imap_database import IMAPDatabaseManager
from langchain_core.callbacks import BaseCallbackHandler


class _TimingCallback(BaseCallbackHandler):
    """Tracks cumulative LLM time across all LLM calls within one graph.invoke."""

    def __init__(self):
        super().__init__()
        self._llm_start: float | None = None
        self.llm_total: float = 0.0
        self.llm_calls: int = 0

    def on_llm_start(self, *args, **kwargs):
        self._llm_start = time.perf_counter()

    def on_llm_end(self, *args, **kwargs):
        if self._llm_start is not None:
            elapsed = time.perf_counter() - self._llm_start
            self.llm_total += elapsed
            self.llm_calls += 1
            logger.info("[TIMING] LLM call #%d: %.2fs", self.llm_calls, elapsed)
            self._llm_start = None

    def on_llm_error(self, *args, **kwargs):
        self._llm_start = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("agent_backend")
# All child loggers (fetch_email.cache, etc.) now flow to the same console output
logging.getLogger("fetch_email.cache").setLevel(logging.INFO)
logger.info("Agent LLM: provider=%s model=%s", AGENT_PROVIDER, AGENT_MODEL)

db.init_db()
_imap_db = IMAPDatabaseManager(db.IMAP_DB_PATH)


# ============================================================
# APP + SESSION
# ============================================================

app = FastAPI(title="OpenMailBot Agent Backend")

_session_secret = os.getenv("SESSION_SECRET")
if not _session_secret:
    logger.warning("SESSION_SECRET not set - using a random one, logins reset on restart.")
    _session_secret = secrets.token_urlsafe(48)

# Where the static UI is hosted (Cloudflare Pages). Set FRONTEND_URL="" in .env to
# run everything from this server on http://localhost:9003 instead.
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://agent.openmailbot.com").rstrip("/")

app.add_middleware(
    SessionMiddleware,
    secret_key=_session_secret,
    same_site="lax",  # lax so the cookie survives the OAuth provider's redirect back
    https_only=bool(FRONTEND_URL),  # Secure cookie when served over https
    max_age=7 * 24 * 3600,
)

# Added after SessionMiddleware so CORS is the outermost layer.
if FRONTEND_URL:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[FRONTEND_URL],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


_token_auth = TokenAuth(_session_secret)


def current_user(request: Request) -> dict:
    # A bearer token (UI hosted on another site) or the session cookie
    # (UI served from this server / same site).
    user_id = (
        _token_auth.user_id_from_header(request.headers.get("authorization"))
        or request.session.get("uid")
    )
    user = db.get_user_by_id(user_id) if user_id else None
    if not user:
        raise HTTPException(status_code=401, detail="Not logged in")
    return user


def _accounts_redirect(**params) -> RedirectResponse:
    return RedirectResponse(f"{FRONTEND_URL}/accounts/?{urlencode(params)}", status_code=303)


# ============================================================
# LOGIN
# ============================================================

class LoginRequest(BaseModel):
    username: str
    password: str


@app.post("/api/auth/register")
def register(payload: LoginRequest, request: Request):
    username = payload.username.strip()
    if len(username) < 3:
        raise HTTPException(status_code=400, detail="Username must be at least 3 characters")
    if len(payload.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")

    try:
        user = db.create_user(username, payload.password)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    request.session.clear()
    request.session["uid"] = user["id"]
    return {"user": user, "token": _token_auth.issue_token(user["id"])}


@app.post("/api/auth/login")
def login(payload: LoginRequest, request: Request):
    user = db.authenticate_user(payload.username.strip(), payload.password)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid username or password")

    request.session.clear()
    request.session["uid"] = user["id"]
    return {"user": user, "token": _token_auth.issue_token(user["id"])}


@app.post("/api/auth/logout")
def logout(request: Request):
    request.session.clear()
    return {"success": True}


@app.get("/api/auth/me")
def me(user: dict = Depends(current_user)):
    return {"user": user}


@app.post("/api/auth/ticket")
def auth_ticket(user: dict = Depends(current_user)):
    """One-time ticket so a token-authenticated UI can start /auth/google or
    /auth/zoho, which are page navigations and cannot send the token."""
    return {"ticket": _token_auth.issue_ticket(user["id"])}


def _adopt_ticket(request: Request) -> None:
    """Sign the browser in to this server's own session from a ?ticket=."""
    user_id = _token_auth.redeem_ticket(request.query_params.get("ticket"))
    if user_id:
        request.session.clear()
        request.session["uid"] = user_id


# ============================================================
# CONNECTED ACCOUNTS
# ============================================================

@app.get("/api/accounts")
def list_accounts(user: dict = Depends(current_user)):
    return {"accounts": db.list_user_accounts(user["id"])}


class ImapAccountRequest(BaseModel):
    email: str
    app_password: str
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993


def _check_imap_login(payload: ImapAccountRequest) -> None:
    mail = imaplib.IMAP4_SSL(payload.imap_host, payload.imap_port, timeout=15)
    try:
        mail.login(payload.email, payload.app_password)
    finally:
        try:
            mail.logout()
        except Exception:
            pass


@app.post("/api/accounts/imap")
async def add_imap_account(
    payload: ImapAccountRequest,
    background_tasks: BackgroundTasks,
    user: dict = Depends(current_user),
):
    payload.email = payload.email.strip().lower()
    payload.imap_host = payload.imap_host.strip()
    if not payload.email or not payload.app_password:
        raise HTTPException(status_code=400, detail="Email and app password are required")

    try:
        await run_in_threadpool(_check_imap_login, payload)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"IMAP login failed: {e}")

    # Keyed by email: that's the user_id agent/tool.py resolves credentials with.
    saved = _imap_db.add_or_update_user(
        user_id=payload.email,
        email=payload.email,
        app_password=payload.app_password,
        imap_host=payload.imap_host,
        imap_port=payload.imap_port,
    )
    if not saved:
        raise HTTPException(status_code=500, detail="Could not save IMAP credentials")

    linked = db.link_account(user["id"], payload.email, "imap")
    background_tasks.add_task(_sync_contacts_for_account, user["id"], payload.email, "imap")
    return {"account": linked}


import json as _json


# ============================================================
# USER PREFERENCES
# ============================================================

class UserPreferencesRequest(BaseModel):
    display_name: str = ""
    special_requests: str = ""
    imported_emails: list = []
    signature: str = ""


@app.get("/api/preferences")
def get_preferences(user: dict = Depends(current_user)):
    prefs = db.get_user_preferences(user["id"])
    if prefs is None:
        return {"display_name": "", "special_requests": "", "imported_emails": [], "signature": ""}
    try:
        imported = _json.loads(prefs.get("imported_emails") or "[]")
    except (ValueError, TypeError):
        imported = []
    return {
        "display_name": prefs.get("display_name", ""),
        "special_requests": prefs.get("special_requests", ""),
        "imported_emails": imported,
        "signature": prefs.get("signature", ""),
    }


@app.put("/api/preferences")
def save_preferences(payload: UserPreferencesRequest, user: dict = Depends(current_user)):
    emails = [e.strip().lower() for e in (payload.imported_emails or []) if isinstance(e, str) and "@" in e]
    db.set_user_preferences(
        user_id=user["id"],
        display_name=payload.display_name.strip(),
        special_requests=payload.special_requests.strip(),
        imported_emails_json=_json.dumps(emails),
        signature=payload.signature.strip(),
    )
    return {"success": True, "imported_emails": emails}


@app.get("/api/reminders")
def list_reminders(user: dict = Depends(current_user)):
    """Return upcoming (non-overdue) reminders. Overdue ones are deleted on fetch."""
    return {"reminders": db.get_live_reminders(user["id"])}


@app.get("/api/memory")
def get_memory(user: dict = Depends(current_user)):
    """Return the last up-to-5 conversation pairs for the logged-in user."""
    return {"pairs": get_memory_pairs(user["id"])}


@app.delete("/api/accounts/{account_id}")
def remove_account(account_id: int, user: dict = Depends(current_user)):
    removed = db.unlink_account(user["id"], account_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Account not found")

    # Drop OAuth tokens nobody maps anymore. IMAP rows are left alone because
    # backend/main.py's background sync reads the same imap_users table.
    if removed["orphaned"] and removed["provider"] in ("google", "zoho"):
        db.delete_oauth_tokens(removed["provider"], removed["email"])

    return {"success": True}


# ============================================================
# GOOGLE OAUTH (from oauth_test/main.py; helpers in providers.py)
# ============================================================

@app.get("/auth/google")
def google_login(request: Request):
    _adopt_ticket(request)
    if not request.session.get("uid"):
        return RedirectResponse(f"{FRONTEND_URL}/login/", status_code=303)
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return _accounts_redirect(error="Google OAuth is not configured on the server (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET).")

    flow = create_google_flow()
    authorization_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )

    request.session["oauth_state"] = state
    request.session["code_verifier"] = flow.code_verifier
    return RedirectResponse(authorization_url)


@app.get("/auth/google/callback")
def google_callback(request: Request, background_tasks: BackgroundTasks):
    user_id = request.session.get("uid")
    if not user_id:
        return RedirectResponse(f"{FRONTEND_URL}/login/", status_code=303)

    saved_state = request.session.pop("oauth_state", None)
    code_verifier = request.session.pop("code_verifier", None)

    if request.query_params.get("error"):
        return _accounts_redirect(error=f"Google sign-in was cancelled ({request.query_params['error']}).")
    if not saved_state or saved_state != request.query_params.get("state"):
        return _accounts_redirect(error="Invalid OAuth state. Please try again.")
    if not code_verifier:
        return _accounts_redirect(error="Missing OAuth code verifier. Please try again.")

    try:
        flow = create_google_flow(code_verifier=code_verifier, autogenerate_code_verifier=False)
        flow.fetch_token(authorization_response=str(request.url))
        credentials = flow.credentials

        gmail = build("gmail", "v1", credentials=credentials)
        profile = gmail.users().getProfile(userId="me").execute()
    except Exception as e:
        logger.exception("Google OAuth callback failed")
        return _accounts_redirect(error=f"Google sign-in failed: {e}")

    user_email = profile["emailAddress"].lower()
    existing = db.get_account_by_email(user_email)

    # Google only sends a refresh_token on the first consent for a given app+user;
    # keep the old one if this flow didn't return a new one.
    refresh_token = credentials.refresh_token or (existing["refresh_token"] if existing else None)
    if not refresh_token:
        return _accounts_redirect(
            error="No refresh token received. Remove the app under Google Account > Security > "
                  "Third-party access, then reconnect."
        )

    db.upsert_account(
        email=user_email,
        refresh_token=refresh_token,
        access_token=credentials.token,
        token_expiry=credentials.expiry.isoformat() if credentials.expiry else "",
        history_id=profile.get("historyId"),
        connected_at=existing["connected_at"] if existing else datetime.now(timezone.utc).isoformat(),
    )
    db.link_account(user_id, user_email, "google")
    background_tasks.add_task(_sync_contacts_for_account, user_id, user_email, "google")

    return _accounts_redirect(connected="google", email=user_email)


# ============================================================
# ZOHO OAUTH (from oauth_test/zoho_main.py; helpers in providers.py)
# ============================================================

@app.get("/auth/zoho")
def zoho_login(request: Request):
    _adopt_ticket(request)
    if not request.session.get("uid"):
        return RedirectResponse(f"{FRONTEND_URL}/login/", status_code=303)
    if not ZOHO_CLIENT_ID or not ZOHO_CLIENT_SECRET:
        return _accounts_redirect(error="Zoho OAuth is not configured on the server (ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET).")

    state = secrets.token_urlsafe(24)
    request.session["zoho_oauth_state"] = state

    params = {
        "scope": ZOHO_SCOPES,
        "client_id": ZOHO_CLIENT_ID,
        "response_type": "code",
        "access_type": "offline",
        "redirect_uri": ZOHO_REDIRECT_URI,
        "prompt": "consent",
        "state": state,
    }
    return RedirectResponse(f"{ZOHO_ACCOUNTS_BASE_URL}/oauth/v2/auth?{urlencode(params)}")


@app.get("/auth/zoho/callback")
def zoho_callback(request: Request, background_tasks: BackgroundTasks):
    user_id = request.session.get("uid")
    if not user_id:
        return RedirectResponse(f"{FRONTEND_URL}/login/", status_code=303)

    saved_state = request.session.pop("zoho_oauth_state", None)

    if request.query_params.get("error"):
        return _accounts_redirect(error=f"Zoho sign-in was cancelled ({request.query_params['error']}).")
    if not saved_state or saved_state != request.query_params.get("state"):
        return _accounts_redirect(error="Invalid OAuth state. Please try again.")

    code = request.query_params.get("code")
    if not code:
        return _accounts_redirect(error="Missing authorization code from Zoho.")

    try:
        token_data = requests.post(
            f"{ZOHO_ACCOUNTS_BASE_URL}/oauth/v2/token",
            data={
                "grant_type": "authorization_code",
                "client_id": ZOHO_CLIENT_ID,
                "client_secret": ZOHO_CLIENT_SECRET,
                "redirect_uri": ZOHO_REDIRECT_URI,
                "code": code,
            },
            timeout=HTTP_TIMEOUT,
        ).json()

        if "access_token" not in token_data:
            return _accounts_redirect(error=f"Zoho token exchange failed: {token_data}")

        access_token = token_data["access_token"]

        # Every Zoho Mail API call needs Zoho's own accountId, not the email.
        accounts_list = requests.get(
            f"{ZOHO_MAIL_API_BASE}/accounts",
            headers=zoho_headers(access_token),
            timeout=HTTP_TIMEOUT,
        ).json().get("data", [])
    except Exception as e:
        logger.exception("Zoho OAuth callback failed")
        return _accounts_redirect(error=f"Zoho sign-in failed: {e}")

    if not accounts_list:
        return _accounts_redirect(error="Could not fetch Zoho account info after connecting.")

    primary_account = accounts_list[0]

    # Prefer a confirmed custom-domain alias over the native zoho.com address.
    # The /accounts response returns an emailAddress array: [{mailId, isPrimary,
    # isAlias, isConfirmed}, ...]. We pick the first non-zoho.com confirmed entry.
    _email_entries = primary_account.get("emailAddress") or []
    _custom_domain_email = None
    if isinstance(_email_entries, list):
        for _e in _email_entries:
            _mid = (_e.get("mailId") or "").strip().lower()
            if _mid and _mid.split("@")[-1] not in ("zoho.com", "zohocorp.com") and _e.get("isConfirmed", True):
                _custom_domain_email = _mid
                break

    user_email = _custom_domain_email or (
        primary_account.get("primaryEmailAddress")
        or primary_account.get("mailboxAddress")
        or ""
    ).lower()

    existing = db.get_zoho_account_by_email(user_email)

    # Zoho only sends a refresh_token on the first consent for this app+user.
    refresh_token = token_data.get("refresh_token") or (existing["refresh_token"] if existing else None)
    if not refresh_token:
        return _accounts_redirect(
            error="No refresh token received. Remove this app under Zoho Account > Security > "
                  "Connected Apps, then reconnect."
        )

    expires_in = int(token_data.get("expires_in", 3600))
    db.upsert_zoho_account(
        email=user_email,
        account_id=str(primary_account.get("accountId")),
        refresh_token=refresh_token,
        access_token=access_token,
        token_expiry=(datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat(),
        api_domain=token_data.get("api_domain", ZOHO_MAIL_API_BASE),
        connected_at=existing["connected_at"] if existing else datetime.now(timezone.utc).isoformat(),
    )
    db.link_account(user_id, user_email, "zoho")
    background_tasks.add_task(_sync_contacts_for_account, user_id, user_email, "zoho")

    return _accounts_redirect(connected="zoho", email=user_email)


# ============================================================
# CONTACTS
# ============================================================
# GET /api/accounts/{account_id}/contacts?source=mail|contacts&limit=200
#   source=mail      people from the latest `limit` Inbox + Sent emails.
#                    Works with the scopes the app already requests.
#   source=contacts  the provider's address book (Google People API /
#                    Zoho Contacts). Needs extra OAuth scopes in
#                    providers.py + reconnecting the account.

ZOHO_CONTACTS_API = os.getenv("ZOHO_CONTACTS_API", "https://contacts.zoho.com/api/v1/accounts/self/contacts")


def _collect_addresses(header_values: list, own_email: str) -> list:
    """Unique people from raw From/To/Cc values, most frequent first."""
    contacts = {}
    for name, addr in getaddresses([html_lib.unescape(v) for v in header_values if v]):
        addr = addr.strip().lower()
        if "@" not in addr or addr == own_email.lower():
            continue
        entry = contacts.setdefault(addr, {"name": "", "email": addr, "count": 0})
        entry["count"] += 1
        if name and not entry["name"]:
            entry["name"] = name.strip().strip('"')
    return sorted(contacts.values(), key=lambda c: -c["count"])


def _google_contacts_from_mail(email_addr: str, limit: int) -> list:
    gmail = GmailConnector(email_addr)
    service = gmail.service
    headers = []

    def collect(request_id, response, exception):
        if exception is None:
            headers.extend(h["value"] for h in response.get("payload", {}).get("headers", []))

    for label in ("INBOX", "SENT"):
        ids = gmail._list_ids("", label, limit)
        # Batched metadata fetch: one HTTP call per 50 messages instead of one each.
        for i in range(0, len(ids), 50):
            batch = service.new_batch_http_request(callback=collect)
            for mid in ids[i:i + 50]:
                batch.add(service.users().messages().get(
                    userId="me", id=mid, format="metadata", metadataHeaders=["From", "To", "Cc"]
                ))
            batch.execute()

    return _collect_addresses(headers, email_addr)


def _google_address_book(email_addr: str) -> list:
    creds = get_valid_google_credentials(email_addr)
    auth = {"Authorization": f"Bearer {creds.token}"}
    people = []

    sources = (
        ("https://people.googleapis.com/v1/people/me/connections", "personFields", "connections"),
        ("https://people.googleapis.com/v1/otherContacts", "readMask", "otherContacts"),
    )
    for url, fields_param, key in sources:
        page_token = None
        while True:
            params = {fields_param: "names,emailAddresses,phoneNumbers", "pageSize": 1000}
            if page_token:
                params["pageToken"] = page_token
            resp = requests.get(url, headers=auth, params=params, timeout=HTTP_TIMEOUT)
            data = resp.json()
            if resp.status_code >= 400:
                raise HTTPException(resp.status_code, f"Google People API: {data.get('error', {}).get('message', data)}")

            for person in data.get(key, []):
                people.append({
                    "name": (person.get("names") or [{}])[0].get("displayName", ""),
                    "emails": [e["value"] for e in person.get("emailAddresses", [])],
                    "phones": [p["value"] for p in person.get("phoneNumbers", [])],
                    "source": key,
                })

            page_token = data.get("nextPageToken")
            if not page_token:
                break
    return people


def _zoho_contacts_from_mail(email_addr: str, limit: int) -> list:
    zoho = ZohoConnector(email_addr)
    headers = []
    for folder in ("Inbox", "Sent"):
        for f in zoho._target_folders(folder):
            for n, m in enumerate(zoho._iter_messages(f, max_scan=limit)):
                if n >= limit:
                    break
                sender = html_lib.unescape(m.get("fromAddress") or "")
                if sender and "<" not in sender and m.get("sender"):
                    sender = '"{}" <{}>'.format(m["sender"], sender)
                headers += [sender, m.get("toAddress") or "", m.get("ccAddress") or ""]
    return _collect_addresses(headers, email_addr)


def _zoho_address_book(email_addr: str):
    token, _ = get_valid_zoho_access_token(email_addr)
    resp = requests.get(ZOHO_CONTACTS_API, headers={"Authorization": f"Zoho-oauthtoken {token}"}, timeout=HTTP_TIMEOUT)
    try:
        data = resp.json()
    except ValueError:
        data = {"raw": resp.text}
    if resp.status_code >= 400:
        raise HTTPException(resp.status_code, f"Zoho Contacts API: {data}")
    # Returned as-is: check the shape against Zoho's docs before parsing it.
    return data


@app.get("/api/accounts/{account_id}/contacts")
async def account_contacts(
    account_id: int,
    source: str = "mail",
    limit: int = 200,
    user: dict = Depends(current_user),
):
    account = db.get_user_account(user["id"], account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    if source not in ("mail", "contacts"):
        raise HTTPException(status_code=400, detail="source must be 'mail' or 'contacts'")
    if account["provider"] == "imap":
        raise HTTPException(status_code=400, detail="IMAP accounts have no contacts API; only Google and Zoho are supported")

    limit = max(1, min(limit, 1000))
    email_addr = account["email"]
    fetchers = {
        ("google", "mail"): lambda: _google_contacts_from_mail(email_addr, limit),
        ("google", "contacts"): lambda: _google_address_book(email_addr),
        ("zoho", "mail"): lambda: _zoho_contacts_from_mail(email_addr, limit),
        ("zoho", "contacts"): lambda: _zoho_address_book(email_addr),
    }

    try:
        contacts = await run_in_threadpool(fetchers[(account["provider"], source)])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"{account['provider']} contacts failed: {e}")

    return {
        "account": email_addr,
        "provider": account["provider"],
        "source": source,
        "count": len(contacts) if isinstance(contacts, list) else None,
        "contacts": contacts,
    }


# ============================================================
# CONTACT SYNC  (triggered after OAuth / IMAP connect)
# ============================================================

# Contacts are stored per mailbox under backend/data/{account_email}/contacts/
# through agent.contacts_store. CHROMA_DB_PATH now only names the old shared
# store, which the startup migration below copies from (and never changes).


@app.on_event("startup")
def _migrate_contacts_on_startup() -> None:
    import threading
    threading.Thread(target=contacts_store.migrate_shared_contacts_safely,
                     name="contacts-migration", daemon=True).start()


def _imap_contacts_from_mail(email_addr: str, limit: int = 1000) -> list:
    """Scan INBOX + Sent (last 90 days) and extract unique contacts via header-only fetch."""
    imap_data = _imap_db.get_user(email_addr)
    if not imap_data:
        return []

    since_date = (datetime.now() - timedelta(days=90)).strftime("%d-%b-%Y")
    raw_headers = []

    mail = imaplib.IMAP4_SSL(imap_data["imap_host"], imap_data["imap_port"], timeout=15)
    mail.login(email_addr, imap_data["app_password"])
    try:
        for folder in ("INBOX", "[Gmail]/Sent Mail", "Sent", "[Google Mail]/Sent Mail"):
            try:
                status, _ = mail.select(folder, readonly=True)
                if status != "OK":
                    continue
                status, data = mail.search(None, f"SINCE {since_date}")
                if status != "OK" or not data[0]:
                    continue
                ids = data[0].split()[-limit:]
                for msg_id in ids:
                    status, parts = mail.fetch(msg_id, "(BODY.PEEK[HEADER.FIELDS (FROM TO CC)])")
                    if status != "OK":
                        continue
                    for part in parts:
                        if isinstance(part, tuple):
                            import email as _eml
                            m = _eml.message_from_bytes(part[1])
                            for field in ("From", "To", "Cc"):
                                val = m.get(field, "")
                                if val:
                                    raw_headers.append(val)
            except Exception:
                pass
    finally:
        try:
            mail.logout()
        except Exception:
            pass

    return _collect_addresses(raw_headers, email_addr)


def _parse_zoho_address_book_contacts(data) -> list:
    """Normalize the raw Zoho Contacts API payload into [{email, name}] list."""
    if isinstance(data, dict):
        items = data.get("data") or data.get("contacts") or []
    elif isinstance(data, list):
        items = data
    else:
        return []

    contacts = []
    for item in (items if isinstance(items, list) else []):
        name = (
            item.get("fullName")
            or f"{item.get('firstName', '')} {item.get('lastName', '')}".strip()
            or ""
        )
        emails_field = item.get("emailAddresses") or item.get("emails") or []
        if isinstance(emails_field, list):
            for ea in emails_field:
                if isinstance(ea, dict):
                    addr = (ea.get("address") or ea.get("email") or "").strip().lower()
                elif isinstance(ea, str):
                    addr = ea.strip().lower()
                else:
                    addr = ""
                if addr and "@" in addr:
                    contacts.append({"email": addr, "name": name})
        elif isinstance(emails_field, str) and "@" in emails_field:
            contacts.append({"email": emails_field.strip().lower(), "name": name})
    return contacts


def _sync_contacts_for_account(user_id: int, account_email: str, provider: str) -> None:
    """
    Fetch contacts for one account and store new ones in SQLite + ChromaDB.
    Runs as a background task ÃÂ¢ÃÂÃÂ never raises, logs all errors.
    """
    try:
        logger.info("Contact sync start: user=%s account=%s provider=%s", user_id, account_email, provider)

        # ÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂ 1. Fetch raw contacts ÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂ
        if provider == "google":
            raw = _google_address_book(account_email)
            contacts = []
            for person in raw:
                name = person.get("name", "")
                for addr in person.get("emails", []):
                    contacts.append({"email": addr, "name": name})
        elif provider == "zoho":
            raw = _zoho_address_book(account_email)
            contacts = _parse_zoho_address_book_contacts(raw)
        elif provider == "imap":
            contacts = _imap_contacts_from_mail(account_email, limit=1000)
        else:
            return

        # ÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂ 2. Dedup ÃÂ¢ÃÂÃÂ SQLite ÃÂ¢ÃÂÃÂ ChromaDB (batch of 10) ÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂÃÂ¢ÃÂÃÂ
        batch_docs, batch_metas, batch_ids, batch_rows = [], [], [], []
        new_count = 0
        not_stored = 0
        seen = set()

        def _store_batch() -> None:
            # Record a contact as synced only once its vector is stored, so one
            # the embedding service could not handle is tried again next sync.
            nonlocal new_count, not_stored
            stored = set(contacts_store.embed_and_upsert(account_email, batch_docs, batch_metas, batch_ids))
            for row_id, (row_email, row_name) in zip(batch_ids, batch_rows):
                if row_id in stored:
                    db.insert_contact(user_id, account_email, row_email, row_name, provider)
                    new_count += 1
                else:
                    not_stored += 1

        for c in contacts[:1000]:
            email_val = (c.get("email") or "").strip().lower()
            name_val = (c.get("name") or "").strip()
            if not email_val or "@" not in email_val:
                continue

            if email_val in seen or not db.is_contact_new(user_id, account_email, email_val):
                continue
            seen.add(email_val)

            doc = f"{name_val} ---- {email_val}" if name_val else email_val
            chroma_id = f"u{user_id}_{account_email}_{email_val}"
            batch_docs.append(doc)
            batch_metas.append({
                "user_id": user_id,
                "account_email": account_email,
                "email": email_val,
                "name": name_val,
                "source": provider,
            })
            batch_ids.append(chroma_id)
            batch_rows.append((email_val, name_val))

            if len(batch_docs) >= 10:
                _store_batch()
                batch_docs, batch_metas, batch_ids, batch_rows = [], [], [], []

        if batch_docs:
            _store_batch()

        logger.info(
            "Contact sync done: user=%s account=%s provider=%s new=%d not_stored=%d",
            user_id, account_email, provider, new_count, not_stored,
        )
    except Exception:
        logger.exception("Contact sync failed: user=%s account=%s provider=%s", user_id, account_email, provider)


# ============================================================
# EMAIL ORIGINAL VIEW
# ============================================================

def _fetch_email_html(account: dict, folder: str, message_id: str) -> str:
    provider = account["provider"]
    email_addr = account["email"]

    if provider == "imap":
        imap_data = _imap_db.get_user(email_addr)
        if not imap_data:
            raise ValueError("IMAP credentials not found.")
        mail = imaplib.IMAP4_SSL(imap_data["imap_host"], imap_data["imap_port"], timeout=15)
        mail.login(email_addr, imap_data["app_password"])
        try:
            msg = _fetch_message_by_id(mail, folder, message_id)
        finally:
            try:
                mail.logout()
            except Exception:
                pass
        return render_mime_message(msg)

    elif provider == "google":
        connector = GmailConnector(email_addr)
        msg = connector.get_original(message_id)
        return render_mime_message(msg)

    elif provider == "zoho":
        connector = ZohoConnector(email_addr)
        fields = connector.get_original(message_id, folder)
        return render_email_page(fields)

    else:
        raise ValueError(f"Unknown provider: {provider}")


@app.get("/api/email/original")
async def email_original(
    account_id: int,
    folder: str,
    message_id: str,
    user: dict = Depends(current_user),
):
    account = db.get_user_account(user["id"], account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found.")
    try:
        html_page = await run_in_threadpool(_fetch_email_html, account, folder, message_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load email: {e}")
    return HTMLResponse(html_page)


def _fetch_email_attachments(account: dict, folder: str, message_id: str) -> list:
    provider = account["provider"]
    email_addr = account["email"]

    if provider == "imap":
        imap_data = _imap_db.get_user(email_addr)
        if not imap_data:
            raise ValueError("IMAP credentials not found.")
        mail = imaplib.IMAP4_SSL(imap_data["imap_host"], imap_data["imap_port"], timeout=15)
        mail.login(email_addr, imap_data["app_password"])
        try:
            msg = _fetch_message_by_id(mail, folder, message_id)
        finally:
            try:
                mail.logout()
            except Exception:
                pass
        return extract_mime_attachments(msg)

    elif provider == "google":
        connector = GmailConnector(email_addr)
        msg = connector.get_original(message_id)
        return extract_mime_attachments(msg)

    elif provider == "zoho":
        connector = ZohoConnector(email_addr)
        fields = connector.get_original(message_id, folder)
        return fields.get("attachments") or []

    else:
        raise ValueError(f"Unknown provider: {provider}")


@app.get("/api/email/attachments")
async def email_attachments(
    account_id: int,
    folder: str,
    message_id: str,
    user: dict = Depends(current_user),
):
    account = db.get_user_account(user["id"], account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found.")
    try:
        attachments = await run_in_threadpool(_fetch_email_attachments, account, folder, message_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load attachments: {e}")
    return {"attachments": attachments}


# ============================================================
# CHAT (agent from agent/chatagent.py)
# ============================================================

class EmailRef(BaseModel):
    """An email the user picked in the UI (from a fetch_email result card)."""
    account_id: int
    folder: str = "INBOX"
    message_id: str


class ChatRequest(BaseModel):
    account_id: Union[int, str]
    query: str = ""
    client_timezone: Optional[str] = None
    client_time: Optional[str] = None
    # Set when the user clicked Reply / Draft on an email card, or is asking
    # about one email ("ask"). The server loads the email and scopes the turn to it.
    email: Optional[EmailRef] = None
    action: Optional[str] = None  # "reply" | "draft" | "ask"


class DeleteEmailRequest(BaseModel):
    account_id: int
    folder: str = "INBOX"
    message_id: str


@contextmanager
def _imap_session(email_addr: str):
    imap_data = _imap_db.get_user(email_addr)
    if not imap_data:
        raise ValueError("IMAP credentials not found.")
    mail = imaplib.IMAP4_SSL(imap_data["imap_host"], imap_data["imap_port"], timeout=15)
    mail.login(email_addr, imap_data["app_password"])
    try:
        yield mail
    finally:
        try:
            mail.logout()
        except Exception:
            pass


_EMAIL_BODY_LIMIT = 8000


def _load_email_fields(account: dict, folder: str, message_id: str) -> dict:
    """from/to/cc/subject/date/body of one email, for scoping a chat turn to it."""
    provider = account["provider"]
    if provider == "zoho":
        fields = ZohoConnector(account["email"]).get_message(message_id, folder)
        return {**fields, "cc": fields.get("cc", "")}
    if provider == "google":
        msg = GmailConnector(account["email"]).get_original(message_id)
    else:
        with _imap_session(account["email"]) as mail:
            msg = _fetch_message_by_id(mail, folder, message_id)
    return {
        "from": decode_header_value(msg.get("From")),
        "to": decode_header_value(msg.get("To")),
        "cc": decode_header_value(msg.get("Cc")),
        "subject": decode_header_value(msg.get("Subject")),
        "date": msg.get("Date", ""),
        "body": clean_email_body(get_email_body(msg)),
    }


_ACTION_INSTRUCTIONS = {
    "reply": (
        "The user clicked REPLY on this email. Write the reply now and call send_email exactly once "
        "(it pauses for the user's approval, so don't preview it in chat first) with "
        'user_id="{mailbox}", to=the sender\'s address, subject="Re: <original subject>" '
        '(don\'t repeat "Re:"), reply_to_message_id="{message_id}", reply_to_folder="{folder}". '
        "Do not fetch the email again; it is included above in full."
    ),
    "draft": (
        "The user clicked DRAFT on this email. Write a reply and call draft_email exactly once "
        "(it pauses for the user's approval, so don't preview it in chat first) with "
        'user_id="{mailbox}", to=the sender\'s address, subject="Re: <original subject>" '
        '(don\'t repeat "Re:"), reply_to_message_id="{message_id}", reply_to_folder="{folder}". '
        "Do not fetch the email again; it is included above in full."
    ),
    "ask": "Answer the user's message about this email.",
}


def _scoped_query(account: dict, ref: EmailRef, action: str, user_text: str) -> str:
    fields = _load_email_fields(account, ref.folder, ref.message_id)
    body = (fields.get("body") or "").strip()
    if len(body) > _EMAIL_BODY_LIMIT:
        body = body[:_EMAIL_BODY_LIMIT] + "\n[...truncated]"
    lines = [
        "[Selected email]",
        f"Mailbox: {account['email']}",
        f"id: {ref.message_id} | folder: {ref.folder}",
        f"From: {fields.get('from') or '-'}",
        f"To: {fields.get('to') or '-'}",
        f"Cc: {fields.get('cc') or '-'}",
        f"Date: {fields.get('date') or '-'}",
        f"Subject: {fields.get('subject') or '(No subject)'}",
        "Body:",
        body or "(empty)",
        "[/Selected email]",
        "",
        _ACTION_INSTRUCTIONS[action].format(
            mailbox=account["email"], message_id=ref.message_id, folder=ref.folder
        ),
    ]
    if user_text:
        lines += ["", f"User's message: {user_text}"]
    return "\n".join(lines)

class ResumeRequest(BaseModel):
    account_id: Union[int, str]
    decisions: list

class ResetRequest(BaseModel):
    account_id: Union[int, str]


def _resolve_session(user_id: int, account_id_raw, create: bool = True):
    """Returns (graph, accounts, response_meta, history_key). Raises HTTPException on bad input."""
    all_inboxes = str(account_id_raw).strip().lower() == ALL_ACCOUNTS

    if all_inboxes:
        selected = db.list_user_accounts(user_id)
        if not selected:
            raise HTTPException(status_code=404, detail="Connect an account first")
        agent_user_id = ALL_ACCOUNTS
        history_key = f"all_inboxes_user{user_id}"
        response_meta = {"account_id": ALL_ACCOUNTS, "email": "All inboxes", "provider": "all"}
    else:
        try:
            account = db.get_user_account(user_id, int(account_id_raw))
        except (ValueError, TypeError):
            account = None
        if not account:
            raise HTTPException(status_code=404, detail="Select one of your connected accounts first")
        selected = [account]
        agent_user_id = history_key = account["email"]
        response_meta = {"account_id": account["id"], "email": account["email"], "provider": account["provider"]}

    accounts = [{"email": a["email"], "provider": a["provider"]} for a in selected]

    graph = _graphs.get(history_key)
    if graph is None:
        if not create:
            return None, accounts, response_meta, history_key
        mem_ctx = get_context_block(user_id)
        graph = build_agent(
            agent_user_id,
            describe_accounts(accounts, all_inboxes),
            accounts=accounts,
            short_term_memory_context=mem_ctx,
        )
        _graphs[history_key] = graph

    return graph, accounts, response_meta, history_key


_MAX_MESSAGES = 20  # keep last 10 human-AI pairs


def _invoke_graph(graph, accounts: list, payload) -> dict:
    timing = _TimingCallback()
    config = {"configurable": {"thread_id": "default"}, "callbacks": [timing]}
    with use_accounts(accounts):
        state_before = graph.get_state(config)
        prior_count = len(state_before.values.get("messages", [])) if state_before.values else 0

        t_total_start = time.perf_counter()
        result = graph.invoke(payload, config=config)
        t_total = time.perf_counter() - t_total_start

        logger.info(
            "[TIMING] total=%.2fs  llm=%.2fs (calls=%d)  tool_overhead=%.2fs",
            t_total,
            timing.llm_total,
            timing.llm_calls,
            max(0.0, t_total - timing.llm_total),
        )

        messages = result.get("messages", [])
        if len(messages) > _MAX_MESSAGES:
            to_remove = [RemoveMessage(id=m.id) for m in messages[:-_MAX_MESSAGES]]
            graph.update_state(config, {"messages": to_remove})

        return graph_result_to_response(result, prior_count)


@app.post("/chat")
async def chat(payload: ChatRequest, user: dict = Depends(current_user)):
    user_text = (payload.query or "").strip()
    action = (payload.action or "").strip().lower() or None
    if action and action not in _ACTION_INSTRUCTIONS:
        raise HTTPException(status_code=400, detail="action must be reply, draft or ask")
    if action and payload.email is None:
        raise HTTPException(status_code=400, detail="action needs an email")
    if not user_text and not action:
        raise HTTPException(status_code=400, detail="query is required")

    graph, accounts, response_meta, _ = _resolve_session(user["id"], payload.account_id)

    query = user_text
    if payload.email is not None:
        action = action or "ask"
        email_account = db.get_user_account(user["id"], payload.email.account_id)
        # The email must belong to a mailbox this chat is scoped to.
        if not email_account or email_account["email"].lower() not in {a["email"].lower() for a in accounts}:
            raise HTTPException(status_code=404, detail="That email isn't in the selected mailbox.")
        try:
            query = await run_in_threadpool(_scoped_query, email_account, payload.email, action, user_text)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not load that email: {e}")
        if not user_text:
            user_text = {"reply": "Reply to this email", "draft": "Draft a reply to this email",
                         "ask": "About this email"}[action]

    # Prepend the user's local time/timezone so the agent can resolve relative dates correctly.
    if payload.client_timezone or payload.client_time:
        ctx_parts = []
        if payload.client_time:
            ctx_parts.append(f"current time: {payload.client_time}")
        if payload.client_timezone:
            ctx_parts.append(f"timezone: {payload.client_timezone}")
        query = f"[User context Ã¢ÂÂ {', '.join(ctx_parts)}]\n\n{query}"

    try:
        result = await run_in_threadpool(
            _invoke_graph, graph, accounts, {"messages": [HumanMessage(content=query)]}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    # Persist this turn to short-term memory (only final answers, not interrupts).
    if result.get("type") == "final":
        ai_answer = result.get("response", "")
        if ai_answer:
            add_pair(user["id"], user_text, ai_answer)

    return {**response_meta, **result}


def _trash_email(account: dict, folder: str, message_id: str) -> dict:
    provider = account["provider"]
    if provider == "google":
        return GmailConnector(account["email"]).trash_message(message_id, folder)
    if provider == "zoho":
        return ZohoConnector(account["email"]).trash_message(message_id, folder)
    with _imap_session(account["email"]) as mail:
        result = imap_trash_message(mail, folder, message_id)
    try:
        delete_cached_email(account["email"], message_id)
    except Exception:
        logger.warning("Could not evict deleted email from the local cache", exc_info=True)
    return result


@app.post("/api/email/delete")
async def email_delete(payload: DeleteEmailRequest, user: dict = Depends(current_user)):
    """One-click delete from an email card. Moves the email to Trash (Gmail,
    Zoho, and IMAP servers with a Trash folder), so it stays recoverable."""
    account = db.get_user_account(user["id"], payload.account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found.")
    try:
        result = await run_in_threadpool(_trash_email, account, payload.folder, payload.message_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Delete failed: {e}")
    logger.info("Deleted email: account=%s provider=%s folder=%s", account["email"], account["provider"], payload.folder)
    return {"success": True, **result}


@app.post("/chat/resume")
async def chat_resume(payload: ResumeRequest, user: dict = Depends(current_user)):
    graph, accounts, response_meta, _ = _resolve_session(user["id"], payload.account_id, create=False)
    if graph is None:
        raise HTTPException(status_code=404, detail="No active session for this account.")

    try:
        result = await run_in_threadpool(
            _invoke_graph, graph, accounts, Command(resume={"decisions": payload.decisions})
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {**response_meta, **result}


@app.post("/chat/reset")
async def chat_reset(payload: ResetRequest, user: dict = Depends(current_user)):
    _, _, _, history_key = _resolve_session(user["id"], payload.account_id, create=False)
    _graphs.pop(history_key, None)
    clear_memory(user["id"])
    return {"success": True}


@app.get("/health")
async def health() -> dict:
    # "service" and "token_auth" let a hosted UI confirm that an address the
    # user typed really is an OpenMailBot server it can sign in to.
    return {"status": "ok", "service": "openmailbot-agent-backend", "token_auth": True}


@app.get("/api/connector/pending")
async def connector_pending_stub():
    return []


@app.get("/api/connector/pending/{path:path}")
async def connector_pending_path_stub():
    return []


# Mount speech-to-text API (routes from transcrribe_api.py)
# Adds: POST /stt/transcribe, POST /stt/transcribe/batch, GET /stt/health, GET /stt/
_stt_error: str = ""
try:
    from agent_backend.transcrribe_api import app as _stt_app
    app.mount("/stt", _stt_app)
    logger.info("STT API mounted at /stt")
except Exception as _stt_err:
    import traceback as _tb
    _stt_error = f"{type(_stt_err).__name__}: {_stt_err}"
    logger.warning(f"STT API not available ÃÂ¢ÃÂÃÂ /stt routes will 404.\n{_tb.format_exc()}")

@app.get("/stt/status")
def stt_status():
    if _stt_error:
        return {"mounted": False, "error": _stt_error}
    return {"mounted": True}

# Must be last: "/" catches everything not matched above.
app.mount(
    "/",
    StaticFiles(directory=os.path.join(_PROJECT_ROOT, "agent_ui"), html=True),
    name="ui",
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=9003)
