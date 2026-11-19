"""
IMAP Sent-folder check: find out what became of a generated draft by looking
at what the user actually sent.

Called once per sync cycle from IMAPFetcherService._fetch_and_process_locked,
so it runs inside the per-user lock, before INBOX is processed (a reply the
user sent should resolve its draft as "sent" before a newer incoming message
in the same thread marks it "superseded").

- The Sent folder is found by its special-use flag (\\Sent) in LIST, falling
  back to common names (SENT_FOLDER_NAMES, including Gmail's
  "[Gmail]/Sent Mail"). None found: skip quietly, logged once per user.
- Position is a UID in imap_folder_state, under the key SENT_STATE_PREFIX +
  folder name so it can never collide with INBOX sync or anything else that
  tracks the same folder. Same UIDVALIDITY rule as INBOX: unknown or changed
  UIDVALIDITY means "start from now" (UIDNEXT - 1); the Sent folder is never
  replayed.
- When the user has no open draft, the position is advanced to the end of the
  folder from a STATUS response (no SELECT, nothing downloaded).
- Otherwise each new sent message's headers are fetched (Message-ID,
  In-Reply-To, References, Date, Conversation-ID, and X-GM-THRID on Gmail).
  Its candidate thread ids are, in order: X-GM-THRID (as hex), Conversation-ID,
  the References root, In-Reply-To, the other References entries. These are
  the ids the clients use: the Gmail add-on and Thunderbird use the Gmail
  thread id when there is one, Thunderbird falls back to Conversation-ID, the
  References root and In-Reply-To, and IMAP-synced mail uses the incoming
  message's own Message-ID (= the reply's In-Reply-To). The first candidate
  with an open draft is the thread. Only for those messages is the text/plain
  part downloaded (located through BODYSTRUCTURE, capped at
  MAX_SENT_TEXT_BYTES), and the message is reported through the same function
  as POST /api/drafts/sent, in-process, with source "imap".

In-process rather than HTTP: the fetcher runs in the server process, the
report is a short SQLite transaction (no LLM, no job), and the check needs the
draft store anyway to decide whether there is work and which candidate thread
id has a draft. An HTTP call would add the internal-secret round trip and
nothing else. backend.main hands this module the report function and
normalize_thread_id with configure(); until then the check does nothing.
"""
import email
import imaplib
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("openmailbot.backend.imap_sent")

SENT_FOLDER_NAMES = [
    "Sent", "Sent Items", "Sent Messages", "Sent Mail",
    "[Gmail]/Sent Mail", "[Google Mail]/Sent Mail",
    "INBOX.Sent", "INBOX/Sent", "INBOX.Sent Items", "INBOX.Sent Messages",
]
SENT_STATE_PREFIX = "sent-check:"
# Per user, per cycle.
MAX_SENT_PER_CYCLE = 50
SENT_TIME_BUDGET_SECONDS = 60
# Never download more of a sent message's text part than this.
MAX_SENT_TEXT_BYTES = 200_000

_HEADER_FIELDS = "MESSAGE-ID IN-REPLY-TO REFERENCES DATE CONVERSATION-ID"

_report: Optional[Callable[[str, str, List[Dict[str, Any]]], List[Dict[str, Any]]]] = None
_normalize: Callable[[str], str] = lambda s: (s or "").strip()
_no_sent_folder_logged = set()


def configure(report: Callable, normalize: Callable[[str], str]) -> None:
    """Called by backend.main with report_sent_mail and normalize_thread_id."""
    global _report, _normalize
    _report = report
    _normalize = normalize


# ---------------------------------------------------------------------------
# Small IMAP helpers
# ---------------------------------------------------------------------------

def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _tokenize(data: bytes) -> List[Any]:
    """IMAP response bytes -> tokens: '(' ')' bytes(strings/atoms) or None (NIL)."""
    out: List[Any] = []
    i, n = 0, len(data)
    while i < n:
        c = data[i:i + 1]
        if c in (b" ", b"\r", b"\n"):
            i += 1
        elif c in (b"(", b")"):
            out.append(c.decode())
            i += 1
        elif c == b'"':
            j, buf = i + 1, bytearray()
            while j < n and data[j:j + 1] != b'"':
                if data[j:j + 1] == b"\\" and j + 1 < n:
                    j += 1
                buf += data[j:j + 1]
                j += 1
            out.append(bytes(buf))
            i = j + 1
        elif c == b"{":
            m = re.match(rb"\{(\d+)\}(\r\n)?", data[i:])
            if not m:
                i += 1
                continue
            size = int(m.group(1))
            start = i + m.end()
            out.append(data[start:start + size])
            i = start + size
        else:
            m = re.match(rb'[^\s()"]+', data[i:])
            tok = m.group(0)
            out.append(None if tok.upper() == b"NIL" else tok)
            i += len(tok)
    return out


def _flatten(data) -> bytes:
    """Join an imaplib response (bytes and (prefix, literal) tuples)."""
    buf = b""
    for item in data or []:
        if isinstance(item, tuple):
            buf += item[0] + (b"\r\n" if not item[0].endswith(b"\r\n") else b"") + item[1]
        elif isinstance(item, bytes):
            buf += item
    return buf


def _parse_list(tokens: List[Any]):
    """Tokens -> nested lists."""
    stack: List[list] = [[]]
    for t in tokens:
        if t == "(":
            stack.append([])
        elif t == ")":
            if len(stack) > 1:
                done = stack.pop()
                stack[-1].append(done)
        else:
            stack[-1].append(t)
    return stack[0]


def _list_folders(imap) -> List[Tuple[List[str], str]]:
    """LIST "" "*" -> [(flags, raw mailbox name)]."""
    status, data = imap.list()
    if status != "OK":
        return []
    folders = []
    for item in data or []:
        raw = _flatten([item])
        tokens = _parse_list(_tokenize(raw))
        if len(tokens) < 3 or not isinstance(tokens[0], list):
            continue
        flags = [f.decode(errors="replace") for f in tokens[0] if isinstance(f, bytes)]
        name = tokens[2]
        if isinstance(name, bytes):
            folders.append((flags, name.decode(errors="replace")))
    return folders


def find_sent_folder(imap) -> Optional[str]:
    """The \\Sent special-use folder, else the first common Sent name present."""
    try:
        folders = _list_folders(imap)
    except Exception as e:
        logger.debug(f"LIST failed: {e}")
        folders = []
    for flags, name in folders:
        if any(f.lower() == "\\sent" for f in flags):
            return name
    by_lower = {name.lower(): name for _flags, name in folders}
    for candidate in SENT_FOLDER_NAMES:
        if candidate.lower() in by_lower:
            return by_lower[candidate.lower()]
    return None


def _status(imap, folder: str) -> Tuple[Optional[int], Optional[int]]:
    """(UIDVALIDITY, UIDNEXT) from STATUS, without selecting the folder."""
    status, data = imap.status(_quote(folder), "(UIDVALIDITY UIDNEXT)")
    if status != "OK" or not data:
        return None, None
    raw = _flatten(data)
    v = re.search(rb"UIDVALIDITY (\d+)", raw)
    nx = re.search(rb"UIDNEXT (\d+)", raw)
    return (int(v.group(1)) if v else None, int(nx.group(1)) if nx else None)


def _bodystructure_text_part(bs) -> Optional[Tuple[str, str, str]]:
    """(part number, transfer encoding, charset) of the first text/plain part
    that is not an attachment, from a parsed BODYSTRUCTURE list."""
    def is_single(node):
        return isinstance(node, list) and node and isinstance(node[0], (bytes, type(None)))

    def walk(node, prefix):
        if is_single(node):
            ctype = (node[0] or b"").lower()
            sub = (node[1] or b"").lower() if len(node) > 1 else b""
            if ctype == b"text" and sub == b"plain":
                params = node[2] if len(node) > 2 and isinstance(node[2], list) else []
                charset = "utf-8"
                for k, v in zip(params[::2], params[1::2]):
                    if isinstance(k, bytes) and k.lower() == b"charset" and isinstance(v, bytes):
                        charset = v.decode(errors="replace")
                enc = (node[5] or b"7bit").decode(errors="replace") if len(node) > 5 else "7bit"
                disp = node[8] if len(node) > 8 else None
                if isinstance(disp, list) and disp and isinstance(disp[0], bytes) \
                        and disp[0].lower() == b"attachment":
                    return None
                return (prefix or "1", enc, charset)
            return None
        if isinstance(node, list):
            idx = 0
            for child in node:
                if isinstance(child, list):
                    idx += 1
                    found = walk(child, f"{prefix}.{idx}" if prefix else str(idx))
                    if found:
                        return found
        return None

    return walk(bs, "")


def _decode_part(payload: bytes, encoding: str, charset: str) -> str:
    msg = email.message.Message()
    msg["Content-Transfer-Encoding"] = encoding
    msg.set_payload(payload)
    raw = msg.get_payload(decode=True) or b""
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Per-message work
# ---------------------------------------------------------------------------

def _fetch_headers(imap, uid: int, gmail: bool) -> Optional[Dict[str, Any]]:
    items = f"(UID INTERNALDATE {'X-GM-THRID ' if gmail else ''}BODY.PEEK[HEADER.FIELDS ({_HEADER_FIELDS})])"
    status, data = imap.uid("fetch", str(uid), items)
    if status != "OK" or not data:
        return None
    header_bytes = b""
    meta = b""
    for item in data:
        if isinstance(item, tuple):
            meta += item[0]
            header_bytes = item[1]
        elif isinstance(item, bytes):
            meta += item
    if not header_bytes and not meta:
        return None
    msg = email.message_from_bytes(header_bytes or b"")
    thrid = re.search(rb"X-GM-THRID (\d+)", meta)
    sent_at = None
    try:
        if msg.get("Date"):
            sent_at = parsedate_to_datetime(msg["Date"]).astimezone(timezone.utc)
    except Exception:
        sent_at = None
    if sent_at is None:
        tm = imaplib.Internaldate2tuple(meta) if b"INTERNALDATE" in meta else None
        sent_at = datetime.fromtimestamp(time.mktime(tm), tz=timezone.utc) if tm else datetime.now(timezone.utc)
    refs = re.findall(r"<([^>]+)>", msg.get("References") or "")
    irt = re.findall(r"<([^>]+)>", msg.get("In-Reply-To") or "")
    return {
        "message_id": (msg.get("Message-ID") or "").strip().strip("<>"),
        "in_reply_to": irt[0] if irt else "",
        "references": refs,
        "conversation_id": (msg.get("Conversation-ID") or "").strip(),
        "x_gm_thrid": thrid.group(1).decode() if thrid else "",
        "sent_at": sent_at,
    }


def thread_candidates(h: Dict[str, Any]) -> List[str]:
    """Normalised candidate thread ids, most specific first."""
    raw = [h.get("x_gm_thrid"), h.get("conversation_id")]
    refs = h.get("references") or []
    if refs:
        raw.append(refs[0])
    raw.append(h.get("in_reply_to"))
    raw += list(reversed(refs[1:]))
    out = []
    for r in raw:
        if r:
            n = _normalize(r)
            if n and n not in out:
                out.append(n)
    return out


def _fetch_text(imap, uid: int) -> Optional[str]:
    status, data = imap.uid("fetch", str(uid), "(BODYSTRUCTURE)")
    if status != "OK" or not data:
        return None
    raw = _flatten(data)
    m = re.search(rb"BODYSTRUCTURE ", raw)
    if not m:
        return None
    parsed = _parse_list(_tokenize(raw[m.end():]))
    if not parsed or not isinstance(parsed[0], list):
        return None
    part = _bodystructure_text_part(parsed[0])
    if not part:
        return None
    number, enc, charset = part
    status, data = imap.uid("fetch", str(uid), f"(BODY.PEEK[{number}]<0.{MAX_SENT_TEXT_BYTES}>)")
    if status != "OK" or not data:
        return None
    payload = b"".join(item[1] for item in data if isinstance(item, tuple) and len(item) > 1)
    return _decode_part(payload, enc, charset)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def check_sent_folder(fetcher, user_id: str, user: dict) -> Dict[str, Any]:
    """One Sent-folder pass for one user. Never raises; returns a summary."""
    summary = {"checked": 0, "resolved": 0, "folder": None}
    if _report is None:
        return summary
    try:
        from agent.services.draft_cache_manager import DraftCacheManager
        drafts = DraftCacheManager(user_id)
    except Exception as e:
        logger.warning(f"Sent check skipped for {user_id}: draft store unavailable ({e})")
        return summary

    started = time.monotonic()
    try:
        imap = fetcher._connect(user["imap_host"], user["imap_port"])
    except Exception as e:
        logger.warning(f"Sent check: IMAP connect failed for {user_id}: {e}")
        return summary
    try:
        imap.login(user["email"].strip(), user["app_password"].strip())
        folder = find_sent_folder(imap)
        if folder is None:
            if user_id not in _no_sent_folder_logged:
                _no_sent_folder_logged.add(user_id)
                logger.info(f"No Sent folder found for {user_id}; draft outcomes will rely on client reports")
            return summary
        summary["folder"] = folder
        key = SENT_STATE_PREFIX + folder
        state = fetcher.db.get_folder_state(user_id, key)

        if not drafts.has_open_drafts():
            uidvalidity, uidnext = _status(imap, folder)
            if uidvalidity is not None and uidnext:
                if state is None or state != (uidvalidity, uidnext - 1):
                    fetcher.db.set_folder_state(user_id, key, uidvalidity, uidnext - 1)
            return summary

        status, _ = imap.select(_quote(folder), readonly=True)
        if status != "OK":
            return summary
        uidvalidity = fetcher._response_int(imap, "UIDVALIDITY") or 0
        uidnext = fetcher._response_int(imap, "UIDNEXT")

        if not state or state[0] != uidvalidity:
            if state:
                logger.warning(
                    f"UIDVALIDITY changed for {user_id} / {folder} (Sent check); starting from now"
                )
            if uidnext:
                fetcher.db.set_folder_state(user_id, key, uidvalidity, uidnext - 1)
            else:
                st, data = imap.uid("search", None, "ALL")
                uids = fetcher._parse_uid_list(data) if st == "OK" else []
                fetcher.db.set_folder_state(user_id, key, uidvalidity, uids[-1] if uids else 0)
            return summary

        last_uid = state[1]
        st, data = imap.uid("search", None, f"UID {last_uid + 1}:*")
        uids = [u for u in fetcher._parse_uid_list(data) if u > last_uid] if st == "OK" else []
        gmail = "X-GM-EXT-1" in (getattr(imap, "capabilities", ()) or ())

        for uid in uids[:MAX_SENT_PER_CYCLE]:
            if time.monotonic() - started > SENT_TIME_BUDGET_SECONDS:
                logger.info(f"Sent check time budget used for {user_id}; continuing next cycle")
                break
            try:
                h = _fetch_headers(imap, uid, gmail)
                matched = drafts.open_thread_ids(thread_candidates(h)) if h else []
                if h and matched:
                    body = _fetch_text(imap, uid)
                    results = _report(user_id, "imap", [{
                        "thread_id": matched[0],
                        "message_id": h["message_id"] or f"imap-uid:{uidvalidity}:{uid}",
                        "in_reply_to": h["in_reply_to"],
                        "sent_at": h["sent_at"],
                        "body": body,
                    }])
                    outcome = results[0]["outcome"] if results else None
                    if outcome and outcome != "no_draft":
                        summary["resolved"] += 1
                    logger.info(f"Sent check {user_id}: UID {uid} thread {matched[0]} -> {outcome}")
            except (imaplib.IMAP4.abort, OSError):
                raise  # connection is gone; keep the position for next cycle
            except Exception as e:
                logger.warning(f"Sent check {user_id}: UID {uid} skipped ({e})")
            fetcher.db.set_folder_state(user_id, key, uidvalidity, uid)
            summary["checked"] += 1
            if not drafts.has_open_drafts():
                # Nothing left to resolve: jump to the end of the folder.
                if uidnext and uidnext - 1 > uid:
                    fetcher.db.set_folder_state(user_id, key, uidvalidity, uidnext - 1)
                break
    except Exception as e:
        logger.warning(f"Sent check failed for {user_id}: {e}")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return summary
