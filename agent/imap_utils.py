"""
agent/imap_utils.py
=======================================================================
IMAP folder resolution and message lookup shared by the chat agent's
IMAP tools (agent/tool.py) and agent_backend/main.py's "open original".

Two problems this exists to solve:

1. Folder names. The agent asks for "Sent", "Drafts", "ALL"; Gmail calls
   them "[Gmail]/Sent Mail", "[Gmail]/Drafts", "[Gmail]/All Mail", and the
   names are localised ("[Gmail]/Brouillons"). We resolve through the
   RFC 6154 SPECIAL-USE flags (\\Sent, \\Drafts, \\All, ...) first, then by
   name, and always quote the mailbox when selecting it.

2. Message ids. Sequence numbers shift whenever the folder changes, so the
   id handed to the LLM is the folder's IMAP UID. Emails that come from the
   local cache without a UID carry "msgid:<Message-ID header>" instead,
   which is resolved with a UID SEARCH on the header.
=======================================================================
"""

import email
import re
from typing import Dict, List, Optional, Tuple

# canonical name -> SPECIAL-USE flag
SPECIAL_USE = {
    "sent": "\\sent",
    "drafts": "\\drafts",
    "trash": "\\trash",
    "spam": "\\junk",
    "all": "\\all",
    "starred": "\\flagged",
    "important": "\\important",
}

# what the agent / user may type -> canonical name
FOLDER_ALIASES = {
    "inbox": "inbox",
    "sent": "sent", "sent mail": "sent", "sent items": "sent", "sent messages": "sent",
    "drafts": "drafts", "draft": "drafts",
    "trash": "trash", "bin": "trash", "deleted": "trash", "deleted items": "trash",
    "deleted messages": "trash",
    "spam": "spam", "junk": "spam", "junk e-mail": "spam", "junk email": "spam",
    "all": "all", "all mail": "all", "archive": "all",
    "starred": "starred", "flagged": "starred",
    "important": "important",
}

# canonical name -> last path components to try when the server has no SPECIAL-USE flags
_NAME_FALLBACKS = {
    "sent": ["sent mail", "sent items", "sent messages", "sent"],
    "drafts": ["drafts", "draft"],
    "trash": ["trash", "bin", "deleted items", "deleted messages", "deleted"],
    "spam": ["spam", "junk", "junk e-mail", "junk email"],
    "all": ["all mail", "archive"],
    "starred": ["starred", "flagged"],
    "important": ["important"],
}

MSGID_PREFIX = "msgid:"

_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$')
_UID_RE = re.compile(rb"UID (\d+)")


def quote_mailbox(name: str) -> str:
    """Quote a mailbox name for SELECT/APPEND (names often contain spaces)."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(name: str) -> str:
    name = name.strip()
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return name


def list_mailboxes(mail) -> List[Tuple[set, str, str]]:
    """[(lowercased flags, delimiter, name)] for every mailbox on the server."""
    status, lines = mail.list()
    if status != "OK":
        return []
    out = []
    for line in lines or []:
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        if not isinstance(line, str):
            continue
        m = _LIST_RE.match(line.strip())
        if not m:
            continue
        flags = {f.lower() for f in m.group("flags").split()}
        delim = _unquote(m.group("delim")) if m.group("delim") != "NIL" else ""
        out.append((flags, delim, _unquote(m.group("name"))))
    return out


def canonical_folder(folder: Optional[str]) -> Optional[str]:
    return FOLDER_ALIASES.get((folder or "INBOX").strip().strip('"').lower())


def resolve_folder(mail, folder: Optional[str]) -> str:
    """
    Map what the agent asked for to the server's real mailbox name.
    Raises ValueError when nothing matches; exact names pass through.
    """
    requested = (folder or "INBOX").strip().strip('"')
    if requested.upper() == "INBOX":
        return "INBOX"

    mailboxes = list_mailboxes(mail)
    canonical = canonical_folder(requested)

    # 1. exact name (case-insensitive) -- "[Gmail]/Sent Mail", a custom label
    for _, _, name in mailboxes:
        if name.lower() == requested.lower():
            return name

    if canonical:
        # 2. SPECIAL-USE flag -- locale independent
        flag = SPECIAL_USE.get(canonical)
        if flag:
            for flags, _, name in mailboxes:
                if flag in flags:
                    return name
        # 3. last path component, e.g. "INBOX.Sent", "[Gmail]/Sent Mail"
        for candidate in _NAME_FALLBACKS.get(canonical, []):
            for _, delim, name in mailboxes:
                last = name.split(delim)[-1] if delim else name
                if last.lower() == candidate:
                    return name

    if not mailboxes:
        return requested  # server refused LIST; let SELECT decide
    raise ValueError(
        f"IMAP folder '{requested}' not found. Available: "
        + ", ".join(name for _, _, name in mailboxes[:30])
    )


def select_folder(mail, folder: Optional[str], readonly: bool = True) -> str:
    """Resolve + SELECT; returns the real mailbox name."""
    resolved = resolve_folder(mail, folder)
    status, _ = mail.select(quote_mailbox(resolved), readonly=readonly)
    if status != "OK":
        raise ValueError(f"Unable to open IMAP folder: {resolved}")
    return resolved


def parse_uid(fetch_header: bytes) -> Optional[str]:
    m = _UID_RE.search(fetch_header or b"")
    return m.group(1).decode() if m else None


def make_msgid_ref(message_id_header: str) -> str:
    return MSGID_PREFIX + (message_id_header or "").strip()


def _search_uid_by_message_id(mail, message_id_header: str) -> Optional[str]:
    header = message_id_header.strip()
    if not header:
        return None
    status, data = mail.uid("search", None, "HEADER", "Message-ID", quote_mailbox(header))
    if status != "OK" or not data or not data[0]:
        return None
    uids = data[0].split()
    return uids[-1].decode() if uids else None


def _uid_fetch_raw(mail, uid: str) -> Optional[bytes]:
    status, data = mail.uid("fetch", uid, "(RFC822)")
    if status != "OK" or not data:
        return None
    for item in data:
        if isinstance(item, tuple) and item[1]:
            return item[1]
    return None


def fetch_message(mail, folder: Optional[str], message_id: str):
    """
    Fetch one message as email.message.Message.

    `message_id` is what fetch_email handed out: a UID ("4821"), or
    "msgid:<abc@host>" for cache rows without a UID. A Message-ID lookup that
    misses `folder` retries in the All Mail folder, so a reply that lives in
    Sent (not INBOX) is still found.
    """
    message_id = (message_id or "").strip()
    if not message_id:
        raise ValueError("No message id given.")
    if re.fullmatch(r"\d+_c", message_id):
        raise ValueError(
            "This id came from an old cache entry and can't be fetched. "
            "Search for the email again with fetch_email and use the new id."
        )

    resolved = select_folder(mail, folder)

    if message_id.startswith(MSGID_PREFIX):
        header = message_id[len(MSGID_PREFIX):]
        uid = _search_uid_by_message_id(mail, header)
        if uid is None and canonical_folder(folder) != "all":
            try:
                resolved = select_folder(mail, "all")
                uid = _search_uid_by_message_id(mail, header)
            except ValueError:
                uid = None
        if uid is None:
            raise ValueError(f"Email {header} not found in {resolved} (it may have been moved or deleted).")
    elif message_id.isdigit():
        uid = message_id
    else:
        raise ValueError(f"Unrecognised message id '{message_id}'.")

    raw = _uid_fetch_raw(mail, uid)
    if not raw:
        raise ValueError(
            f"Email UID {uid} not found in folder {resolved}. If it's an email you sent, "
            "search the Sent folder for it and use that id."
        )
    return email.message_from_bytes(raw)


def trash_message(mail, folder: Optional[str], message_id: str) -> Dict[str, str]:
    """
    Delete one message by the id fetch_email handed out (UID or "msgid:<...>").

    Moves it to the server's Trash (\\Trash SPECIAL-USE) when there is one, so a
    one-click delete stays recoverable; only expunges in place when the server
    has no Trash folder or the message is already in it.
    """
    message_id = (message_id or "").strip()
    resolved = resolve_folder(mail, folder)
    status, _ = mail.select(quote_mailbox(resolved), readonly=False)
    if status != "OK":
        raise ValueError(f"Unable to open IMAP folder: {resolved}")

    if message_id.startswith(MSGID_PREFIX):
        uid = _search_uid_by_message_id(mail, message_id[len(MSGID_PREFIX):])
    elif message_id.isdigit():
        uid = message_id
    else:
        uid = None
    if not uid:
        raise ValueError(f"Email '{message_id}' not found in {resolved} (it may already be deleted).")

    try:
        trash = resolve_folder(mail, "trash")
    except ValueError:
        trash = None

    if trash and trash != resolved:
        caps = {c.upper() for c in (mail.capabilities or ())}
        if "MOVE" in caps:
            status, _ = mail.uid("MOVE", uid, quote_mailbox(trash))
            if status == "OK":
                return {"moved_to": trash}
        status, _ = mail.uid("COPY", uid, quote_mailbox(trash))
        if status != "OK":
            raise ValueError(f"Could not move the email to {trash}.")
        mail.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
        mail.expunge()
        return {"moved_to": trash}

    status, _ = mail.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    if status != "OK":
        raise ValueError("Could not delete the email.")
    mail.expunge()
    return {"moved_to": "deleted"}


_GM_LABELS_RE = re.compile(rb"X-GM-LABELS \(([^)]*)\)")
_GM_LABEL_TOKEN_RE = re.compile(rb'"((?:[^"\\]|\\.)*)"|(\S+)')
_GM_SYSTEM_LABELS = {
    "\\inbox": None, "\\sent": "Sent", "\\draft": "Draft", "\\drafts": "Draft",
    "\\important": "Important", "\\starred": "Starred", "\\trash": "Trash", "\\spam": "Spam",
}


def parse_gmail_labels(fetch_header: bytes) -> List[str]:
    """Label names from a Gmail IMAP FETCH header carrying X-GM-LABELS."""
    m = _GM_LABELS_RE.search(fetch_header or b"")
    if not m:
        return []
    out: List[str] = []
    for quoted, bare in _GM_LABEL_TOKEN_RE.findall(m.group(1)):
        raw = quoted.replace(b'\\"', b'"').replace(b"\\\\", b"\\") if quoted else bare
        name = raw.decode("utf-8", errors="replace")
        key = name.lower()
        if key in _GM_SYSTEM_LABELS:
            name = _GM_SYSTEM_LABELS[key]
        if name and name not in out:
            out.append(name)
    return out


def reply_headers(original) -> Dict[str, str]:
    """In-Reply-To / References for a reply to `original` (an email.message.Message)."""
    mid = (original.get("Message-ID") or "").strip()
    if not mid:
        return {}
    refs = (original.get("References") or "").split()
    if mid not in refs:
        refs.append(mid)
    return {"In-Reply-To": mid, "References": " ".join(refs)}
