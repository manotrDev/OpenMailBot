"""
agent/tool.py
=======================================================================
LangChain tool definitions for the OpenMailBot chat agent (agent/chatagent.py).

Every mail tool works with any connected mailbox:
  - IMAP accounts  -> the IMAP/SMTP code in this file (the _imap_* helpers).
    Credentials come from backend/imap_users.db via IMAPDatabaseManager, the
    same store backend/services/imap_fetcher.py uses -- see get_user().
  - Google / Zoho  -> GmailConnector / ZohoConnector in agent/connectors.py
    (Gmail API / Zoho Mail API with the OAuth tokens agent_backend stored).

`user_id` is the mailbox email; read-only tools (get_email_imap,
list_email_folders, count_emails_in_folder, get_email_labels) also accept
"all" to cover every inbox the user selected. See agent/connectors.py for
how user_id is resolved against the accounts picked in the chat UI.
=======================================================================
"""

import os
import sys
import re
import html
import json
import asyncio
import imaplib
import smtplib
import email
import threading
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict

from langchain_core.tools import tool

# ---------------------------------------------------------------------------
# Make the project root importable so we can reuse real backend/agent
# services (backend.services.imap_database, agent.services.*) regardless of
# whether this file is imported as `agent.tool` or run standalone.
# ---------------------------------------------------------------------------
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from backend.services.imap_database import IMAPDatabaseManager
from agent_backend.database import db as _agent_db
from agent.mail_utils import (
    decode_header_value,
    get_email_body,
    clean_email_body,
    extract_new_content,
    clean_header_str,
    get_max_attachment_size_kb,
)
from agent.connectors import get_connector, is_all, resolve_account, resolve_accounts, add_attachments
from agent.imap_utils import (
    fetch_message as _imap_fetch_message,
    make_msgid_ref,
    parse_gmail_labels,
    parse_uid,
    quote_mailbox,
    reply_headers,
    resolve_folder,
    select_folder,
)
from agent.original_render import mime_attachments_for_resend, data_uri_to_attachment
from agent.utils import call_embed_api
from agent import contacts_store
from agent.data_paths import DATA_DIR as BASE_DATA_DIR
from agent.services.label_pipeline import EmailLabelPipeline


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

IMAP_HOST_DEFAULT = "imap.gmail.com"
IMAP_PORT_DEFAULT = 993
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587

# Cosine-distance margin used by search_participants: any candidate within
# this distance of the best match is treated as plausibly-the-same-person
# and returned as an ambiguous candidate instead of being silently dropped.
AMBIGUITY_DISTANCE_MARGIN = 0.05

CONTACTS_COLLECTION = "contacts"
EMAILS_COLLECTION = "emails"

# BASE_DATA_DIR comes from agent.data_paths (imported above). Contacts live in
# one ChromaDB per mailbox, opened only through agent.contacts_store.

_imap_db = IMAPDatabaseManager()

OPENMAILBOT_SIGNATURE = "Ã¢ÂÂ OpenMailBot"
OPENMAILBOT_BRANDING  = "Sent via OpenMailBot ÃÂ· Powered by Manotr (https://manotr.com) ÃÂ· https://openmailbot.com"

_HTML_FOOTER_TEMPLATE = (
    '<div style="margin-top:24px;padding-top:12px;border-top:1px solid #e2e8f0;'
    'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,Arial,sans-serif;'
    'font-size:12px;color:#94a3b8;line-height:1.6;">'
    '{signature_block}'
    '<span style="display:inline-flex;align-items:center;gap:6px;">'
    '<span style="color:#10b981;font-weight:700;">&#10003;</span>'
    '&nbsp;Sent via&nbsp;'
    '<a href="https://openmailbot.com" style="color:#4f46e5;text-decoration:none;font-weight:600;">OpenMailBot</a>'
    '&nbsp;&nbsp;&middot;&nbsp;&nbsp;'
    'Powered by&nbsp;'
    '<a href="https://manotr.com" style="color:#4f46e5;text-decoration:none;font-weight:600;">Manotr</a>'
    '</span>'
    '</div>'
)


def _get_preferences(user_id: str) -> dict:
    """Fetch user preferences from agent_backend DB by mailbox email. Returns {} on miss."""
    try:
        prefs = _agent_db.get_preferences_by_email(user_id)
        return prefs or {}
    except Exception:
        return {}


def _build_email_footer(prefs: dict) -> str:
    """Build the plain-text footer appended to every sent/drafted email."""
    parts = []
    signature = (prefs.get("signature") or "").strip()
    if signature:
        parts.append("--\n" + signature)
    parts.append(OPENMAILBOT_SIGNATURE + "\n" + OPENMAILBOT_BRANDING)
    return "\n\n".join(parts)


def _build_html_footer(prefs: dict) -> str:
    """Build the HTML footer block appended to every sent/drafted email."""
    signature = (prefs.get("signature") or "").strip()
    sig_block = ""
    if signature:
        esc = (signature
               .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
               .replace("\n", "<br>"))
        sig_block = (
            '<div style="margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid #f1f5f9;'
            'font-size:13px;color:#64748b;">--<br>' + esc + '</div>'
        )
    return _HTML_FOOTER_TEMPLATE.format(signature_block=sig_block)


def _text_to_html(text: str) -> str:
    """Escape plain-text email body and convert newlines to <br>."""
    escaped = (text
               .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    return escaped.replace("\n", "<br>\n")


def _append_footer(content: str, user_id: str) -> str:
    prefs = _get_preferences(user_id)
    footer = _build_email_footer(prefs)
    return content.rstrip() + "\n\n" + footer


def _build_html_body(content: str, user_id: str) -> str:
    """Full HTML body: plain-text content converted + styled HTML footer."""
    prefs = _get_preferences(user_id)
    html_body = _text_to_html(content.rstrip())
    html_footer = _build_html_footer(prefs)
    return (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,'
        'Arial,sans-serif;font-size:14px;color:#1e293b;line-height:1.6;">'
        + html_body + '</div>' + html_footer
    )


def get_user(user_id: str) -> dict:
    """
    Resolve a user's IMAP email + app password.

    Reads from backend/imap_users.db via IMAPDatabaseManager -- the same
    encrypted-at-rest credentials store backend/services/imap_fetcher.py
    uses for background sync (see IMAPFetcherService.fetch_and_process_for_user).
    """
    record = _imap_db.get_user(user_id)

    if not record:
        raise ValueError(
            f"No IMAP credentials configured for user_id: {user_id}. "
            "Add them first (Settings -> IMAP)."
        )

    if not record.get("email"):
        raise ValueError(f"Email missing for user_id: {user_id}")

    if not record.get("app_password"):
        raise ValueError(f"App password missing for user_id: {user_id}")

    return {
        "email": record["email"],
        "password": record["app_password"],
        "imap_host": record.get("imap_host") or IMAP_HOST_DEFAULT,
        "imap_port": record.get("imap_port") or IMAP_PORT_DEFAULT,
    }


# ---------------------------------------------------------
# IMAP connection
# ---------------------------------------------------------

def get_imap_connection(user_id: str):
    user = get_user(user_id)

    mail = imaplib.IMAP4_SSL(user["imap_host"], user["imap_port"], timeout=30)
    mail.login(user["email"], user["password"])

    return mail


# ---------------------------------------------------------
# SMTP connection
# ---------------------------------------------------------

def get_smtp_connection(user_id: str):
    user = get_user(user_id)

    smtp = smtplib.SMTP(SMTP_HOST, SMTP_PORT)
    smtp.starttls()
    smtp.login(user["email"], user["password"])

    return smtp


# ---------------------------------------------------------
# Multi-account helpers
# ---------------------------------------------------------

def _for_each_account(user_id: str, fn):
    """Run fn(account) for every mailbox user_id resolves to.

    Returns (multi, [(account, result)], [errors]). For a single mailbox
    errors are raised as before; with "all" one failing mailbox is reported
    in errors instead of hiding the others' results.
    """
    accounts = resolve_accounts(user_id)
    if len(accounts) == 1 and not is_all(user_id):
        return False, [(accounts[0], fn(accounts[0]))], []

    results, errors = [], []
    for account in accounts:
        try:
            results.append((account, fn(account)))
        except Exception as e:
            errors.append({"account": account["email"], "provider": account["provider"], "error": str(e)})
    return True, results, errors


def _date_sort_key(item: dict) -> float:
    try:
        return parsedate_to_datetime(item.get("date") or "").timestamp()
    except Exception:
        return 0.0


@tool
def AskQuestion(question: str) -> str:
    """Ask the user one clarification question."""
    print(f"\nAgent: {question}")
    return input("You: ")


# ---------------------------------------------------------
# Tool 1: List folders
# ---------------------------------------------------------

def _imap_list_folders(user_id: str) -> List[str]:
    mail = get_imap_connection(user_id)

    try:
        status, folders = mail.list()

        if status != "OK":
            raise RuntimeError("Unable to list email folders.")

        result = []

        for folder in folders:
            if isinstance(folder, bytes):
                folder = folder.decode("utf-8", errors="replace")

            result.append(folder)

        return result

    finally:
        mail.logout()


@tool
def list_email_folders(user_id: str) -> str:
    """
    List all folders available for the mailbox: IMAP folders, Gmail labels
    or Zoho folders, depending on the account.

    Args:
        user_id: The mailbox email address, or "all" to list the folders of
            every selected inbox.
    """

    def folders_for(account):
        connector = get_connector(account)
        if connector is None:
            return _imap_list_folders(account["email"])
        return connector.list_folders()

    multi, results, errors = _for_each_account(user_id, folders_for)

    if not multi:
        return "\n".join(results[0][1])

    return json.dumps({
        "folders_by_account": {
            f"{account['email']} ({account['provider']})": folders
            for account, folders in results
        },
        "errors": errors,
    }, indent=2, ensure_ascii=False)


# ---------------------------------------------------------
# Contact sync helpers (called from fetch_email tool)
# ---------------------------------------------------------

def _extract_contacts_from_emails(email_list: list, own_email: str) -> dict:
    """Return {addr: display_name} parsed from From/To/Cc of every email in the list."""
    contacts: dict = {}
    own = own_email.strip().lower()
    for msg in email_list:
        for field in ("from", "to", "cc"):
            val = msg.get(field) or ""
            if not val:
                continue
            for display_name, addr in getaddresses([val]):
                addr = addr.strip().lower()
                if not addr or "@" not in addr or addr == own:
                    continue
                if addr not in contacts:
                    contacts[addr] = display_name.strip().strip('"')
    return contacts


def _store_contacts_background(account_email: str, raw_contacts: dict) -> None:
    """Background-thread worker: dedup in SQLite, embed new contacts, upsert into this mailbox's store."""
    try:
        user_ids = _agent_db.get_user_ids_by_account_email(account_email)
        if not user_ids:
            return
        for user_id in user_ids:
            batch_docs, batch_metas, batch_ids = [], [], []
            for email_val, name_val in raw_contacts.items():
                if not _agent_db.is_contact_new(user_id, account_email, email_val):
                    continue
                _agent_db.insert_contact(user_id, account_email, email_val, name_val, "mail_parse")
                doc = f"{name_val} ---- {email_val}" if name_val else email_val
                batch_docs.append(doc)
                batch_metas.append({
                    "user_id": user_id,
                    "account_email": account_email,
                    "email": email_val,
                    "name": name_val,
                    "source": "mail_parse",
                })
                batch_ids.append(f"u{user_id}_{account_email}_{email_val}")
                if len(batch_docs) >= 10:
                    contacts_store.embed_and_upsert(account_email, batch_docs, batch_metas, batch_ids)
                    batch_docs, batch_metas, batch_ids = [], [], []
            if batch_docs:
                contacts_store.embed_and_upsert(account_email, batch_docs, batch_metas, batch_ids)
    except Exception:
        pass


def _fire_contact_sync(user_id_str: str, emails_result: str) -> None:
    """Parse fetch_email JSON result, extract contacts, fire one background thread per account."""
    try:
        data = json.loads(emails_result)
    except (json.JSONDecodeError, TypeError):
        return
    email_list = data if isinstance(data, list) else (data.get("emails") or [])
    try:
        accounts = resolve_accounts(user_id_str)
    except Exception:
        return
    for account in accounts:
        acc_email = account["email"]
        scoped = (
            [m for m in email_list if m.get("account", acc_email) == acc_email]
            if any("account" in m for m in email_list)
            else email_list
        )
        contacts = _extract_contacts_from_emails(scoped, acc_email)
        if contacts:
            threading.Thread(
                target=_store_contacts_background,
                args=(acc_email, contacts),
                daemon=True,
            ).start()

import math
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, List, Dict, Tuple
# ---- tuning knobs ----------------------------------------------------
_PEEK_BYTES = 40_000          # bytes of each message downloaded (headers + start of body)
_PEEK_BYTES_FULL = 200_000    # used when the agent asks for full_body=True
_FETCH_WORKERS = 4            # parallel IMAP connections
_MIN_IDS_PER_WORKER = 6       # don't open extra connections for tiny result sets
 
LLM_BODY_CHARS = 600          # per-email body the LLM sees (enough to summarize)
LLM_BODY_CHARS_FULL = 6000    # when full_body=True (reading / replying to one email)
UI_BODY_CHARS = 3000          # per-email body sent to the chat UI
 
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")
_SEQ_RE = re.compile(rb"\s*(\d+)\s+\(")
 
 
def _truncate(text, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n].rstrip() + "â¦"
 
 
def _parse_fetch_response(resp) -> List[Dict]:
    """Turn an imaplib FETCH response into [{"seq", "raw", "flags"}, ...].
 
    Servers differ on where FLAGS appears (before the literal or after it),
    so both the tuple header and the trailing bytes element are checked."""
    out: List[Dict] = []
    cur = None
    for item in resp:
        if isinstance(item, tuple):
            m = _SEQ_RE.match(item[0])
            if not m:
                cur = None
                continue
            flags = _FLAGS_RE.search(item[0])
            cur = {
                "seq": int(m.group(1)),
                "uid": parse_uid(item[0]),
                "raw": item[1],
                "flags": flags.group(1) if flags else b"",
                "labels": parse_gmail_labels(item[0]),
            }
            out.append(cur)
        elif isinstance(item, bytes) and cur is not None:
            flags = _FLAGS_RE.search(item)
            if flags:
                cur["flags"] = flags.group(1)
    return out
 
 
def _fetch_chunk(mail, ids: List[bytes], peek_bytes: int) -> List[Dict]:
    """One batched UID FETCH for many UIDs on an already-selected connection."""
    id_set = b",".join(ids).decode()
    # Gmail's IMAP extension exposes labels; other servers reject the item.
    gm = " X-GM-LABELS" if "X-GM-EXT-1" in {c.upper() for c in (mail.capabilities or ())} else ""
    status, resp = mail.uid("fetch", id_set, f"(UID FLAGS{gm} BODY.PEEK[]<0.{peek_bytes}>)")
    if status != "OK":
        return []
    return _parse_fetch_response(resp)
 
 
def _fetch_chunk_new_conn(user_id: str, folder: str, ids: List[bytes], peek_bytes: int) -> List[Dict]:
    """Same as _fetch_chunk but on its own connection (for worker threads).
    `folder` must already be the resolved server-side name."""
    mail = get_imap_connection(user_id)
    try:
        status, _ = mail.select(quote_mailbox(folder), readonly=True)
        if status != "OK":
            return []
        return _fetch_chunk(mail, ids, peek_bytes)
    finally:
        try:
            mail.logout()
        except Exception:
            pass
 
 
def _shape_imap_message(item: Dict, folder: str) -> Dict:
    msg = email.message_from_bytes(item["raw"])
    body = extract_new_content(clean_email_body(get_email_body(msg)))
    try:
        has_attachment = any(part.get_filename() for part in msg.walk())
    except Exception:
        has_attachment = False
    # The id handed to the LLM must survive until forward/open-original uses it:
    # a UID is stable within the folder, a sequence number is not.
    if item.get("uid"):
        msg_ref = item["uid"]
    else:
        msg_ref = make_msgid_ref(msg.get("Message-ID", ""))
    return {
        "id": msg_ref,
        "folder": folder,
        "from": decode_header_value(msg.get("From")),
        "to": decode_header_value(msg.get("To")),
        "cc": decode_header_value(msg.get("Cc")),
        "subject": decode_header_value(msg.get("Subject")),
        "date": msg.get("Date"),
        "unread": b"\\Seen" not in item["flags"],
        "labels": item.get("labels") or [],
        "has_attachment": has_attachment,   # best effort: only sees the first chunk
        "body": body,                        # cleaned, NOT yet truncated
    }
 
 
def _imap_get_emails(
    user_id: str,
    folder: str = "INBOX",
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    from_email: Optional[str] = None,
    to_email: Optional[str] = None,
    subject: Optional[str] = None,
    unread_only: bool = False,
    limit: int = 20,
    full_body: bool = False,
) -> List[Dict]:
    peek_bytes = _PEEK_BYTES_FULL if full_body else _PEEK_BYTES
 
    mail = get_imap_connection(user_id)
    try:
        # "Sent" -> "[Gmail]/Sent Mail", "ALL" -> "[Gmail]/All Mail", etc.
        folder = select_folder(mail, folder)
 
        # ---- build search (unchanged logic) ----
        search_parts = []
        if from_date:
            d = datetime.strptime(from_date, "%Y-%m-%d")
            search_parts.extend(["SINCE", d.strftime("%d-%b-%Y")])
        if to_date:
            d = datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)
            search_parts.extend(["BEFORE", d.strftime("%d-%b-%Y")])
        if from_email:
            search_parts.extend(["FROM", f'"{from_email}"'])
        if to_email:
            search_parts.extend(["TO", f'"{to_email}"'])
        if subject:
            search_parts.extend(["SUBJECT", f'"{subject}"'])
        if unread_only:
            search_parts.append("UNSEEN")
        if not search_parts:
            search_parts = ["ALL"]
 
        status, data = mail.uid("search", None, " ".join(search_parts))
        if status != "OK":
            raise RuntimeError("IMAP search failed.")
 
        ids = data[0].split()[::-1][:limit]      # UIDs, newest first
        if not ids:
            return []
 
        # ---- split into chunks, one connection per chunk ----
        n_workers = min(_FETCH_WORKERS, max(1, math.ceil(len(ids) / _MIN_IDS_PER_WORKER)))
        size = math.ceil(len(ids) / n_workers)
        chunks = [ids[i:i + size] for i in range(0, len(ids), size)]
 
        raw_items: List[Dict] = []
        with ThreadPoolExecutor(max_workers=max(1, len(chunks) - 1)) as pool:
            futures = [
                pool.submit(_fetch_chunk_new_conn, user_id, folder, c, peek_bytes)
                for c in chunks[1:]
            ]
            # first chunk reuses the connection we already have (saves one login)
            raw_items.extend(_fetch_chunk(mail, chunks[0], peek_bytes))
            for f in futures:
                raw_items.extend(f.result())
 
        raw_items.sort(key=lambda x: int(x["uid"] or 0), reverse=True)
 
        results = []
        for item in raw_items:
            try:
                results.append(_shape_imap_message(item, folder))
            except Exception:
                continue       # one malformed email must not kill the whole fetch
        return results
    finally:
        try:
            mail.logout()
        except Exception:
            pass
 
 
# ---- shaping: what the LLM sees vs. what the UI gets -----------------
 
def _for_llm(e: Dict, body_chars: int) -> Dict:
    body = (e.get("body") or "").strip()
    out = {
        "id": e.get("id"),
        "folder": e.get("folder"),
        "account": e.get("account"),
        "provider": e.get("provider"),
        "from": e.get("from"),
        "to": _truncate(e.get("to"), 200),      # needed for the reply-all rule
        "cc": _truncate(e.get("cc"), 200),
        "subject": e.get("subject"),
        "date": e.get("date"),
        "unread": True if e.get("unread") else None,
        "has_attachment": True if e.get("has_attachment") else None,
        "labels": ", ".join(e.get("labels") or []) or None,
        "body": _truncate(body, body_chars),
        "body_truncated": True if len(body) > body_chars else None,
    }
    return {k: v for k, v in out.items() if v not in (None, "")}
 
 
def _for_ui(e: Dict, body_chars: int) -> Dict:
    ui = dict(e)                                   # keeps every key the UI already used
    ui["body"] = _truncate(e.get("body"), body_chars)
    return ui
 
 
def _imap_get_emails_with_cache(account_email: str, filters: dict, full_body: bool) -> List[Dict]:
    """
    Cache-first IMAP fetch for IMAP accounts.

    Strategy:
    - Emails from the last 2 days are served from the local SQLite cache
      (agent_backend/database/user_emails/emails.db) when available.
    - If the requested window extends beyond 2 days, IMAP is queried for
      only the older portion and the results are merged.
    - If the cache is empty for this user, falls through to a full IMAP fetch.
    - Non-INBOX folders and unread_only=True always bypass the cache.
    """
    from datetime import datetime, timedelta as _td

    folder     = filters.get("folder", "INBOX") or "INBOX"
    unread_only = filters.get("unread_only", False)
    limit      = int(filters.get("limit", 30))
    from_date  = filters.get("from_date")
    to_date    = filters.get("to_date")
    from_email = filters.get("from_email")
    subject_f  = filters.get("subject")

    # Cache only covers INBOX and doesn't track read/unread state
    use_cache = folder.upper() == "INBOX" and not unread_only

    cached: List[Dict] = []
    if use_cache:
        try:
            from agent_backend.database.user_emails_db import get_cached_emails, USER_EMAILS_DB_PATH
            import os as _os
            if _os.path.exists(USER_EMAILS_DB_PATH):
                today = datetime.now().date()
                cache_window_start = (today - _td(days=2)).strftime("%Y-%m-%d")
                # Only filter by email_timestamp when the user set an explicit date.
                # cache_window_start is enforced by stored_at (cleanup_old_emails), not
                # by email_timestamp â applying it here drops emails sent before 2 days
                # ago that were fetched and stored recently (cache miss on valid data).
                cache_from = from_date if (from_date and from_date >= cache_window_start) else None
                # Normalize to lowercase so the lookup matches how store_email_and_cleanup
                # writes the username (it also calls .strip().lower() before INSERT).
                cache_username = account_email.strip().lower()
                cached = get_cached_emails(
                    username=cache_username,
                    from_ts=cache_from,
                    to_ts=to_date,
                    from_address=from_email,
                    subject=subject_f,
                    limit=limit,
                )
        except Exception as _cache_err:
            import logging as _logging
            _logging.getLogger("fetch_email.cache").warning(
                "[CACHE ERROR] %s: %s", account_email, _cache_err, exc_info=True
            )
            cached = []

    # Decide whether we still need a live IMAP call
    need_imap = False
    imap_from = from_date
    imap_to   = to_date

    if not use_cache:
        need_imap = True
    elif not cached:
        # Cache populated but nothing matched â fall back to full IMAP range
        need_imap = True
    elif from_date:
        from datetime import datetime as _dt
        try:
            today = _dt.now().date()
            cache_window_start = (today - _td(days=2)).strftime("%Y-%m-%d")
            if from_date < cache_window_start:
                # Request spans beyond the 2-day window: query IMAP for the older part only
                need_imap = True
                imap_to = (_dt.strptime(cache_window_start, "%Y-%m-%d").date() - _td(days=1)).strftime("%Y-%m-%d")
                # imap_from stays as from_date
        except Exception:
            pass

    imap_results: List[Dict] = []
    if need_imap:
        try:
            imap_filters = dict(filters, from_date=imap_from, to_date=imap_to)
            imap_results = _imap_get_emails(account_email, full_body=full_body, **imap_filters)
        except Exception:
            if not cached:
                raise  # e.g. unknown folder: tell the agent instead of returning "no emails"
            # otherwise the cache still serves what it has

    # ââ source summary log ââââââââââââââââââââââââââââââââââââââââââââââââââ
    import logging as _logging
    _clog = _logging.getLogger("fetch_email.cache")
    if cached and not imap_results:
        _clog.info(
            "[CACHE HIT] %s -> %d email(s) served from local DB (no IMAP call)",
            account_email, len(cached),
        )
    elif cached and imap_results:
        _clog.info(
            "[CACHE PARTIAL] %s -> %d from cache + %d from IMAP (merged)",
            account_email, len(cached), len(imap_results),
        )
    else:
        _clog.info(
            "[CACHE MISS] %s -> 0 cached, %d from IMAP",
            account_email, len(imap_results),
        )
    # ââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

    if not cached and not imap_results:
        return []

    # Merge + deduplicate by (from, subject, date-prefix)
    all_emails = cached + imap_results
    seen: set = set()
    unique: List[Dict] = []
    for e in sorted(all_emails, key=_date_sort_key, reverse=True):
        key = (
            (e.get("from") or "").lower(),
            (e.get("subject") or "").lower(),
            (e.get("date") or "")[:10],
        )
        if key not in seen:
            seen.add(key)
            unique.append(e)

    return unique[:limit]


@tool(response_format="content_and_artifact")
def fetch_email(
    user_id: str,
    folder: str = "INBOX",
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    from_email: Optional[str] = None,
    to_email: Optional[str] = None,
    subject: Optional[str] = None,
    unread_only: bool = False,
    limit: int = 30,
    days_back: Optional[int] = None,
    full_body: bool = False,
) -> Tuple[str, list]:
    """
    Retrieve emails (IMAP, Gmail, Zoho). Bodies are returned as short previews,
    which is enough to summarize. New contacts are synced in the background.
 
    user_id: mailbox email, or "all" to search every selected inbox (each email
        then has "account" and "provider" -- tell the user which mailbox).
    folder: INBOX (default), Sent, Drafts, Trash, Spam, ALL, or a name from
        list_email_folders.
    days_back: fetch emails from the last N days (e.g. 2 for "last two days").
        Use this instead of calling get_current_date. Ignored if from_date is set.
    from_date / to_date: YYYY-MM-DD, inclusive.
    from_email, to_email, subject, unread_only: optional filters.
    limit: max emails (default 30, max 100). Raise it for broad requests.
    full_body: set True ONLY when you must read or reply to one specific email
        in full; combine with narrow filters and limit=1. Not needed to summarize.
    """
    import time as _time
    import logging as _logging
    logger = _logging.getLogger("agent_backend")
 
    limit = max(1, min(int(limit), 100))
    if days_back is not None and not from_date:
        from_date = (datetime.now() - timedelta(days=int(days_back))).strftime("%Y-%m-%d")
 
    filters = dict(
        folder=folder, from_date=from_date, to_date=to_date, from_email=from_email,
        to_email=to_email, subject=subject, unread_only=unread_only, limit=limit,
    )
 
    def emails_for(account):
        connector = get_connector(account)
        if connector is not None:
            return connector.get_emails(**filters)
        return _imap_get_emails_with_cache(account["email"], filters, full_body)
 
    t0 = _time.perf_counter()
    multi, results, errors = _for_each_account(user_id, emails_for)
    fetch_elapsed = _time.perf_counter() - t0
 
    if not multi:
        all_emails = list(results[0][1])
    else:
        all_emails = []
        for account, emails in results:
            for item in emails:
                all_emails.append({"account": account["email"], "provider": account["provider"], **item})
        all_emails.sort(key=_date_sort_key, reverse=True)
        all_emails = all_emails[:limit]
 
    llm_chars = LLM_BODY_CHARS_FULL if full_body else LLM_BODY_CHARS
    ui_chars = LLM_BODY_CHARS_FULL if full_body else UI_BODY_CHARS
 
    llm_list = [_for_llm(e, llm_chars) for e in all_emails]
    ui_list = [_for_ui(e, ui_chars) for e in all_emails]
 
    payload = {"emails": llm_list, "errors": errors} if multi else llm_list
    content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))   # compact = fewer tokens
 
    logger.info(
        "[TIMING] fetch_email: %.2fs emails=%d folder=%s user=%s llm_chars=%d",
        fetch_elapsed, len(all_emails), folder, user_id, len(content),
    )
 
    # Contact sync only needs the address headers -- not the bodies.
    try:
        slim = [{k: e[k] for k in ("from", "to", "cc", "account") if k in e} for e in all_emails]
        _fire_contact_sync(user_id, json.dumps(slim))
    except Exception:
        pass
 
    # A full_body read of one email shouldn't replace the inbox list shown in the UI.
    return content, ([] if full_body else ui_list)
 



def _fetch_message_by_id(mail, folder: str, message_id: str):
    """Fetch one message by the id fetch_email returned (a UID, or
    "msgid:<Message-ID>" for cache rows). Folder aliases such as "Sent" are
    resolved to the server's real mailbox name."""
    return _imap_fetch_message(mail, folder, message_id)


def _message_fields(msg) -> Dict:
    """from/to/subject/date/body of a parsed IMAP message."""
    return {
        "from": decode_header_value(msg.get("From")),
        "to": decode_header_value(msg.get("To")),
        "subject": decode_header_value(msg.get("Subject")),
        "date": msg.get("Date", ""),
        "body": clean_email_body(get_email_body(msg)),
    }


def _build_forward_body(original: Dict, extra_comment: Optional[str]) -> str:
    """Build a plain-text forwarded body: optional comment + quoted original.
    `original` is the dict from _message_fields() / a connector's get_message()."""
    original_body = original["body"]

    header_lines = [
        "---------- Forwarded message ----------",
        f"From: {original['from']}",
        f"Date: {original['date']}",
        f"Subject: {original['subject']}",
        f"To: {original['to']}",
    ]

    parts = []
    if extra_comment:
        parts.append(extra_comment.strip())
    parts.append("\n".join(header_lines))
    parts.append(original_body)

    return "\n\n".join(p for p in parts if p)


@tool
def forward_email(
    user_id: str,
    message_id: str,
    to: str,
    folder: str = "INBOX",
    comment: Optional[str] = None,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    include_attachments: bool = True,
    attachments: Optional[List[Dict]] = None,
) -> str:
    """
    Forward an existing email (found via fetch_email) to new recipients.
    The original email's attachments are re-attached by default.

    The UI asks the user to approve before this runs -- call it once.

    Args:
        user_id: The mailbox email the original email is in (the "account"
            field from fetch_email when searching all inboxes). Not "all".
        message_id: The "id" field fetch_email returned for that email.
        to: Recipient email address or comma-separated addresses.
        folder: The "folder" field fetch_email returned for that email. An
            email the user sent (e.g. their own reply) is in "Sent", not INBOX.
        comment: Optional note to prepend above the forwarded content.
        cc: Optional comma-separated CC addresses.
        bcc: Optional comma-separated BCC addresses.
        include_attachments: Re-attach the original's attachments (default True).
        attachments: Extra files added at the approval step. Populated by
            the UI -- do not pass this yourself.
    """
    if attachments:
        try:
            _validate_attachments(attachments)
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)})

    account = resolve_account(user_id)
    connector = get_connector(account)

    try:
        if connector is None:
            user = get_user(account["email"])
            mail = get_imap_connection(account["email"])
            try:
                original_msg = _fetch_message_by_id(mail, folder, message_id)
            finally:
                mail.logout()
            original = _message_fields(original_msg)
            original_atts = mime_attachments_for_resend(original_msg) if include_attachments else []
        elif account["provider"] == "google":
            original_msg = connector.get_original(message_id)
            original = _message_fields(original_msg)
            original_atts = mime_attachments_for_resend(original_msg) if include_attachments else []
        else:  # zoho: REST fields, attachments come back as data URIs
            original = connector.get_message(message_id, folder)
            original_atts = []
            if include_attachments:
                fields = connector.get_original(message_id, folder)
                original_atts = [a for a in (data_uri_to_attachment(x) for x in fields.get("attachments") or []) if a]
    except ValueError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    all_atts = original_atts + list(attachments or [])
    total_bytes = sum(len(a["content_base64"]) * 3 // 4 for a in all_atts)
    if total_bytes > _MAX_FORWARD_BYTES:
        return json.dumps({
            "success": False,
            "error": (
                f"The attachments total {total_bytes / (1024 * 1024):.1f} MB, over the "
                f"{_MAX_FORWARD_BYTES // (1024 * 1024)} MB mail limit. Forward without "
                "attachments (include_attachments=False) or share them another way."
            ),
        })

    original_subject = original["subject"] or "(No subject)"
    subject = original_subject if original_subject.lower().startswith("fwd:") else f"Fwd: {original_subject}"
    body = _build_forward_body(original, comment)
    html_fwd = _build_html_body(body, account["email"])
    plain_fwd = _append_footer(body, account["email"])
    att_names = [a["filename"] for a in all_atts]

    result = {
        "success": True,
        "action": "forwarded",
        "message": "Email forwarded successfully.",
        "from": account["email"],
        "to": to,
        "subject": subject,
        "attachments_forwarded": att_names,
    }

    if connector is not None:
        connector.send(to, subject, plain_fwd, cc, bcc, attachments=all_atts or None, html_content=html_fwd)
        return json.dumps(result)

    msg = EmailMessage()
    msg["From"] = user["email"]
    msg["To"] = to
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg.set_content(plain_fwd)
    msg.add_alternative(html_fwd, subtype="html")
    add_attachments(msg, all_atts)

    smtp = get_smtp_connection(account["email"])
    try:
        smtp.send_message(msg)
        return json.dumps(result)
    finally:
        smtp.quit()


_MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MB, per file the user uploads
_MAX_FORWARD_BYTES = 24 * 1024 * 1024     # Gmail rejects messages over 25 MB


def _validate_attachments(attachments: Optional[List[Dict]]) -> None:
    import base64 as _b64
    for att in attachments or []:
        fname = (att or {}).get("filename", "attachment")
        b64 = (att or {}).get("content_base64") or ""
        if not b64.strip():
            raise ValueError(
                f"Attachment '{fname}' has no data. "
                "Re-attach the file and try again."
            )
        try:
            data = _b64.b64decode(b64 + "==")
        except Exception:
            raise ValueError(
                f"Attachment '{fname}' could not be decoded. "
                "Re-attach the file and try again."
            )
        size = len(data)
        if size == 0:
            raise ValueError(
                f"Attachment '{fname}' is empty (0 bytes). "
                "Re-attach the file and try again."
            )
        if size > _MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f"Attachment '{fname}' exceeds the 10 MB limit "
                f"({size / (1024 * 1024):.1f} MB). Please reduce its size."
            )


# ---------------------------------------------------------
# Tool 3: Send email
# ---------------------------------------------------------

@tool
def send_email(
    user_id: str,
    to: str,
    subject: str,
    content: str,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    attachments: Optional[List[Dict]] = None,
    reply_to_message_id: Optional[str] = None,
    reply_to_folder: Optional[str] = None,
) -> str:
    """
    Send an email from the selected mailbox (SMTP for IMAP accounts, the
    Gmail / Zoho API for Google / Zoho accounts).

    The UI asks the user to approve before this runs -- call it once.

    Args:
        user_id: The mailbox email to send FROM. Must be one specific
            mailbox, not "all" -- if the user hasn't said which account to
            send from, ask them.
        to: Recipient email address or comma-separated addresses.
        subject: Email subject.
        content: Plain-text email body.
        cc: Optional comma-separated CC addresses.
        bcc: Optional comma-separated BCC addresses.
        attachments: Optional list of attachments added at the approval step.
            Each entry: {"filename", "content_type", "content_base64"}.
            Max 10 MB per file. Populated automatically by the UI -- do not
            pass this yourself.
        reply_to_message_id: When this is a reply, the "id" fetch_email
            returned for the email being replied to, so the reply is threaded
            into that conversation.
        reply_to_folder: The "folder" fetch_email returned for that email.
    """
    if attachments:
        try:
            _validate_attachments(attachments)
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)})

    account = resolve_account(user_id)
    connector = get_connector(account)
    if connector is None:
        user = get_user(account["email"])

    _raw_content = content
    content = _append_footer(content, account["email"])
    html_content = _build_html_body(_raw_content, account["email"])

    att_names = [a.get("filename") for a in (attachments or [])] or None

    if connector is not None:
        try:
            sent = connector.send(
                to, subject, content, cc, bcc, attachments=attachments, html_content=html_content,
                reply_to_message_id=reply_to_message_id, reply_to_folder=reply_to_folder,
            ) or {}
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)})
        result = {
            "threaded": bool(sent.get("threaded")),
            "success": True,
            "action": "sent",
            "message": "Email sent successfully.",
            "from": account["email"],
            "to": to,
            "subject": subject,
        }
        if att_names:
            result["attachments_sent"] = att_names
        return json.dumps(result)

    msg = EmailMessage()
    msg["From"] = user["email"]
    msg["To"] = to
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    if reply_to_message_id:
        mail = get_imap_connection(account["email"])
        try:
            original = _fetch_message_by_id(mail, reply_to_folder or "INBOX", reply_to_message_id)
            for header, value in reply_headers(original).items():
                msg[header] = value
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)})
        finally:
            try:
                mail.logout()
            except Exception:
                pass
    msg.set_content(content)
    msg.add_alternative(html_content, subtype="html")
    add_attachments(msg, attachments)

    smtp = get_smtp_connection(account["email"])
    try:
        smtp.send_message(msg)
        result = {
            "success": True,
            "action": "sent",
            "message": "Email sent successfully.",
            "from": user["email"],
            "to": to,
            "subject": subject,
        }
        if att_names:
            result["attachments_sent"] = att_names
        return json.dumps(result)
    finally:
        smtp.quit()


# ---------------------------------------------------------
# Tool 4: Draft email
# ---------------------------------------------------------

@tool
def draft_email(
    user_id: str,
    to: str,
    subject: str,
    content: str,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    draft_folder: Optional[str] = None,
    attachments: Optional[List[Dict]] = None,
    reply_to_message_id: Optional[str] = None,
    reply_to_folder: Optional[str] = None,
) -> str:
    """
    Create an email draft in the mailbox's Drafts folder (IMAP, Gmail or
    Zoho). The email is NOT sent.

    The UI asks the user to approve before this runs -- call it once.

    Args:
        user_id:
            The mailbox email to draft FROM. Must be one specific mailbox,
            not "all" -- ask the user which account if unclear.
        to: Recipient email address.
        subject: Email subject ("Re: <original subject>" for a reply).
        content: Plain-text email body.
        cc: Optional CC recipients.
        bcc: Optional BCC recipients.
        draft_folder:
            Optional IMAP draft folder (IMAP accounts only). If omitted the
            server's Drafts folder is found automatically.
        attachments: Optional list of attachments added at the approval step.
            Each entry: {"filename", "content_type", "content_base64"}.
            Max 10 MB per file. Populated automatically by the UI.
        reply_to_message_id:
            When this draft is a reply, the "id" fetch_email returned for the
            email being replied to. The draft is then threaded under that
            conversation instead of appearing as a separate new email.
        reply_to_folder:
            The "folder" fetch_email returned for that email (IMAP / Zoho).
    """
    if attachments:
        try:
            _validate_attachments(attachments)
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)})

    account = resolve_account(user_id)
    connector = get_connector(account)

    _raw_content = content
    content = _append_footer(content, account["email"])
    html_content = _build_html_body(_raw_content, account["email"])

    base_result = {
        "success": True,
        "message": "Draft created successfully.",
        "user_id": account["email"],
        "provider": account["provider"],
        "from": account["email"],
        "to": to,
        "cc": cc,
        "bcc": bcc,
        "subject": subject,
    }

    if connector is not None:
        try:
            result = connector.draft(
                to, subject, content, cc, bcc,
                attachments=attachments, html_content=html_content,
                reply_to_message_id=reply_to_message_id, reply_to_folder=reply_to_folder,
            )
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)})
        return json.dumps({**base_result, **result}, indent=2)

    user_id = account["email"]
    user = get_user(user_id)

    msg = EmailMessage()
    msg["From"] = user["email"]
    msg["To"] = to
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc

    mail = get_imap_connection(user_id)
    try:
        if reply_to_message_id:
            try:
                original = _fetch_message_by_id(mail, reply_to_folder or "INBOX", reply_to_message_id)
            except ValueError as exc:
                return json.dumps({"success": False, "error": str(exc)})
            for header, value in reply_headers(original).items():
                msg[header] = value

        msg.set_content(content)
        msg.add_alternative(html_content, subtype="html")
        add_attachments(msg, attachments)

        # \Drafts SPECIAL-USE flag first, so localised names ("[Gmail]/Brouillons") work.
        try:
            draft_folder = resolve_folder(mail, draft_folder or "drafts")
        except ValueError as exc:
            return json.dumps({"success": False, "error": f"Could not find the IMAP Drafts folder: {exc}"})

        status, _ = mail.append(
            quote_mailbox(draft_folder),
            "\\Draft",
            imaplib.Time2Internaldate(datetime.now(timezone.utc)),
            msg.as_bytes(),
        )
        if status != "OK":
            return json.dumps({"success": False, "error": f"Unable to create draft in folder '{draft_folder}'."})

        return json.dumps({**base_result, "provider": "imap", "folder": draft_folder,
                           "threaded": bool(reply_to_message_id)}, indent=2)
    finally:
        try:
            mail.logout()
        except Exception:
            pass


# ---------------------------------------------------------
# Tool 5: Count emails in folder
# ---------------------------------------------------------

def _imap_count(user_id: str, folder: str) -> Dict:
    mail = get_imap_connection(user_id)

    try:
        status, _ = mail.select(folder, readonly=True)

        if status != "OK":
            raise ValueError(f"Unable to open IMAP folder: {folder}")

        # Search for all messages in the folder.
        status, data = mail.search(None, "ALL")

        if status != "OK":
            raise RuntimeError(
                f"Unable to count emails in folder: {folder}"
            )

        message_ids = data[0].split()

        total_count = len(message_ids)

        result = {
            "folder": folder,
            "total_emails": total_count
        }

        return result

    finally:
        mail.logout()


@tool
def count_emails_in_folder(
    user_id: str,
    folder: str
) -> str:
    """
    Return the total number of emails in the specified folder (IMAP, Gmail
    or Zoho).

    Args:
        user_id: The mailbox email address, or "all" to count across every
            selected inbox (returns a per-account breakdown and a total).
        folder: Folder name, e.g. "INBOX", "Sent", "Trash", or a name from
            list_email_folders.

    Returns:
        JSON containing the folder name and total email count.
    """

    def count_for(account):
        connector = get_connector(account)
        if connector is None:
            return _imap_count(account["email"], folder)
        return connector.count(folder)

    multi, results, errors = _for_each_account(user_id, count_for)

    if not multi:
        return json.dumps(results[0][1], indent=2)

    return json.dumps({
        "folder": folder,
        "total_emails": sum(r["total_emails"] for _, r in results),
        "accounts": [
            {"account": account["email"], "provider": account["provider"], **r}
            for account, r in results
        ],
        "errors": errors,
    }, indent=2)


# ============================================================
# Header / attachment helpers used by the delete workflow
# ============================================================

def build_imap_search_query(
    start_date,
    end_date,
    filter_from=None,
    filter_to=None
):
    """
    Build IMAP search query.

    Date format expected:
        YYYY-MM-DD
    """

    start = datetime.strptime(
        start_date,
        "%Y-%m-%d"
    )

    end = datetime.strptime(
        end_date,
        "%Y-%m-%d"
    )

    imap_since = start.strftime(
        "%d-%b-%Y"
    )

    # BEFORE is exclusive, therefore add one day
    imap_before = (
        end + timedelta(days=1)
    ).strftime("%d-%b-%Y")

    query_parts = [
        f"SINCE {imap_since}",
        f"BEFORE {imap_before}"
    ]

    if filter_from and filter_from.strip():

        query_parts.append(
            f'FROM "{filter_from.strip()}"'
        )

    if filter_to and filter_to.strip():

        query_parts.append(
            f'TO "{filter_to.strip()}"'
        )

    return f"({' '.join(query_parts)})"


def get_target_folders(mail, selected_folder):

    if selected_folder.upper() != "ALL":
        return [selected_folder]

    skip_folders = {
        "[Gmail]/All Mail",
        "[Gmail]/Trash",
        "[Gmail]/Spam"
    }

    status, folder_list = mail.list()

    if status != "OK":
        return ["INBOX"]

    folders = []

    for line in folder_list:

        if isinstance(line, bytes):
            line = line.decode(
                "utf-8",
                errors="replace"
            )

        # Gmail usually returns:
        # (... "/" "INBOX")
        match = re.search(
            r'"([^"]+)"\s*$',
            line
        )

        if match:
            folder_name = match.group(1)

            if folder_name not in skip_folders:
                folders.append(folder_name)

    return folders or ["INBOX"]


def find_matching_emails(
    mail,
    folder,
    search_query,
    attachment_size_kb: Optional[float] = None
):
    """
    Find emails matching the IMAP search query.

    attachment_size_kb:
        None  -> no attachment-size filtering at all; every
                 email matching the search query is a candidate
                 (used by the plain "delete_email" tool).
        float -> only emails whose largest attachment exceeds
                 this value (in KB) are candidates
                 (used by "delete_email_by_attachment_size").
    """

    status, _ = mail.select(
        f'"{folder}"',
        readonly=False
    )

    if status != "OK":
        return []

    status, data = mail.search(
        None,
        search_query
    )

    if status != "OK" or not data[0]:
        return []

    msg_ids = data[0].split()

    candidates = []

    for msg_id in msg_ids:

        status, msg_data = mail.fetch(
            msg_id,
            "(RFC822)"
        )

        if status != "OK":
            continue

        raw_email = None

        for item in msg_data:

            if isinstance(item, tuple):
                raw_email = item[1]
                break

        if not raw_email:
            continue

        parsed_msg = email.message_from_bytes(
            raw_email
        )

        subject = clean_header_str(
            parsed_msg.get(
                "Subject",
                "(No Subject)"
            )
        )

        sender = clean_header_str(
            parsed_msg.get(
                "From",
                "(Unknown Sender)"
            )
        )

        recipient = clean_header_str(
            parsed_msg.get(
                "To",
                ""
            )
        )

        date_value = parsed_msg.get(
            "Date",
            ""
        )

        max_attachment_kb = (
            get_max_attachment_size_kb(
                parsed_msg
            )
        )

        # Decide whether this email qualifies.
        if attachment_size_kb is None:
            # Plain delete: no attachment-size gate.
            matches = True
        else:
            # Attachment-size delete: only emails whose
            # largest attachment exceeds the threshold.
            matches = max_attachment_kb > attachment_size_kb

        if matches:

            candidates.append({
                "folder": folder,
                "message_id": msg_id.decode(),
                "from": sender,
                "to": recipient,
                "subject": subject,
                "date": date_value,
                "max_attachment_size_kb": round(
                    max_attachment_kb,
                    2
                )
            })

    return candidates


def delete_matching_emails(
    mail,
    candidates
):

    deleted = 0

    # Group by folder
    folder_map = {}

    for candidate in candidates:

        folder = candidate["folder"]

        folder_map.setdefault(
            folder,
            []
        ).append(
            candidate["message_id"]
        )

    for folder, message_ids in folder_map.items():

        status, _ = mail.select(
            f'"{folder}"',
            readonly=False
        )

        if status != "OK":
            continue

        for message_id in message_ids:

            status, _ = mail.store(
                message_id,
                "+FLAGS",
                "\\Deleted"
            )

            if status == "OK":
                deleted += 1

        mail.expunge()

    return deleted


# ============================================================
# Shared workflow used by both delete tools
# ============================================================

def _delete_result(account, filters, candidates, confirm_delete, do_delete) -> str:
    """Nothing-found / preview / delete response, identical for every provider.
    do_delete() performs the deletion and returns how many were removed."""

    base = {"account": account["email"], "provider": account["provider"], "filters": filters}

    if not candidates:
        return json.dumps({
            "success": True,
            "action": "none",
            "message": "No matching emails found.",
            **base,
            "matched_count": 0,
            "emails": []
        }, indent=2)

    if not confirm_delete:
        return json.dumps({
            "success": True,
            "action": "preview",
            "message": (
                "Matching emails found. "
                "No emails were deleted. "
                "Call again with confirm_delete=true "
                "to delete them."
            ),
            **base,
            "matched_count": len(candidates),
            "emails": candidates
        }, indent=2, ensure_ascii=False)

    deleted_count = do_delete()
    message = "Email cleanup completed."
    if account["provider"] == "google":
        message += " Gmail messages were moved to Trash."

    return json.dumps({
        "success": True,
        "action": "delete",
        "message": message,
        **base,
        "matched_count": len(candidates),
        "deleted_count": deleted_count,
        "emails": candidates
    }, indent=2, ensure_ascii=False)


def _run_delete_workflow(
    user_id: str,
    folder: str,
    from_email: str,
    to_email: str,
    start_date: str,
    end_date: str,
    confirm_delete: bool,
    attachment_size_kb: Optional[float]
) -> str:
    """
    Shared connect / search / (preview or delete) workflow. IMAP accounts
    use the IMAP code below; Google / Zoho accounts use their connector.

    attachment_size_kb=None means "plain delete" (no attachment
    filtering); a float means "delete by attachment size".
    """

    # --------------------------------------------------------
    # Validate dates
    # --------------------------------------------------------

    if not start_date:
        raise ValueError(
            "start_date is required. "
            "Use YYYY-MM-DD."
        )

    if not end_date:
        raise ValueError(
            "end_date is required. "
            "Use YYYY-MM-DD."
        )

    try:

        start = datetime.strptime(
            start_date,
            "%Y-%m-%d"
        )

        end = datetime.strptime(
            end_date,
            "%Y-%m-%d"
        )

    except ValueError:

        raise ValueError(
            "Invalid date format. "
            "Use YYYY-MM-DD."
        )

    if end < start:

        raise ValueError(
            "end_date cannot be before start_date."
        )

    if attachment_size_kb is not None and attachment_size_kb < 0:

        raise ValueError(
            "attachment_size_kb cannot be negative."
        )

    filters = {
        "folder": folder,
        "from_email": from_email,
        "to_email": to_email,
        "start_date": start_date,
        "end_date": end_date
    }

    if attachment_size_kb is not None:
        filters["attachment_size_kb"] = attachment_size_kb

    account = resolve_account(user_id)
    connector = get_connector(account)

    if connector is not None:
        candidates = connector.find_delete_candidates(
            folder, from_email, to_email, start_date, end_date, attachment_size_kb
        )
        return _delete_result(
            account, filters, candidates, confirm_delete,
            lambda: connector.delete(candidates)
        )

    # --------------------------------------------------------
    # Get credentials
    # --------------------------------------------------------

    user = get_user(account["email"])

    # --------------------------------------------------------
    # Connect to IMAP
    # --------------------------------------------------------

    mail = imaplib.IMAP4_SSL(
        user["imap_host"],
        user["imap_port"],
        timeout=30
    )

    try:

        mail.login(
            user["email"],
            user["password"]
        )

        # ----------------------------------------------------
        # Build search
        # ----------------------------------------------------

        search_query = build_imap_search_query(
            start_date=start_date,
            end_date=end_date,
            filter_from=from_email,
            filter_to=to_email
        )

        # ----------------------------------------------------
        # Resolve folders
        # ----------------------------------------------------

        target_folders = get_target_folders(
            mail,
            folder
        )

        # ----------------------------------------------------
        # Find candidates
        # ----------------------------------------------------

        all_candidates = []

        for target in target_folders:

            candidates = find_matching_emails(
                mail=mail,
                folder=target,
                search_query=search_query,
                attachment_size_kb=attachment_size_kb
            )

            all_candidates.extend(
                candidates
            )

        return _delete_result(
            account, filters, all_candidates, confirm_delete,
            lambda: delete_matching_emails(mail, all_candidates)
        )

    finally:

        try:
            mail.logout()
        except Exception:
            pass


# ============================================================
# Tool 6a: plain delete (no attachment filter)
# ============================================================

@tool
def delete_email(
    user_id: str,
    folder: str = "INBOX",
    from_email: str = "",
    to_email: str = "",
    start_date: str = "",
    end_date: str = "",
    confirm_delete: bool = False
) -> str:
    """
    Find and optionally delete emails based on folder,
    sender, recipient, and date filters.

    This tool does NOT filter by attachment size ÃÂ¢ÃÂÃÂ every
    email matching the other filters is a candidate. Use
    delete_email_by_attachment_size instead if you only
    want to target emails with large attachments.

    IMPORTANT:
    The tool only permanently removes matching emails when
    confirm_delete=True.

    Parameters:

    user_id:
        The mailbox email to delete from (IMAP, Gmail or Zoho). Must be one
        specific mailbox, not "all" -- ask the user which account if unclear.

    folder:
        Folder to search (INBOX, Sent, Drafts, Trash, Spam, ALL, or a
        folder/label name from list_email_folders).
        Examples:
            INBOX
            [Gmail]/Sent Mail
            [Gmail]/Drafts
            [Gmail]/Trash
            [Gmail]/Spam
            ALL

    from_email:
        Optional sender email filter.

    to_email:
        Optional recipient email filter.

    start_date:
        Start date in YYYY-MM-DD format.

    end_date:
        End date in YYYY-MM-DD format.

    confirm_delete:
        False:
            Only find and return matching emails.

        True:
            Delete the matching emails.
    """

    return _run_delete_workflow(
        user_id=user_id,
        folder=folder,
        from_email=from_email,
        to_email=to_email,
        start_date=start_date,
        end_date=end_date,
        confirm_delete=confirm_delete,
        attachment_size_kb=None
    )


# ============================================================
# Tool 6b: delete filtered by attachment size
# ============================================================

@tool
def delete_email_by_attachment_size(
    user_id: str,
    folder: str = "INBOX",
    from_email: str = "",
    to_email: str = "",
    start_date: str = "",
    end_date: str = "",
    attachment_size_kb: float = 100.0,
    confirm_delete: bool = False
) -> str:
    """
    Find and optionally delete emails whose largest
    attachment exceeds a given size, within an optional
    folder / sender / recipient / date range.

    Only emails with an attachment bigger than
    attachment_size_kb are selected. Use the plain
    delete_email tool instead if you don't want to filter
    by attachment size.

    IMPORTANT:
    The tool only permanently removes matching emails when
    confirm_delete=True.

    Parameters:

    user_id:
        The mailbox email to delete from (IMAP, Gmail or Zoho). Must be one
        specific mailbox, not "all" -- ask the user which account if unclear.

    folder:
        Folder to search (INBOX, Sent, Drafts, Trash, Spam, ALL, or a
        folder/label name from list_email_folders).
        Examples:
            INBOX
            [Gmail]/Sent Mail
            [Gmail]/Drafts
            [Gmail]/Trash
            [Gmail]/Spam
            ALL

    from_email:
        Optional sender email filter.

    to_email:
        Optional recipient email filter.

    start_date:
        Start date in YYYY-MM-DD format.

    end_date:
        End date in YYYY-MM-DD format.

    attachment_size_kb:
        Only emails whose largest attachment is greater
        than this value are selected.

        Example:
            100 means attachment > 100 KB.

    confirm_delete:
        False:
            Only find and return matching emails.

        True:
            Delete the matching emails.
    """

    if attachment_size_kb < 0:
        raise ValueError(
            "attachment_size_kb cannot be negative."
        )

    return _run_delete_workflow(
        user_id=user_id,
        folder=folder,
        from_email=from_email,
        to_email=to_email,
        start_date=start_date,
        end_date=end_date,
        confirm_delete=confirm_delete,
        attachment_size_kb=attachment_size_kb
    )


# --------------------------------------------------------------------------
# Static / vector-store tools
# --------------------------------------------------------------------------

@tool
def search_participants(name: str) -> str:
    """
    name should be in lower case only
    Search the contacts collection for people matching a name (e.g. "swapnil").
    Returns the best matching email address(es). If more than one distinct
    contact plausibly matches (e.g. two different people with similar
    names), this returns ALL plausible candidates and an instruction to ask
    the user which one they meant, instead of guessing.

    MANDATORY: whenever the user refers to a person by NAME rather than an
    email address, you must call this tool FIRST and use only the email
    address(es) it returns. Never invent, assume, or reuse an email address
    from anywhere else (including from these tool descriptions) instead of
    calling this tool.
    """
    name = name.strip().lower()
    no_match = f"No contacts found matching '{name}'."

    # Only the mailboxes of the current chat session are searched, each in its
    # own store (agent.contacts_store). Without that context there is nothing
    # safe to search, so this is a plain "no match".
    try:
        session_accounts = resolve_accounts("all")
    except Exception:
        return no_match
    account_emails = [a["email"] for a in session_accounts if a.get("email")]
    if not account_emails:
        return no_match

    query_embedding = call_embed_api(name)
    if isinstance(query_embedding, dict) and "error" in query_embedding:
        return f"Error embedding query: {query_embedding['error']}"

    rows = contacts_store.query_contacts(account_emails, query_embedding, n_results=5)
    docs = [r[0] for r in rows]
    metas = [r[1] for r in rows]
    dists = [r[2] for r in rows]

    print(f"[search_participants] mailboxes={len(account_emails)} matches={len(rows)}", flush=True)

    if not docs:
        return no_match

    best_distance = dists[0]
    candidates = []
    seen_emails = set()
    for doc, meta, dist in zip(docs, metas, dists):
        contact_email = meta.get("email", "")
        if contact_email in seen_emails:
            continue
        if dist <= best_distance + AMBIGUITY_DISTANCE_MARGIN:
            seen_emails.add(contact_email)
            candidates.append((meta.get("name", ""), contact_email, meta.get("source", ""), dist))

    if len(candidates) == 1:
        n, e, t, d = candidates[0]
        return f"Best match: name='{n}', email='{e}' (source={t})."

    lines = [f"Found {len(candidates)} possible matches for '{name}':"]
    for i, (n, e, t, d) in enumerate(candidates, 1):
        lines.append(f"  {i}. name='{n}', email='{e}' (source={t}, distance={d:.4f})")
    lines.append(
        "These candidates are close enough that the match is ambiguous. "
        "Ask the user which specific person/email they mean before proceeding."
    )
    return "\n".join(lines)


@tool
def get_current_date(_: str = "") -> str:
    """
    Return today's date in YYYY-MM-DD format.

    Call this FIRST whenever the user's request involves a relative or
    vague date expression (e.g. "last week", "this month", "yesterday",
    "past 3 days", "since Monday"). Use the result to compute concrete
    date_from / date_to values (also "YYYY-MM-DD") to pass into
    get_email_imap or delete_email.
    """
    return datetime.now().strftime("%Y-%m-%d")



# --------------------------------------------------------------------------
# Tool 7: Get email labels (agent/services/label_pipeline.py)
# --------------------------------------------------------------------------

@tool
def get_email_labels(user_id: str) -> str:
    """
    Get the labels (categories) currently applied to this user's email
    threads -- e.g. response, FYI, Notification, meeting, Escalation,
    hotels, airlines, travel, restaurant, booking, bank, Insurance,
    Recruitment, Other.

    Reads the per-user labels already stored by the labeling pipeline
    (backend/data/{user_id}/sql_data/chat_thread_processing.db) and
    returns each label with how many threads currently carry it.

    Args:
        user_id: The mailbox email address, or "all" for every selected inbox.
    """
    multi, results, errors = _for_each_account(user_id, lambda account: _labels_for(account["email"]))

    if not multi:
        return json.dumps(results[0][1], indent=2)

    return json.dumps({
        "accounts": [{"provider": account["provider"], **r} for account, r in results],
        "errors": errors,
    }, indent=2)


def _labels_for(user_id: str) -> Dict:
    pipeline = EmailLabelPipeline(user_id=user_id)
    records = pipeline.get_all_thread_labels(user_id)

    if not records:
        return {
            "user_id": user_id,
            "labels": [],
            "message": "No labeled email threads found for this user yet."
        }

    counts: Dict[str, int] = {}
    for record in records:
        label = record.get("label") or "Other"
        counts[label] = counts.get(label, 0) + 1

    labels = [
        {"label": label, "thread_count": count}
        for label, count in sorted(counts.items(), key=lambda kv: -kv[1])
    ]

    return {
        "user_id": user_id,
        "labels": labels,
        "total_labeled_threads": len(records)
    }


# --------------------------------------------------------------------------
# Tool 8: Get imported / important contacts
# --------------------------------------------------------------------------

@tool
def get_imported_emails(user_id: str) -> str:
    """
    Return the list of important email addresses the user saved in their
    preferences (User Preferences Ã¢ÂÂ Important contacts).

    Use this whenever the user mentions "important contacts", "VIP senders",
    "imported emails", or "priority people". After getting the list, pass
    each email as from_email to get_email_imap (one call per sender, or loop
    through them) to fetch recent emails only from those senders.

    Args:
        user_id: The mailbox email address (not "all").
    """
    account = resolve_account(user_id)
    prefs = _get_preferences(account["email"])

    raw = prefs.get("imported_emails") or "[]"
    try:
        emails = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except (json.JSONDecodeError, TypeError):
        emails = []

    if not emails:
        return json.dumps({
            "imported_emails": [],
            "message": (
                "No important contacts saved yet. The user can add them in "
                "Settings Ã¢ÂÂ User Preferences Ã¢ÂÂ Important contacts."
            )
        }, indent=2)

    return json.dumps({"imported_emails": emails, "count": len(emails)}, indent=2)


# --------------------------------------------------------------------------
# Tool 9: Create calendar event (Google Calendar / Zoho Calendar)
# --------------------------------------------------------------------------

_CALENDAR_DEFAULT_TZ = "Asia/Kolkata"
_ZOHO_CALENDAR_API = "https://calendar.zoho.com/api/v1"


def _create_google_calendar_event(
    email: str, title: str, start_time: str, end_time: str,
    description: str, tz_name: str,
) -> dict:
    from zoneinfo import ZoneInfo
    from googleapiclient.discovery import build as _gcal_build
    from agent_backend.providers import get_valid_google_credentials

    creds = get_valid_google_credentials(email)
    service = _gcal_build("calendar", "v3", credentials=creds)

    tz = ZoneInfo(tz_name)
    start_dt = datetime.fromisoformat(start_time)
    end_dt = datetime.fromisoformat(end_time)
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=tz)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=tz)
    if end_dt <= start_dt:
        raise ValueError("end_time must be after start_time.")

    event = service.events().insert(
        calendarId="primary",
        body={
            "summary": title,
            "description": description,
            "start": {"dateTime": start_dt.isoformat(), "timeZone": tz_name},
            "end": {"dateTime": end_dt.isoformat(), "timeZone": tz_name},
        },
    ).execute()

    return {
        "event_id": event.get("id"),
        "title": event.get("summary"),
        "start": event["start"].get("dateTime"),
        "end": event["end"].get("dateTime"),
        "link": event.get("htmlLink"),
    }


def _create_zoho_calendar_event(
    email: str, title: str, start_time: str, end_time: str,
    description: str, tz_name: str,
) -> dict:
    import requests as _req
    from zoneinfo import ZoneInfo
    from agent_backend.providers import get_valid_zoho_access_token

    access_token, _ = get_valid_zoho_access_token(email)
    headers = {
        "Authorization": f"Zoho-oauthtoken {access_token}",
        "Content-Type": "application/json",
    }

    # Fetch calendars, prefer a personal/primary one
    resp = _req.get(f"{_ZOHO_CALENDAR_API}/calendars", headers=headers, timeout=15)
    resp.raise_for_status()
    calendars = resp.json().get("calendars", [])
    if not calendars:
        raise RuntimeError("No Zoho calendars found for this account.")

    calendar_uid = None
    for cal in calendars:
        if cal.get("personalflag") or cal.get("ownedCalendar"):
            calendar_uid = cal.get("uid")
            break
    if not calendar_uid:
        calendar_uid = calendars[0].get("uid")

    tz = ZoneInfo(tz_name)
    start_dt = datetime.fromisoformat(start_time)
    end_dt = datetime.fromisoformat(end_time)
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=tz)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=tz)
    if end_dt <= start_dt:
        raise ValueError("end_time must be after start_time.")

    start_utc = start_dt.astimezone(timezone.utc)
    end_utc = end_dt.astimezone(timezone.utc)

    event_data = {
        "title": title,
        "description": description,
        "dateandtime": {
            "timezone": tz_name,
            "start": start_utc.strftime("%Y%m%dT%H%M%SZ"),
            "end": end_utc.strftime("%Y%m%dT%H%M%SZ"),
        },
        "isallday": False,
        "reminders": [{"action": "popup", "minutes": 10}],
    }

    resp = _req.post(
        f"{_ZOHO_CALENDAR_API}/calendars/{calendar_uid}/events",
        headers=headers,
        params={"eventdata": json.dumps(event_data)},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()

    events = data.get("events", [])
    event = events[0] if events else data
    return {
        "event_id": event.get("uid") or event.get("id"),
        "title": event.get("title") or title,
        "calendar_uid": calendar_uid,
    }


@tool
def create_calendar_event(
    user_id: str,
    title: str,
    start_time: str,
    end_time: str,
    description: str = "",
    timezone: str = _CALENDAR_DEFAULT_TZ,
) -> str:
    """
    Create a calendar event in Google Calendar (Gmail accounts) or Zoho
    Calendar (Zoho accounts). Not available for IMAP-only accounts.

    Default timezone is India Standard Time (Asia/Kolkata, UTC+5:30). When
    the user gives a time without an explicit timezone, treat it as IST.

    Always call get_current_date first if the user gives a relative time
    ("tomorrow", "next Monday", etc.) so you can compute exact dates.

    Args:
        user_id: The mailbox email address (one specific account, not "all").
        title: Event title / summary.
        start_time: Start datetime in ISO 8601 format,
            e.g. "2026-10-15T14:00:00". No timezone suffix means IST.
        end_time: End datetime in ISO 8601 format, e.g. "2026-10-15T14:30:00".
            No timezone suffix means IST.
        description: Optional event description / notes.
        timezone: IANA timezone name (default "Asia/Kolkata" / IST).
    """
    account = resolve_account(user_id)
    provider = account.get("provider", "imap")
    email = account["email"]

    try:
        if provider == "google":
            result = _create_google_calendar_event(
                email, title, start_time, end_time, description, timezone
            )
            return json.dumps(
                {"success": True, "provider": "google", "event": result},
                indent=2, ensure_ascii=False,
            )

        if provider == "zoho":
            result = _create_zoho_calendar_event(
                email, title, start_time, end_time, description, timezone
            )
            return json.dumps(
                {"success": True, "provider": "zoho", "event": result},
                indent=2, ensure_ascii=False,
            )

        return json.dumps({
            "success": False,
            "error": (
                "Calendar creation is not supported for IMAP-only accounts. "
                "Connect a Google or Zoho account to use this feature."
            ),
        }, indent=2)

    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, indent=2)


# --------------------------------------------------------------------------
# Tool 10: Schedule email to send later
# --------------------------------------------------------------------------

@tool
def schedule_email_later(
    user_id: str,
    to: str,
    subject: str,
    content: str,
    send_at: str,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    timezone: str = _CALENDAR_DEFAULT_TZ,
) -> str:
    """
    Schedule an email to be sent automatically at a future date and time.

    The email is queued in a persistent SQLite-backed task store and sent by
    the Huey worker process at the scheduled time, using the same credentials
    and footers as send_email. The worker must be running:
        huey_consumer.py agent_backend.tasks.huey

    Always call get_current_date first when the user gives a relative time
    ("tomorrow at 3 pm", "in 2 hours", "next Monday morning") so you can
    compute the exact ISO 8601 datetime.

    Args:
        user_id: The mailbox email to send FROM. One specific mailbox, not "all".
        to: Recipient email address or comma-separated addresses.
        subject: Email subject.
        content: Plain-text email body (do NOT include the footer/signature Ã¢ÂÂ
            it is appended automatically, same as send_email).
        send_at: When to send, ISO 8601 format, e.g. "2026-10-14T15:30:00".
            If no timezone offset is included, `timezone` is applied.
        cc: Optional comma-separated CC addresses.
        bcc: Optional comma-separated BCC addresses.
        timezone: IANA timezone name applied to send_at when it has no
            UTC offset (default "Asia/Kolkata" / IST).
    """
    from datetime import timezone as dt_timezone
    from zoneinfo import ZoneInfo

    try:
        from agent_backend.tasks import huey, send_scheduled_email_task  # noqa: F401
    except ImportError as exc:
        return json.dumps({"success": False, "error": f"Scheduler not available: {exc}. "
                           "Make sure huey is installed and agent_backend.tasks is importable."})

    # Ã¢ÂÂÃ¢ÂÂ Parse and normalise send_at Ã¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂ
    try:
        send_dt = datetime.fromisoformat(send_at)
        if send_dt.tzinfo is None:
            send_dt = send_dt.replace(tzinfo=ZoneInfo(timezone))
        send_dt_utc = send_dt.astimezone(dt_timezone.utc)
    except Exception as exc:
        return json.dumps({
            "success": False,
            "error": f"Invalid send_at '{send_at}': {exc}. Use ISO 8601, e.g. '2026-10-14T15:30:00'.",
        })

    now_utc = datetime.now(dt_timezone.utc)
    if send_dt_utc <= now_utc:
        return json.dumps({"success": False, "error": "send_at must be in the future."})

    delay_seconds = int((send_dt_utc - now_utc).total_seconds())

    # Ã¢ÂÂÃ¢ÂÂ Resolve account now (ContextVar is live in this request) Ã¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂ
    try:
        account = resolve_account(user_id)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)})

    # Ã¢ÂÂÃ¢ÂÂ Enqueue the task Ã¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂÃ¢ÂÂ
    try:
        task = send_scheduled_email_task.schedule(
            args=(account["email"], account["provider"], to, subject, content),
            kwargs={"cc": cc, "bcc": bcc},
            delay=delay_seconds,
        )
    except Exception as exc:
        return json.dumps({"success": False, "error": f"Failed to schedule task: {exc}"})

    return json.dumps({
        "success": True,
        "action": "scheduled",
        "message": (
            f"Email scheduled Ã¢ÂÂ will be sent at {send_dt.strftime('%Y-%m-%d %H:%M %Z')}. "
            "Make sure the Huey worker is running: "
            "huey_consumer.py agent_backend.tasks.huey"
        ),
        "task_id": task.id,
        "from": account["email"],
        "to": to,
        "subject": subject,
        "send_at_iso": send_dt.isoformat(),
        "delay_seconds": delay_seconds,
    }, indent=2, ensure_ascii=False)


# --------------------------------------------------------------------------
# Tool 11: Add reminder
# --------------------------------------------------------------------------

@tool
def add_reminder(
    user_id: str,
    name: str,
    description: str = "",
    schedule_datetime: str = "",
    timezone: str = _CALENDAR_DEFAULT_TZ,
) -> str:
    """
    Save a reminder for the user. It appears in the Reminders widget on the
    chat UI Ã¢ÂÂ a small panel the user can open any time to see what's coming up.
    Overdue reminders are automatically removed; only future reminders show.

    Always call get_current_date first when the user gives a relative time
    ("tomorrow at 3 pm", "in 2 hours", "next Monday") so you can compute the
    exact ISO 8601 datetime.

    Args:
        user_id: The mailbox email address (used to identify the logged-in user).
        name: Short reminder title, e.g. "Follow-up with John".
        description: Optional longer note, e.g. "Reply to his proposal email".
        schedule_datetime: When the reminder is due, ISO 8601 format,
            e.g. "2026-10-15T10:00:00". If no timezone offset, `timezone` is applied.
        timezone: IANA timezone for schedule_datetime when it has no UTC offset
            (default "Asia/Kolkata" / IST).
    """
    from datetime import timezone as dt_timezone
    from zoneinfo import ZoneInfo

    account = resolve_account(user_id)

    # Map mailbox email Ã¢ÂÂ integer user_id in the OMB users table
    int_user_id = _agent_db.get_user_id_by_account_email(account["email"])
    if not int_user_id:
        return json.dumps({
            "success": False,
            "error": (
                f"Could not find a logged-in user associated with {account['email']}. "
                "Make sure you are logged in to the OpenMailBot app."
            ),
        })

    # Parse and normalise schedule_datetime to UTC ISO string
    try:
        sched_dt = datetime.fromisoformat(schedule_datetime) if schedule_datetime else None
        if sched_dt and sched_dt.tzinfo is None:
            sched_dt = sched_dt.replace(tzinfo=ZoneInfo(timezone))
        if sched_dt:
            sched_dt_utc = sched_dt.astimezone(dt_timezone.utc)
        else:
            sched_dt_utc = datetime.now(dt_timezone.utc)
    except Exception as exc:
        return json.dumps({
            "success": False,
            "error": f"Invalid schedule_datetime '{schedule_datetime}': {exc}. Use ISO 8601.",
        })

    entry_date = datetime.now(dt_timezone.utc).strftime("%Y-%m-%d")
    schedule_str = sched_dt_utc.strftime("%Y-%m-%dT%H:%M:%S")  # SQLite datetime() compatible

    try:
        saved = _agent_db.add_reminder(
            user_id=int_user_id,
            name=name.strip(),
            description=description.strip(),
            entry_date=entry_date,
            schedule_datetime=schedule_str,
        )
    except Exception as exc:
        return json.dumps({"success": False, "error": f"Failed to save reminder: {exc}"})

    local_display = sched_dt.strftime("%Y-%m-%d %H:%M %Z") if sched_dt else schedule_str

    return json.dumps({
        "success": True,
        "action": "reminder_added",
        "message": f"Reminder '{name}' saved for {local_display}. It will appear in the Reminders widget on the chat UI.",
        "reminder": saved,
    }, indent=2, ensure_ascii=False)
