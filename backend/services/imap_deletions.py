"""
imap_deletions.py -- notice mail the user deleted and remove it from the server.

The IMAP fetcher syncs by UID and only ever looks above the stored position,
so on its own it never sees a message disappear. This module adds that:

* ``record_ingested`` (called by the fetcher at each email's checkpoint)
  stores (user, folder, UIDVALIDITY, UID) -> (Message-ID, thread id) in
  ``imap_seen_messages``.
* ``maybe_check_deletions`` (called by the fetcher after each user's cycle,
  inside the per-user lock) runs at most every
  ``DELETION_CHECK_INTERVAL_SECONDS`` per user. It asks the server which of
  the recorded UIDs still exist (``UID SEARCH UID lo:hi``, no bodies) and
  decides, for each one that is gone, whether the message was deleted or only
  moved.

Deleted or moved
----------------
A UID that vanished from its folder may have been archived (moved to another
folder, or on Gmail just lost the INBOX label) rather than deleted. The rule:
the message is deleted only if its Message-ID is in none of the folders that
still count as "the user has it" -- every folder except Trash. That covers
both "expunged" (found nowhere) and "moved to Trash".

* Gmail (or any server announcing a ``\\All`` special-use folder): All Mail
  holds every message that is not in Trash or Spam, so the search covers
  ``\\All`` plus ``\\Junk``. A Gmail account whose All Mail is hidden from
  IMAP has no ``\\All`` folder; it cannot be told apart safely and nothing is
  deleted (logged once).
* Other servers: every selectable folder except Trash is searched with
  ``UID SEARCH HEADER Message-ID "<id>"``, at most ``MAX_FOLDERS_SEARCHED``
  folders. Trash is the ``\\Trash`` special-use folder, or, when the server
  marks none, a folder whose last name component is a well-known trash name.
  More folders than the bound: nothing is deleted (logged once).
* Any failure along the way (cannot connect, LIST/SELECT/SEARCH not OK,
  timeout, time budget used) means "unknown", and unknown means keep.
* UIDVALIDITY changed: the stored UIDs mean nothing; they are dropped and
  nothing is deleted on that evidence.

A message found in another folder is re-recorded under that folder, so a
later deletion from there (for example from All Mail after archiving) is
noticed too.

Deletions go through ``POST /api/emails/deleted`` on the agent, the same way
the fetcher already reaches the label job: one code path for add-ons and IMAP
(validation, auto-draft queue cleanup in main.py, mailbox binding through the
internal header), and it works when the fetcher runs in its own process.

Mail ingested before this module existed has no record and is not covered
here (the fetcher never re-reads old UIDs); add-on deletion calls still cover it.
"""

import logging
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

logger = logging.getLogger("openmailbot.backend.imap_deletions")

# How often each user's mailbox is checked for deletions (the sync cycle is 60 s).
DELETION_CHECK_INTERVAL_SECONDS = 10 * 60
# Plain IMAP servers: search at most this many folders for a vanished Message-ID.
MAX_FOLDERS_SEARCHED = 40
# Vanished UIDs looked at per check; the rest wait for the next check.
MAX_CANDIDATES_PER_CHECK = 100
# Used only when the server marks no folder \Trash.
WELL_KNOWN_TRASH_NAMES = {"trash", "deleted items", "deleted messages", "deleted", "bin"}
DELETE_REQUEST_TIMEOUT_SECONDS = 30

_last_check: Dict[str, float] = {}
_warned: Set[Tuple[str, str]] = set()


class _Unknown(Exception):
    """The server's answer could not be read; keep the message."""


def _warn_once(user_id: str, reason: str, message: str) -> None:
    if (user_id, reason) not in _warned:
        _warned.add((user_id, reason))
        logger.warning(message)


def record_ingested(db, user_id: str, email_data: Dict[str, Any]) -> None:
    """Remember an ingested message's (folder, UIDVALIDITY, UID). Never raises."""
    try:
        if email_data.get("unreadable"):
            return
        message_id = (email_data.get("message_id") or "").strip()
        if not message_id:
            return
        # The fetcher sends each email as its own thread, thread_id = Message-ID
        # (label-email-async and log-email normalize it the same way the
        # deletion route does).
        db.record_seen_message(
            user_id, email_data["folder"], int(email_data["uidvalidity"] or 0),
            int(email_data["uid"]), message_id, message_id,
        )
    except Exception as e:
        logger.warning(f"Could not record ingested UID for {user_id}: {type(e).__name__}")


def maybe_check_deletions(fetcher, user_id: str, deadline: float) -> Optional[Dict[str, int]]:
    """Run the deletion check if it is due for this user. Never raises."""
    now = time.monotonic()
    last = _last_check.get(user_id)
    if last is not None and now - last < DELETION_CHECK_INTERVAL_SECONDS:
        return None
    if now >= deadline:
        return None
    _last_check[user_id] = now
    try:
        return check_deletions_for_user(fetcher, user_id, deadline)
    except Exception as e:
        logger.warning(f"Deletion check failed for {user_id}: {type(e).__name__}")
        return None


# ----------------------------------------------------------------------
# IMAP helpers
# ----------------------------------------------------------------------

_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$')


def _unquote(raw: bytes) -> str:
    s = raw.decode("utf-8", errors="replace").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = re.sub(r'\\(.)', r'\1', s[1:-1])
    return s


def _list_folders(imap) -> List[Dict[str, Any]]:
    """[{name, flags:set(lowercase), delim}] for every folder LIST returns.
    Raises _Unknown when the listing cannot be read completely."""
    status, data = imap.list()
    if status != "OK" or not data:
        raise _Unknown("LIST failed")
    folders = []
    for item in data:
        if not isinstance(item, bytes):
            raise _Unknown("LIST literal not supported")
        m = _LIST_RE.match(item.strip())
        if not m:
            raise _Unknown("LIST line not understood")
        flags = {f.lower() for f in m.group("flags").decode("ascii", errors="replace").split()}
        delim = m.group("delim")
        folders.append({
            "name": _unquote(m.group("name")),
            "flags": flags,
            "delim": None if delim == b"NIL" else _unquote(delim),
        })
    return folders


def _is_trash_name(folder: Dict[str, Any]) -> bool:
    name = folder["name"]
    if folder.get("delim"):
        name = name.split(folder["delim"])[-1]
    return name.strip().lower() in WELL_KNOWN_TRASH_NAMES


def _search_scope(folders: List[Dict[str, Any]], gmail: bool) -> Optional[List[str]]:
    """Folders that mean "the user still has it", or None if that cannot be
    told safely for this server."""
    selectable = [f for f in folders if not ({"\\noselect", "\\nonexistent"} & f["flags"])]
    all_mail = [f["name"] for f in selectable if "\\all" in f["flags"]]
    if all_mail:
        junk = [f["name"] for f in selectable if "\\junk" in f["flags"]]
        return all_mail[:1] + junk
    if gmail:
        return None
    marked_trash = any("\\trash" in f["flags"] for f in selectable)
    scope = [
        f["name"] for f in selectable
        if not ("\\trash" in f["flags"] or (not marked_trash and _is_trash_name(f)))
    ]
    if len(scope) > MAX_FOLDERS_SEARCHED:
        return None
    return scope


def _select(fetcher, imap, folder: str) -> int:
    """SELECT read-only; returns UIDVALIDITY. Raises _Unknown."""
    try:
        status, _ = imap.select(fetcher._mailbox_arg(folder), readonly=True)
    except Exception as e:
        raise _Unknown(f"SELECT {type(e).__name__}")
    if status != "OK":
        raise _Unknown("SELECT not OK")
    uidvalidity = fetcher._response_int(imap, "UIDVALIDITY")
    if not uidvalidity:
        raise _Unknown("no UIDVALIDITY")
    return uidvalidity


def _uid_search(imap, *criteria) -> List[int]:
    try:
        status, data = imap.uid("search", None, *criteria)
    except Exception as e:
        raise _Unknown(f"SEARCH {type(e).__name__}")
    if status != "OK":
        raise _Unknown("SEARCH not OK")
    if not data or not data[0]:
        return []
    return [int(u) for u in data[0].split()]


# ----------------------------------------------------------------------
# The check
# ----------------------------------------------------------------------

def check_deletions_for_user(fetcher, user_id: str, deadline: float) -> Dict[str, int]:
    """One deletion check for one user. Returns counts:
    vanished, deleted, moved, kept (unknown), dropped (UIDVALIDITY change)."""
    summary = {"vanished": 0, "deleted": 0, "moved": 0, "kept": 0, "dropped": 0}
    db = fetcher.db
    seen_folders = db.get_seen_folders(user_id)
    if not seen_folders:
        return summary
    user = db.get_user(user_id)
    if not user or not user.get("enabled"):
        return summary

    try:
        imap = fetcher._connect(user["imap_host"], user["imap_port"])
    except Exception as e:
        logger.info(f"Deletion check for {user_id}: cannot connect ({type(e).__name__}); nothing deleted")
        return summary

    candidates: List[Tuple[str, Dict[str, Any]]] = []  # (folder, row)
    decisions: Dict[Tuple[str, int], Any] = {}
    try:
        try:
            imap.login(user["email"].strip(), user["app_password"].strip())
        except Exception as e:
            logger.info(f"Deletion check for {user_id}: login failed ({type(e).__name__}); nothing deleted")
            return summary

        # 1. Which recorded UIDs are gone from their folder?
        for folder in seen_folders:
            if time.monotonic() >= deadline or len(candidates) >= MAX_CANDIDATES_PER_CHECK:
                break
            try:
                uidvalidity = _select(fetcher, imap, folder)
                rows = db.get_seen_messages(user_id, folder)
                stale = [r for r in rows if r["uidvalidity"] != uidvalidity]
                if stale:
                    summary["dropped"] += db.forget_seen_messages(user_id, folder, except_uidvalidity=uidvalidity)
                    logger.warning(
                        f"UIDVALIDITY changed for {user_id} / {folder}: dropped {len(stale)} "
                        f"stored UID(s), nothing deleted on that evidence"
                    )
                rows = [r for r in rows if r["uidvalidity"] == uidvalidity]
                if not rows:
                    continue
                lo, hi = rows[0]["uid"], rows[-1]["uid"]
                present = set(_uid_search(imap, "UID", f"{lo}:{hi}"))
                for r in rows:
                    if r["uid"] not in present and len(candidates) < MAX_CANDIDATES_PER_CHECK:
                        candidates.append((folder, r))
            except _Unknown as e:
                logger.info(f"Deletion check for {user_id} / {folder}: {e}; kept")
                continue

        summary["vanished"] = len(candidates)
        if not candidates:
            return summary

        # 2. Where may the vanished messages still be?
        try:
            folders = _list_folders(imap)
        except _Unknown as e:
            _warn_once(user_id, "list", f"Deletion check for {user_id}: {e}; vanished mail is kept")
            summary["kept"] = len(candidates)
            return summary
        gmail = "gmail" in str(user.get("imap_host", "")).lower() or \
            any("X-GM-EXT-1" in str(c) for c in (getattr(imap, "capabilities", None) or ()))
        scope = _search_scope(folders, gmail)
        if scope is None:
            _warn_once(
                user_id, "scope",
                f"Deletion check for {user_id}: cannot tell deleted from archived mail on this "
                f"server (no All Mail folder on Gmail, or more than {MAX_FOLDERS_SEARCHED} folders); "
                f"vanished mail is kept",
            )
            summary["kept"] = len(candidates)
            return summary

        # 3. Search each scope folder once for every undecided Message-ID.
        undecided = {(f, r["uid"]): (f, r) for f, r in candidates}
        unknown: Set[Tuple[str, int]] = set()
        complete = True
        for folder in scope:
            if not undecided:
                break
            if time.monotonic() >= deadline:
                complete = False
                break
            try:
                uidvalidity = _select(fetcher, imap, folder)
            except _Unknown:
                complete = False
                continue
            for key, (_f, row) in list(undecided.items()):
                if time.monotonic() >= deadline:
                    complete = False
                    break
                core = row["message_id"].strip().strip("<>")
                try:
                    uids = _uid_search(imap, "HEADER", "Message-ID", fetcher._quote_imap_string(f"<{core}>"))
                except _Unknown:
                    unknown.add(key)
                    continue
                if uids:
                    decisions[key] = ("moved", folder, uidvalidity, uids[0])
                    del undecided[key]
        for key in undecided:
            if complete and key not in unknown:
                decisions[key] = ("deleted",)
    finally:
        try:
            imap.logout()
        except Exception:
            pass

    # 4. Act on the decisions (after the IMAP session is closed).
    for folder, row in candidates:
        key = (folder, row["uid"])
        decision = decisions.get(key)
        if decision is None:
            summary["kept"] += 1
        elif decision[0] == "moved":
            _f, new_folder, new_uv, new_uid = decision
            db.record_seen_message(user_id, new_folder, new_uv, new_uid, row["message_id"], row["thread_id"])
            db.forget_seen_messages(user_id, folder, uids=[row["uid"]])
            summary["moved"] += 1
        elif _post_deleted(fetcher, user_id, row):
            db.forget_seen_messages(user_id, folder, uids=[row["uid"]])
            summary["deleted"] += 1
        else:
            summary["kept"] += 1  # retried on the next check

    logger.info(
        f"Deletion check for {user_id}: {summary['vanished']} vanished, {summary['deleted']} deleted, "
        f"{summary['moved']} moved, {summary['kept']} kept, {summary['dropped']} dropped"
    )
    return summary


def _post_deleted(fetcher, user_id: str, row: Dict[str, Any]) -> bool:
    """Ask the agent to remove one deleted message; True once it is gone."""
    try:
        response = requests.post(
            f"{fetcher.agent_url}/api/emails/deleted",
            json={"user_id": user_id, "thread_id": row["thread_id"], "message_ids": [row["message_id"]]},
            headers=fetcher._headers,
            timeout=DELETE_REQUEST_TIMEOUT_SECONDS,
        )
    except requests.exceptions.RequestException as e:
        logger.warning(f"Deletion request for {user_id} failed: {type(e).__name__}")
        return False
    if response.status_code != 200:
        logger.warning(f"Deletion request for {user_id}: HTTP {response.status_code}")
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not body.get("success"):
        logger.warning(f"Deletion for {user_id} incomplete: {body.get('errors')}; retrying next check")
        return False
    return True
