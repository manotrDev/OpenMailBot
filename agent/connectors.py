"""
agent/connectors.py
=======================================================================
Mailbox routing + the Gmail API and Zoho Mail API connectors used by the
tools in agent/tool.py.

Which mailbox(es) a tool call touches
-------------------------------------
agent_backend/main.py puts the accounts the user picked in the chat UI into
a context variable (use_accounts) before running the agent:

  - one account                -> [{"email": ..., "provider": "google"}]
  - the "All inboxes" option   -> every account the user has connected

Tools keep taking `user_id`; resolve_accounts(user_id) maps it onto that
list: a mailbox email picks that account, "all" picks every account. A
user_id outside the list is refused, so the model can't reach mailboxes the
logged-in user didn't select. When nothing is set (agent/chatagent.py run
standalone) user_id is treated as an IMAP mailbox, i.e. the old behaviour.

IMAP accounts keep using the IMAP code in agent/tool.py. Google and Zoho
accounts get a GmailConnector / ZohoConnector from get_connector(); both
expose the same methods so the tools can treat them alike:

  list_folders() / get_emails(...) / count(folder) / send(...) / draft(...)
  get_message(message_id, folder) / find_delete_candidates(...) /
  delete(candidates)

Folder names: "INBOX", "Sent", "Drafts", "Trash", "Spam" and "ALL" work for
every provider (including IMAP-style names like "[Gmail]/Sent Mail"); any
other name is matched against the provider's own labels / folders.
=======================================================================
"""

import base64
import email
import html
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Dict, List, Optional

import requests

from agent.mail_utils import (
    clean_email_body,
    decode_header_value,
    extract_new_content,
    get_email_body,
)
from agent.original_render import sanitize_email_html

ALL_ACCOUNTS = "all"
_ALL_ALIASES = {"all", "all inboxes", "all_inboxes", "*"}

_active_accounts: ContextVar[Optional[List[Dict]]] = ContextVar("active_accounts", default=None)


# ============================================================
# ACCOUNT ROUTING
# ============================================================

@contextmanager
def use_accounts(accounts: List[Dict]):
    """Make `accounts` ([{"email", "provider"}, ...]) the mailboxes tools may use."""
    token = _active_accounts.set(_dedupe(accounts))
    try:
        yield
    finally:
        _active_accounts.reset(token)


def _dedupe(accounts: List[Dict]) -> List[Dict]:
    """One entry per email; an OAuth connection wins over IMAP for the same mailbox."""
    by_email: Dict[str, Dict] = {}
    for acc in accounts:
        key = acc["email"].lower()
        if key not in by_email or by_email[key]["provider"] == "imap":
            by_email[key] = {"email": acc["email"], "provider": acc["provider"]}
    return list(by_email.values())


def is_all(user_id: str) -> bool:
    return (user_id or "").strip().lower() in _ALL_ALIASES


def resolve_accounts(user_id: str) -> List[Dict]:
    active = _active_accounts.get()

    if active is None:
        if is_all(user_id):
            raise ValueError("'all' needs the account list from the chat backend; pass a mailbox email.")
        return [{"email": user_id, "provider": "imap"}]

    if is_all(user_id):
        return active

    wanted = (user_id or "").strip().lower()
    match = [a for a in active if a["email"].lower() == wanted]
    if not match:
        names = ", ".join(a["email"] for a in active)
        raise ValueError(f"'{user_id}' is not a selected mailbox. Use one of: {names}" + (", or 'all'" if len(active) > 1 else ""))
    return match


def resolve_account(user_id: str) -> Dict:
    """Exactly one mailbox, for tools that act on a single account (send, delete, ...)."""
    accounts = resolve_accounts(user_id)
    if len(accounts) > 1:
        names = ", ".join(f"{a['email']} ({a['provider']})" for a in accounts)
        raise ValueError(
            "This action needs one specific mailbox, not all inboxes. Ask the user which "
            f"account to use, then pass its email as user_id. Connected: {names}"
        )
    return accounts[0]


def get_connector(account: Dict):
    """GmailConnector / ZohoConnector for OAuth accounts, None for IMAP."""
    if account["provider"] == "google":
        return GmailConnector(account["email"])
    if account["provider"] == "zoho":
        return ZohoConnector(account["email"])
    return None


# ============================================================
# SHARED HELPERS
# ============================================================

FOLDER_ALIASES = {
    "inbox": "inbox",
    "sent": "sent", "sent mail": "sent", "sent items": "sent", "sent messages": "sent",
    "[gmail]/sent mail": "sent", "[google mail]/sent mail": "sent",
    "drafts": "drafts", "draft": "drafts", "[gmail]/drafts": "drafts", "[google mail]/drafts": "drafts",
    "trash": "trash", "bin": "trash", "deleted items": "trash", "deleted messages": "trash",
    "[gmail]/trash": "trash", "[gmail]/bin": "trash",
    "spam": "spam", "junk": "spam", "junk e-mail": "spam", "[gmail]/spam": "spam",
    "starred": "starred", "[gmail]/starred": "starred",
    "important": "important", "[gmail]/important": "important",
    "all": "all", "all mail": "all", "[gmail]/all mail": "all",
}


def _canonical_folder(folder: Optional[str]) -> Optional[str]:
    return FOLDER_ALIASES.get((folder or "INBOX").strip().lower())


def _parse_date(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d")


def _clean_body(text: str) -> str:
    return extract_new_content(clean_email_body(text))


def _html_to_text(content: str) -> str:
    """Keep line breaks before clean_email_body strips the tags."""
    content = re.sub(r"<br\s*/?>", "\n", content or "", flags=re.IGNORECASE)
    content = re.sub(r"</(p|div|tr|li|h\d)>", "\n", content, flags=re.IGNORECASE)
    return content


def _build_mime(sender: str, to: str, subject: str, content: str, cc: Optional[str], bcc: Optional[str],
                 attachments: Optional[List[Dict]] = None, html_content: Optional[str] = None,
                 extra_headers: Optional[Dict[str, str]] = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    for header, value in (extra_headers or {}).items():
        msg[header] = value
    msg["To"] = to
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg.set_content(content)
    if html_content:
        msg.add_alternative(html_content, subtype="html")
    add_attachments(msg, attachments)
    return msg


def add_attachments(msg: EmailMessage, attachments: Optional[List[Dict]]) -> List[str]:
    """
    Attach each {"filename", "content_type", "content_base64"} entry to
    `msg`. Returns the list of filenames actually attached.
    Raises ValueError for empty or undecodable attachment data so the
    error surfaces to the user instead of silently dropping the file.
    """
    attached_filenames = []
    for att in attachments or []:
        filename = (att or {}).get("filename") or "attachment"
        content_type = (att or {}).get("content_type") or "application/octet-stream"
        b64_data = (att or {}).get("content_base64") or ""
        if not b64_data.strip():
            raise ValueError(
                f"Attachment '{filename}' has no data. "
                "Re-attach the file and try again."
            )
        try:
            data = base64.b64decode(b64_data)
        except Exception:
            raise ValueError(
                f"Attachment '{filename}' could not be decoded. "
                "Re-attach the file and try again."
            )
        if not data:
            raise ValueError(
                f"Attachment '{filename}' is empty (0 bytes). "
                "Re-attach the file and try again."
            )

        if "/" in content_type:
            maintype, subtype = content_type.split("/", 1)
        else:
            maintype, subtype = "application", "octet-stream"

        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
        attached_filenames.append(filename)

    return attached_filenames


# ============================================================
# GMAIL (Gmail REST API, OAuth tokens from agent_backend)
# ============================================================

GMAIL_SYSTEM_LABELS = {
    "inbox": "INBOX", "sent": "SENT", "drafts": "DRAFT", "trash": "TRASH",
    "spam": "SPAM", "starred": "STARRED", "important": "IMPORTANT",
}
GMAIL_DELETE_SCAN_LIMIT = 500

# Gmail system label ids -> the chip the UI shows. None = not worth showing
# (INBOX is implied by the folder, UNREAD is shown as its own flag).
GMAIL_LABEL_DISPLAY = {
    "INBOX": None, "UNREAD": None, "CHAT": None, "CATEGORY_PERSONAL": None,
    "SENT": "Sent", "DRAFT": "Draft", "TRASH": "Trash", "SPAM": "Spam",
    "STARRED": "Starred", "IMPORTANT": "Important",
    "CATEGORY_SOCIAL": "Social", "CATEGORY_PROMOTIONS": "Promotions",
    "CATEGORY_UPDATES": "Updates", "CATEGORY_FORUMS": "Forums",
}


class GmailConnector:
    provider = "google"

    def __init__(self, email_address: str):
        self.email = email_address
        self._service = None
        self._label_names: Optional[Dict[str, str]] = None

    @property
    def service(self):
        if self._service is None:
            from googleapiclient.discovery import build
            from agent_backend.providers import get_valid_google_credentials

            creds = get_valid_google_credentials(self.email)
            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    # ---------- folders / labels ----------

    def _labels(self) -> List[Dict]:
        return self.service.users().labels().list(userId="me").execute().get("labels", [])

    def _label_id(self, folder: Optional[str]) -> Optional[str]:
        """Gmail label id for `folder`; None means all mail (spam/trash excluded)."""
        canonical = _canonical_folder(folder)
        if canonical == "all":
            return None
        if canonical in GMAIL_SYSTEM_LABELS:
            return GMAIL_SYSTEM_LABELS[canonical]

        wanted = (folder or "").strip().lower()
        for label in self._labels():
            if label["name"].lower() == wanted or label["id"].lower() == wanted:
                return label["id"]
        raise ValueError(f"Gmail label '{folder}' not found for {self.email}. Call list_email_folders to see labels.")

    def list_folders(self) -> List[str]:
        return sorted(label["name"] for label in self._labels())

    def display_labels(self, label_ids: List[str]) -> List[str]:
        """Human-readable label names for a message's labelIds (one labels.list per connector)."""
        if self._label_names is None:
            try:
                self._label_names = {l["id"]: l["name"] for l in self._labels()}
            except Exception:
                self._label_names = {}
        out = []
        for lid in label_ids or []:
            if lid in GMAIL_LABEL_DISPLAY:
                name = GMAIL_LABEL_DISPLAY[lid]
            else:
                name = self._label_names.get(lid, lid)
            if name and name not in out:
                out.append(name)
        return out

    # ---------- search ----------

    @staticmethod
    def _query(from_date=None, to_date=None, from_email=None, to_email=None, subject=None, unread_only=False) -> str:
        parts = []
        if from_date:
            parts.append("after:" + _parse_date(from_date).strftime("%Y/%m/%d"))
        if to_date:
            parts.append("before:" + (_parse_date(to_date) + timedelta(days=1)).strftime("%Y/%m/%d"))
        if from_email:
            parts.append(f'from:"{from_email}"')
        if to_email:
            parts.append(f'to:"{to_email}"')
        if subject:
            parts.append(f'subject:"{subject}"')
        if unread_only:
            parts.append("is:unread")
        return " ".join(parts)

    def _list_ids(self, query: str, label_id: Optional[str], limit: int) -> List[str]:
        ids: List[str] = []
        page_token = None
        while len(ids) < limit:
            kwargs = {"userId": "me", "maxResults": min(500, limit - len(ids))}
            if query:
                kwargs["q"] = query
            if label_id:
                kwargs["labelIds"] = [label_id]
            if label_id in ("TRASH", "SPAM"):
                kwargs["includeSpamTrash"] = True
            if page_token:
                kwargs["pageToken"] = page_token

            resp = self.service.users().messages().list(**kwargs).execute()
            ids.extend(m["id"] for m in resp.get("messages", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return ids[:limit]

    def _get_parsed(self, message_id: str):
        raw = self.service.users().messages().get(userId="me", id=message_id, format="raw").execute()
        return email.message_from_bytes(base64.urlsafe_b64decode(raw["raw"]))

    def _to_result(self, message_id: str, folder: str) -> Dict:
        raw = self.service.users().messages().get(userId="me", id=message_id, format="raw").execute()
        msg = email.message_from_bytes(base64.urlsafe_b64decode(raw["raw"]))
        label_ids = raw.get("labelIds") or []
        return {
            "id": message_id,
            "folder": folder,
            "thread_id": raw.get("threadId"),
            "from": decode_header_value(msg.get("From")),
            "to": decode_header_value(msg.get("To")),
            "cc": decode_header_value(msg.get("Cc")),
            "subject": decode_header_value(msg.get("Subject")),
            "date": msg.get("Date"),
            "unread": "UNREAD" in label_ids,
            "labels": self.display_labels(label_ids),
            "body": _clean_body(get_email_body(msg)),
        }

    def get_emails(self, folder="INBOX", from_date=None, to_date=None, from_email=None,
                   to_email=None, subject=None, unread_only=False, limit=20) -> List[Dict]:
        label_id = self._label_id(folder)
        query = self._query(from_date, to_date, from_email, to_email, subject, unread_only)
        return [self._to_result(mid, folder) for mid in self._list_ids(query, label_id, limit)]

    def get_message(self, message_id: str, folder: str = "INBOX") -> Dict:
        msg = self._get_parsed(message_id)
        return {
            "from": decode_header_value(msg.get("From")),
            "to": decode_header_value(msg.get("To")),
            "subject": decode_header_value(msg.get("Subject")),
            "date": msg.get("Date", ""),
            "body": clean_email_body(get_email_body(msg)),
        }

    def count(self, folder: str) -> Dict:
        label_id = self._label_id(folder)
        if label_id is None:
            total = self.service.users().getProfile(userId="me").execute().get("messagesTotal", 0)
        else:
            total = self.service.users().labels().get(userId="me", id=label_id).execute().get("messagesTotal", 0)
        return {"folder": folder, "total_emails": total}

    # ---------- send / draft ----------

    def _raw(self, to, subject, content, cc, bcc, attachments=None, html_content=None, extra_headers=None) -> str:
        msg = _build_mime(self.email, to, subject, content, cc, bcc, attachments, html_content, extra_headers)
        return base64.urlsafe_b64encode(msg.as_bytes()).decode()

    def _reply_context(self, message_id: str):
        """(threadId, In-Reply-To/References headers) for replying to a Gmail message id."""
        meta = self.service.users().messages().get(
            userId="me", id=message_id, format="metadata",
            metadataHeaders=["Message-ID", "References"],
        ).execute()
        headers = {h["name"].lower(): h["value"] for h in meta.get("payload", {}).get("headers", [])}
        extra = {}
        mid = (headers.get("message-id") or "").strip()
        if mid:
            refs = (headers.get("references") or "").split()
            if mid not in refs:
                refs.append(mid)
            extra = {"In-Reply-To": mid, "References": " ".join(refs)}
        return meta.get("threadId"), extra

    def send(self, to, subject, content, cc=None, bcc=None, attachments=None, html_content=None,
             reply_to_message_id=None, reply_to_folder=None) -> Dict:
        thread_id, extra = (None, None)
        if reply_to_message_id:
            thread_id, extra = self._reply_context(reply_to_message_id)
        body = {"raw": self._raw(to, subject, content, cc, bcc, attachments, html_content, extra)}
        if thread_id:
            body["threadId"] = thread_id
        sent = self.service.users().messages().send(userId="me", body=body).execute()
        return {"message_id": sent.get("id"), "threaded": bool(thread_id)}

    def draft(self, to, subject, content, cc=None, bcc=None, attachments=None, html_content=None,
              reply_to_message_id=None, reply_to_folder=None) -> Dict:
        thread_id, extra = (None, None)
        if reply_to_message_id:
            # Gmail threads a draft only with threadId + matching reply headers.
            thread_id, extra = self._reply_context(reply_to_message_id)
        message = {"raw": self._raw(to, subject, content, cc, bcc, attachments, html_content, extra)}
        if thread_id:
            message["threadId"] = thread_id
        draft = self.service.users().drafts().create(userId="me", body={"message": message}).execute()
        return {
            "draft_id": draft.get("id"),
            "message_id": (draft.get("message") or {}).get("id"),
            "thread_id": (draft.get("message") or {}).get("threadId"),
            "folder": "Drafts",
            "threaded": bool(thread_id),
        }

    # ---------- open original ----------

    def get_original(self, message_id: str):
        """Parsed email.message.Message -- rendered by agent/original_render.py."""
        return self._get_parsed(message_id)

    # ---------- delete ----------

    @staticmethod
    def _max_attachment_kb(payload: Dict) -> float:
        largest = 0
        stack = [payload]
        while stack:
            part = stack.pop()
            if part.get("filename"):
                largest = max(largest, part.get("body", {}).get("size", 0))
            stack.extend(part.get("parts", []) or [])
        return largest / 1024.0

    def find_delete_candidates(self, folder, from_email, to_email, start_date, end_date,
                               attachment_size_kb: Optional[float]) -> List[Dict]:
        label_id = self._label_id(folder)
        query = self._query(start_date, end_date, from_email or None, to_email or None)
        if attachment_size_kb is not None:
            query += " has:attachment"

        candidates = []
        for mid in self._list_ids(query, label_id, GMAIL_DELETE_SCAN_LIMIT):
            msg = self.service.users().messages().get(userId="me", id=mid, format="full").execute()
            payload = msg.get("payload", {})
            headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
            max_kb = self._max_attachment_kb(payload)

            if attachment_size_kb is not None and max_kb <= attachment_size_kb:
                continue

            candidates.append({
                "folder": folder,
                "message_id": mid,
                "from": headers.get("from", ""),
                "to": headers.get("to", ""),
                "subject": headers.get("subject", "(No Subject)"),
                "date": headers.get("date", ""),
                "max_attachment_size_kb": round(max_kb, 2),
            })
        return candidates

    def trash_message(self, message_id: str, folder: Optional[str] = None) -> Dict:
        """Move one message to Gmail Trash (recoverable for 30 days)."""
        self.service.users().messages().trash(userId="me", id=message_id).execute()
        return {"moved_to": "Trash"}

    def delete(self, candidates: List[Dict]) -> int:
        """Moves to Gmail Trash (the gmail.modify scope can't hard-delete)."""
        deleted = 0
        for c in candidates:
            self.service.users().messages().trash(userId="me", id=c["message_id"]).execute()
            deleted += 1
        return deleted


# ============================================================
# ZOHO (Zoho Mail REST API, OAuth tokens from agent_backend)
# ============================================================

ZOHO_FOLDER_TYPES = {"inbox": "inbox", "sent": "sent", "drafts": "drafts", "trash": "trash", "spam": "spam"}
ZOHO_PAGE_SIZE = 200
ZOHO_MAX_SCAN = 2000      # messages scanned per folder when filtering client-side
ZOHO_COUNT_MAX = 10000


class ZohoConnector:
    provider = "zoho"

    def __init__(self, email_address: str):
        self.email = email_address
        self._token = None
        self._account_id = None
        self._folders = None

    # ---------- HTTP ----------

    def _request(self, method: str, path: str, **kwargs):
        from agent_backend.providers import (
            HTTP_TIMEOUT, ZOHO_MAIL_API_BASE, get_valid_zoho_access_token, zoho_headers,
        )

        if self._token is None:
            self._token, self._account_id = get_valid_zoho_access_token(self.email)

        resp = requests.request(
            method,
            f"{ZOHO_MAIL_API_BASE}/accounts/{self._account_id}{path}",
            headers=zoho_headers(self._token),
            timeout=HTTP_TIMEOUT,
            **kwargs,
        )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400:
            raise RuntimeError(f"Zoho API {method} {path} failed ({resp.status_code}): {data.get('data') or data}")
        return data.get("data")

    # ---------- folders ----------

    def _all_folders(self) -> List[Dict]:
        if self._folders is None:
            self._folders = self._request("GET", "/folders") or []
        return self._folders

    def _folder(self, folder: Optional[str]) -> Optional[Dict]:
        """Zoho folder record for `folder`; None means every folder (except trash/spam)."""
        canonical = _canonical_folder(folder)
        if canonical == "all":
            return None

        folders = self._all_folders()
        if canonical in ZOHO_FOLDER_TYPES:
            for f in folders:
                if (f.get("folderType") or "").lower() == ZOHO_FOLDER_TYPES[canonical]:
                    return f

        wanted = (folder or "").strip().strip("/").lower()
        for f in folders:
            if (f.get("folderName") or "").lower() == wanted or (f.get("path") or "").strip("/").lower() == wanted:
                return f
        raise ValueError(f"Zoho folder '{folder}' not found for {self.email}. Call list_email_folders to see folders.")

    def _target_folders(self, folder: Optional[str]) -> List[Dict]:
        f = self._folder(folder)
        if f is not None:
            return [f]
        return [f for f in self._all_folders() if (f.get("folderType") or "").lower() not in ("trash", "spam")]

    def list_folders(self) -> List[str]:
        return [f.get("path") or f.get("folderName") for f in self._all_folders()]

    # ---------- listing ----------

    def _iter_messages(self, folder: Dict, status: str = "all", stop_before_ms: Optional[int] = None,
                       max_scan: int = ZOHO_MAX_SCAN):
        """Newest-first messages of one folder, paged."""
        start, scanned = 1, 0
        while scanned < max_scan:
            page = self._request("GET", "/messages/view", params={
                "folderId": folder["folderId"], "start": start, "limit": ZOHO_PAGE_SIZE,
                "status": status, "includeto": "true",
            }) or []
            for m in page:
                yield m
            scanned += len(page)
            if len(page) < ZOHO_PAGE_SIZE:
                break
            if stop_before_ms and int(page[-1].get("receivedTime") or 0) < stop_before_ms:
                break
            start += ZOHO_PAGE_SIZE

    @staticmethod
    def _date_range_ms(from_date, to_date):
        start = int(_parse_date(from_date).timestamp() * 1000) if from_date else None
        end = int((_parse_date(to_date) + timedelta(days=1)).timestamp() * 1000) if to_date else None
        return start, end

    @staticmethod
    def _matches(m: Dict, start_ms, end_ms, from_email, to_email, subject) -> bool:
        received = int(m.get("receivedTime") or 0)
        if start_ms and received < start_ms:
            return False
        if end_ms and received >= end_ms:
            return False
        if from_email and from_email.lower() not in html.unescape(f"{m.get('fromAddress', '')} {m.get('sender', '')}").lower():
            return False
        if to_email and to_email.lower() not in html.unescape(f"{m.get('toAddress', '')} {m.get('ccAddress', '')}").lower():
            return False
        if subject and subject.lower() not in (m.get("subject") or "").lower():
            return False
        return True

    def _search(self, folder, from_date=None, to_date=None, from_email=None, to_email=None,
                subject=None, unread_only=False, limit=20) -> List[tuple]:
        """[(folder_record, message_summary)] newest first, across target folders."""
        start_ms, end_ms = self._date_range_ms(from_date, to_date)
        found = []
        for f in self._target_folders(folder):
            hits = 0
            for m in self._iter_messages(f, "unread" if unread_only else "all", start_ms):
                if self._matches(m, start_ms, end_ms, from_email, to_email, subject):
                    found.append((f, m))
                    hits += 1
                    if hits >= limit:
                        break
        found.sort(key=lambda fm: int(fm[1].get("receivedTime") or 0), reverse=True)
        return found[:limit]

    @staticmethod
    def _date_str(m: Dict) -> str:
        ms = int(m.get("receivedTime") or 0)
        return format_datetime(datetime.fromtimestamp(ms / 1000, tz=timezone.utc)) if ms else ""

    def _content(self, folder_id: str, message_id: str) -> str:
        data = self._request("GET", f"/folders/{folder_id}/messages/{message_id}/content") or {}
        return _html_to_text(data.get("content", ""))

    def get_emails(self, folder="INBOX", from_date=None, to_date=None, from_email=None,
                   to_email=None, subject=None, unread_only=False, limit=20) -> List[Dict]:
        results = []
        for f, m in self._search(folder, from_date, to_date, from_email, to_email, subject, unread_only, limit):
            results.append({
                "id": str(m.get("messageId")),
                "folder": f.get("path") or f.get("folderName"),
                "from": html.unescape(m.get("fromAddress") or m.get("sender") or ""),
                "to": html.unescape(m.get("toAddress") or ""),
                "subject": m.get("subject", ""),
                "date": self._date_str(m),
                "body": _clean_body(self._content(f["folderId"], m.get("messageId"))),
            })
        return results

    def get_message(self, message_id: str, folder: str = "INBOX") -> Dict:
        f = self._folder(folder)
        if f is None:
            raise ValueError("Pass the message's real folder (from get_email_imap's 'folder' field), not ALL.")
        details = self._request("GET", f"/folders/{f['folderId']}/messages/{message_id}/details") or {}
        return {
            "from": html.unescape(details.get("fromAddress") or details.get("sender") or ""),
            "to": html.unescape(details.get("toAddress") or ""),
            "subject": details.get("subject", ""),
            "date": self._date_str(details),
            "body": clean_email_body(self._content(f["folderId"], message_id)),
        }

    def count(self, folder: str) -> Dict:
        total, capped = 0, False
        for f in self._target_folders(folder):
            for _ in self._iter_messages(f, max_scan=ZOHO_COUNT_MAX):
                total += 1
            if total >= ZOHO_COUNT_MAX:
                capped = True
        result = {"folder": folder, "total_emails": total}
        if capped:
            result["note"] = f"Counting stopped at {ZOHO_COUNT_MAX}+ messages per folder."
        return result

    # ---------- send / draft ----------

    def _message_body(self, to, subject, content, cc, bcc, attachments=None, html_content=None) -> Dict:
        body = {
            "fromAddress": self.email, "toAddress": to, "subject": subject,
            "content": html_content if html_content else content,
            "mailFormat": "html" if html_content else "plaintext",
        }
        if cc:
            body["ccAddress"] = cc
        if bcc:
            body["bccAddress"] = bcc
        if attachments:
            body["attachments"] = attachments
        return body

    def _ensure_token(self):
        if self._token is None:
            from agent_backend.providers import get_valid_zoho_access_token
            self._token, self._account_id = get_valid_zoho_access_token(self.email)

    def _upload_attachment(self, filename: str, content_type: str, data: bytes) -> Dict:
        """
        Best-effort: Zoho requires uploading an attachment before it can be
        referenced on a send/draft call -- per Zoho Mail API's "Upload
        Attachment" endpoint. Unverified against a live Zoho account; the
        response shape may need adjusting once tried for real.
        """
        from agent_backend.providers import HTTP_TIMEOUT, ZOHO_MAIL_API_BASE

        self._ensure_token()
        resp = requests.post(
            f"{ZOHO_MAIL_API_BASE}/accounts/{self._account_id}/messages/attachments",
            params={"fileName": filename, "isInline": "false"},
            headers={
                "Authorization": f"Zoho-oauthtoken {self._token}",
                "Content-Type": content_type or "application/octet-stream",
            },
            data=data,
            timeout=HTTP_TIMEOUT,
        )
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if resp.status_code >= 400:
            raise RuntimeError(f"Zoho attachment upload failed ({resp.status_code}): {payload}")
        info = payload.get("data")
        return (info[0] if isinstance(info, list) and info else info) or {}

    def _upload_attachments(self, attachments: Optional[List[Dict]]) -> List[Dict]:
        """Uploads each {"filename","content_type","content_base64"} entry
        and returns the Zoho attachment refs to put on the message body.
        Entries that fail to upload are skipped (best-effort)."""
        uploaded = []
        for att in attachments or []:
            filename = (att or {}).get("filename") or "attachment"
            content_type = (att or {}).get("content_type") or "application/octet-stream"
            try:
                data = base64.b64decode((att or {}).get("content_base64") or "")
            except Exception:
                continue
            if not data:
                continue
            try:
                info = self._upload_attachment(filename, content_type, data)
            except Exception:
                continue
            if info:
                uploaded.append({
                    "storeName": info.get("storeName"),
                    "attachmentPath": info.get("attachmentPath"),
                    "attachmentName": info.get("attachmentName") or filename,
                })
        return uploaded

    def send(self, to, subject, content, cc=None, bcc=None, attachments=None, html_content=None,
             reply_to_message_id=None, reply_to_folder=None) -> Dict:
        uploaded = self._upload_attachments(attachments)
        body = self._message_body(to, subject, content, cc, bcc, uploaded, html_content)
        if reply_to_message_id:
            # Zoho's reply endpoint sends the message inside the original's thread.
            body["action"] = "reply"
            data = self._request_or_value_error("POST", f"/messages/{reply_to_message_id}", json=body) or {}
            return {"message_id": data.get("messageId"), "threaded": True}
        data = self._request("POST", "/messages", json=body) or {}
        return {"message_id": data.get("messageId"), "threaded": False}

    def draft(self, to, subject, content, cc=None, bcc=None, attachments=None, html_content=None,
              reply_to_message_id=None, reply_to_folder=None) -> Dict:
        uploaded = self._upload_attachments(attachments)
        body = self._message_body(to, subject, content, cc, bcc, uploaded, html_content)
        body["mode"] = "draft"
        if reply_to_message_id:
            # A reply draft is threaded via the original's Message-ID / References.
            body.update(self._reply_headers(reply_to_message_id, reply_to_folder))
        data = self._request("POST", "/messages", json=body) or {}
        return {"draft_id": data.get("messageId"), "folder": "Drafts", "threaded": bool(reply_to_message_id)}

    def _request_or_value_error(self, method: str, path: str, **kwargs):
        """_request, but API failures surface to the agent as a tool error message."""
        try:
            return self._request(method, path, **kwargs)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc

    def _reply_headers(self, message_id: str, folder: Optional[str]) -> Dict[str, str]:
        """{"inReplyTo", "refHeader"} for a draft replying to `message_id`."""
        f = self._folder(folder or "INBOX")
        if f is None:
            raise ValueError("Pass the original email's real folder (reply_to_folder), not ALL.")
        data = self._request_or_value_error(
            "GET", f"/folders/{f['folderId']}/messages/{message_id}/header", params={"raw": "true"}
        ) or {}
        raw = data.get("headerContent") or ""
        if isinstance(raw, dict):  # raw=false shape: {name: [values]}
            lowered = {k.lower(): v for k, v in raw.items()}
            mid = ((lowered.get("message-id") or [""])[0] or "").strip()
            refs = " ".join(lowered.get("references") or []).split()
        else:
            parsed = email.message_from_string(raw.strip() + "\n\n")
            mid = (parsed.get("Message-ID") or "").strip()
            refs = (parsed.get("References") or "").split()
        if not mid:
            raise ValueError("Could not read the original email's Message-ID from Zoho, so the reply can't be threaded.")
        if mid not in refs:
            refs.append(mid)
        return {"inReplyTo": mid, "refHeader": " ".join(refs)}

    # ---------- open original ----------

    def _download_attachment(self, folder_id: str, message_id: str, attachment_id: str) -> bytes:
        """Best-effort: Zoho's attachment-download endpoint; unverified
        against a live account."""
        from agent_backend.providers import HTTP_TIMEOUT, ZOHO_MAIL_API_BASE

        self._ensure_token()
        resp = requests.get(
            f"{ZOHO_MAIL_API_BASE}/accounts/{self._account_id}/folders/{folder_id}/messages/{message_id}/attachments/{attachment_id}",
            headers={"Authorization": f"Zoho-oauthtoken {self._token}"},
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Zoho attachment download failed ({resp.status_code})")
        return resp.content

    def get_original(self, message_id: str, folder: str) -> Dict:
        """
        Fields for agent/original_render.py's render_email_page(). Zoho's
        API gives HTML/plain content (not raw MIME) and no inline cid:
        resolution -- only real attachments are listed, as downloadable
        data-URI links.
        """
        f = self._folder(folder)
        if f is None:
            raise ValueError("Pass the message's real folder (from get_email_imap's 'folder' field), not ALL.")

        details = self._request("GET", f"/folders/{f['folderId']}/messages/{message_id}/details") or {}
        raw_content = self._request("GET", f"/folders/{f['folderId']}/messages/{message_id}/content") or {}
        body_html, _ = sanitize_email_html(raw_content.get("content", ""))

        attachments: List[Dict] = []
        info = self._request("GET", f"/folders/{f['folderId']}/messages/{message_id}/attachmentinfo") or {}
        for a in (info.get("attachments", []) if isinstance(info, dict) else []):
            attachment_id = a.get("attachmentId") or a.get("storeName")
            try:
                data = self._download_attachment(f["folderId"], message_id, attachment_id)
            except Exception:
                continue
            if not data:
                continue
            filename = a.get("attachmentName") or "attachment"
            content_type = a.get("attachmentType") or "application/octet-stream"
            b64 = base64.b64encode(data).decode("ascii")
            attachments.append({
                "filename": filename,
                "content_type": content_type,
                "size_kb": round(len(data) / 1024, 1),
                "data_uri": f"data:{content_type};base64,{b64}",
            })

        return {
            "subject": details.get("subject") or "(No subject)",
            "sender": html.unescape(details.get("fromAddress") or details.get("sender") or ""),
            "recipient": html.unescape(details.get("toAddress") or ""),
            "cc": html.unescape(details.get("ccAddress") or ""),
            "date": self._date_str(details),
            "body_html": body_html,
            "attachments": attachments,
        }

    # ---------- delete ----------

    def _max_attachment_kb(self, folder_id: str, message_id: str) -> float:
        data = self._request("GET", f"/folders/{folder_id}/messages/{message_id}/attachmentinfo") or {}
        sizes = [int(a.get("attachmentSize") or 0) for a in data.get("attachments", [])]
        return max(sizes, default=0) / 1024.0

    def find_delete_candidates(self, folder, from_email, to_email, start_date, end_date,
                               attachment_size_kb: Optional[float]) -> List[Dict]:
        candidates = []
        for f, m in self._search(folder, start_date, end_date, from_email or None, to_email or None,
                                 limit=ZOHO_MAX_SCAN):
            max_kb = 0.0
            if str(m.get("hasAttachment")) in ("1", "true", "True"):
                max_kb = self._max_attachment_kb(f["folderId"], m.get("messageId"))
            if attachment_size_kb is not None and max_kb <= attachment_size_kb:
                continue

            candidates.append({
                "folder": f.get("path") or f.get("folderName"),
                "folder_id": f["folderId"],
                "message_id": str(m.get("messageId")),
                "from": html.unescape(m.get("fromAddress") or m.get("sender") or ""),
                "to": html.unescape(m.get("toAddress") or ""),
                "subject": m.get("subject", "(No Subject)"),
                "date": self._date_str(m),
                "max_attachment_size_kb": round(max_kb, 2),
            })
        return candidates

    def trash_message(self, message_id: str, folder: Optional[str]) -> Dict:
        """Delete one message (Zoho moves it to Trash). `folder` must be its real folder, not ALL."""
        f = self._folder(folder)
        if f is None:
            raise ValueError("Pass the message's real folder, not ALL.")
        self._request("DELETE", f"/folders/{f['folderId']}/messages/{message_id}")
        return {"moved_to": "Trash"}

    def delete(self, candidates: List[Dict]) -> int:
        deleted = 0
        for c in candidates:
            self._request("DELETE", f"/folders/{c['folder_id']}/messages/{c['message_id']}")
            deleted += 1
        return deleted
