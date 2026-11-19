"""
Draft Cache Manager

Keeps every generated reply draft for a user, per thread, until the server
knows what became of it, in a per-user SQLite file.

Lifecycle of a draft (column ``status``):

    open         offered to the user, fate unknown. At most one per thread.
    sent         the user sent it, as written (or near enough), or replied in
                 the thread and no text was available to compare
    sent_edited  the user sent a reply that differs substantially from the
                 draft, or one whose text could not be compared
                 (``outcome_detail`` says which)
    superseded   a newer message arrived in the thread, or a newer draft
                 replaced this one
    discarded    the thread or the draft was deleted
    expired      it stayed open longer than DRAFT_CACHE_TTL_DAYS

A draft is never deleted when it is resolved: the status changes and
``resolved_at`` is set. The draft text is kept only while the draft is open
and is cleared on resolution (it is the user's mail); the similarity number
is kept. Resolved rows are pruned by age and count
(HISTORY_MAX_AGE_DAYS, HISTORY_MAX_ROWS).

The Thunderbird auto-draft queue lives in the same rows (``auto_queued``):
a queued entry is delivered only while its draft is still open, so a draft
that is sent, replaced or discarded leaves the queue with it.

Storage: ``backend/data/{user_id}/sql_data/draft_cache.db``, table ``drafts``.
Older versions kept one row per thread in ``draft_cache``; those rows are
moved into ``drafts`` as open drafts the first time the file is opened by
this code (and again if old code ever writes there), then that table is
dropped. No manual step.
"""
import os
import re
import json
import logging
from difflib import SequenceMatcher
from email.utils import getaddresses
from typing import Callable, Dict, Iterable, List, Optional, Any, Tuple
from datetime import datetime, timedelta, timezone

from agent.sqlite_db import connect

logger = logging.getLogger(__name__)

# Drafts older than this are dropped on the next access. A cached draft only
# saves an LLM call; keeping it after the conversation moved on is the bug.
DRAFT_CACHE_TTL_DAYS = int(os.environ.get("DRAFT_CACHE_TTL_DAYS", "7"))

# Resolved drafts (history) kept per user: no older than this, and at most this many.
HISTORY_MAX_AGE_DAYS = 30
HISTORY_MAX_ROWS = 500

# A sent message whose normalised text has at least this word-level similarity
# ratio (difflib.SequenceMatcher over word lists) with the draft counts as
# "sent"; below it, "sent_edited".
DRAFT_SENT_SIMILARITY_THRESHOLD = 0.85
# Only this many words of each text are compared (bounds the matcher's cost).
SIMILARITY_MAX_WORDS = 3000
# A draft counts as created before a sent message if its created_at is no more
# than this many seconds after sent_at (server and mail clocks differ a little).
SENT_AT_CLOCK_SKEW_SECONDS = 60

# At most this many items per sent-mail report.
MAX_SENT_REPORT_ITEMS = 50

MAX_ALT_THREAD_IDS = 5   # other ids a sent report may name for the same conversation
STATUS_OPEN = "open"
STATUS_SENT = "sent"
STATUS_SENT_EDITED = "sent_edited"
STATUS_SUPERSEDED = "superseded"
STATUS_DISCARDED = "discarded"
STATUS_EXPIRED = "expired"

OUTCOME_NO_DRAFT = "no_draft"

# outcome_detail values
DETAIL_COMPARED = "compared"          # a sent body was compared with the draft
DETAIL_NO_BODY = "no_body"            # reported sent without a body: not compared
DETAIL_USER_REPLIED = "user_replied"  # thread report showed the user replied
DETAIL_NEWER_MESSAGE = "newer_message"
DETAIL_NEWER_DRAFT = "newer_draft"
DETAIL_DELETED = "deleted"
DETAIL_CLEARED = "cleared"
DETAIL_AGED_OUT = "aged_out"

# Base data directory - point to backend/data (not agent/data)
from agent.data_paths import DATA_DIR as BASE_DATA_DIR

_COLUMNS = (
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    "user_id TEXT NOT NULL",
    "thread_id TEXT NOT NULL",
    "last_message_id TEXT NOT NULL",
    "draft_content TEXT",
    "processing_info TEXT",
    "status TEXT NOT NULL DEFAULT 'open'",
    "created_at TEXT NOT NULL",
    "updated_at TEXT NOT NULL",
    "resolved_at TEXT",
    "sent_message_id TEXT",
    "similarity REAL",
    "source TEXT",
    "outcome_detail TEXT",
    "auto_queued INTEGER NOT NULL DEFAULT 0",
    "auto_subject TEXT",
    "auto_queued_at TEXT",
)


def _now() -> str:
    return datetime.utcnow().isoformat()


def _parse_utc(value: Any) -> Optional[datetime]:
    """ISO 8601 (with Z or an offset, or naive = UTC) -> naive UTC datetime."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


# ---------------------------------------------------------------------------
# Comparing a sent message with its draft
# ---------------------------------------------------------------------------

# A line that starts the quoted original in a reply: everything from it on is dropped.
_REPLY_HEADER_RES = [
    re.compile(r"^\s*On\b[^\n]{0,300}?(\n[^\n]{0,300}?)?\bwrote:\s*$", re.I | re.M),
    re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}", re.I | re.M),
    re.compile(r"^\s*-{2,}\s*Forwarded message\s*-{2,}", re.I | re.M),
    re.compile(r"^\s*_{8,}\s*$", re.M),
    re.compile(r"^-- ?$", re.M),  # signature delimiter (RFC 3676)
    re.compile(r"^\s*From:[^\n]*\n\s*(Sent|Date):", re.I | re.M),
    re.compile(r"^\s*Le\b[^\n]{0,300}?a écrit\s*:\s*$", re.I | re.M),
    re.compile(r"^\s*Am\b[^\n]{0,300}?schrieb[^\n]{0,100}:\s*$", re.I | re.M),
]
_SUBJECT_LINE_RE = re.compile(r"^\s*subject:[^\n]*\n", re.I)


def normalize_reply_text(text: Optional[str]) -> List[str]:
    """Reply text -> lowercase word list with quoted text and whitespace removed.

    Drops everything from the first reply header ("On ... wrote:", Outlook's
    "-----Original Message-----" or From:/Sent: block, a long underscore rule)
    or signature delimiter ("-- ") onwards, every line starting with ">", and a leading "Subject:" line
    (drafts sometimes start with one).
    """
    if not text:
        return []
    t = str(text).replace("\r\n", "\n").replace("\r", "\n")
    cut = len(t)
    for rx in _REPLY_HEADER_RES:
        m = rx.search(t)
        if m and m.start() < cut:
            cut = m.start()
    t = t[:cut]
    t = _SUBJECT_LINE_RE.sub("", t, count=1)
    lines = [ln for ln in t.split("\n") if not ln.lstrip().startswith(">")]
    words = " ".join(lines).lower().split()
    return words[:SIMILARITY_MAX_WORDS]


def reply_similarity(draft_text: Optional[str], sent_text: Optional[str]) -> float:
    """Word-level similarity ratio in [0, 1] of two replies after normalisation."""
    a = normalize_reply_text(draft_text)
    b = normalize_reply_text(sent_text)
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def _response_outcome(status: str, detail: Optional[str]) -> str:
    """What POST /api/drafts/sent reports for a draft resolved by a send."""
    if status == STATUS_SENT_EDITED and detail == DETAIL_COMPARED:
        return STATUS_SENT_EDITED
    return STATUS_SENT


class DraftCacheManager:
    """
    Manages generated drafts in SQLite per user.

    Database: data/{user_id}/sql_data/draft_cache.db
    Table: drafts (one row per generated draft; see the module docstring)
    """

    def __init__(self, user_id: str):
        """
        Initialize the draft cache manager for a user.

        Args:
            user_id: User identifier (email address)
        """
        self.user_id = user_id
        self.db_path = self._get_db_path(user_id)
        self._ensure_db_initialized()
        self.purge_expired()

    @staticmethod
    def _get_db_path(user_id: str) -> str:
        """
        Get the SQLite database path for a user.

        Args:
            user_id: User identifier (email address)

        Returns:
            Path to user's draft_cache.db file
        """
        user_data_dir = os.path.join(BASE_DATA_DIR, user_id, "sql_data")
        os.makedirs(user_data_dir, exist_ok=True)
        return os.path.join(user_data_dir, "draft_cache.db")

    @staticmethod
    def store_exists(user_id: str) -> bool:
        """True if this user already has a draft database. Creates nothing."""
        return os.path.isfile(os.path.join(BASE_DATA_DIR, user_id, "sql_data", "draft_cache.db"))

    def _ensure_db_initialized(self):
        """
        Create the drafts table if needed, add any missing columns, and move
        rows written by older versions (table draft_cache) into it.
        """
        try:
            with connect(self.db_path, immediate=True) as conn:
                conn.execute(f"CREATE TABLE IF NOT EXISTS drafts ({', '.join(_COLUMNS)})")
                have = {r[1] for r in conn.execute("PRAGMA table_info(drafts)")}
                for col in _COLUMNS[1:]:
                    name = col.split()[0]
                    if name not in have:
                        conn.execute(f"ALTER TABLE drafts ADD COLUMN {col}")
                # At most one open draft per thread.
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_drafts_open_thread "
                    "ON drafts(user_id, thread_id) WHERE status = 'open'"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_drafts_sent_message "
                    "ON drafts(user_id, sent_message_id)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_drafts_created ON drafts(user_id, created_at)"
                )
                self._migrate_legacy_locked(conn)
        except Exception as e:
            logger.error(f"❌ Failed to initialize draft cache database: {e}")
            raise

    @staticmethod
    def _migrate_legacy_locked(conn) -> None:
        """Move rows of the old one-row-per-thread table into drafts, as open drafts."""
        legacy = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'draft_cache'"
        ).fetchone()
        if not legacy:
            return
        rows = conn.execute(
            "SELECT user_id, thread_id, last_message_id, draft_content, processing_info, "
            "created_at, updated_at FROM draft_cache"
        ).fetchall()
        moved = 0
        for user_id, thread_id, last_id, content, info, created, updated in rows:
            current = conn.execute(
                "SELECT id, updated_at FROM drafts WHERE user_id = ? AND thread_id = ? AND status = 'open'",
                (user_id, thread_id),
            ).fetchone()
            if current and (current[1] or "") >= (updated or ""):
                continue  # the drafts table already holds something as new
            if current:
                conn.execute(
                    "UPDATE drafts SET status = ?, resolved_at = ?, draft_content = NULL, "
                    "outcome_detail = ?, auto_queued = 0 WHERE id = ?",
                    (STATUS_SUPERSEDED, _now(), DETAIL_NEWER_DRAFT, current[0]),
                )
            conn.execute(
                "INSERT INTO drafts (user_id, thread_id, last_message_id, draft_content, "
                "processing_info, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'open', ?, ?)",
                (user_id, thread_id, last_id, content, info, created or _now(), updated or created or _now()),
            )
            moved += 1
        conn.execute("DROP TABLE draft_cache")
        logger.info(f"Draft cache: moved {moved} draft(s) from the old draft_cache table")

    # ------------------------------------------------------------------
    # Internal helpers (caller holds a connection)
    # ------------------------------------------------------------------

    def _open_row(self, conn, thread_id: str):
        return conn.execute(
            "SELECT id, last_message_id, draft_content, processing_info, created_at "
            "FROM drafts WHERE user_id = ? AND thread_id = ? AND status = 'open'",
            (self.user_id, thread_id),
        ).fetchone()

    @staticmethod
    def _resolve(conn, draft_id: int, status: str, detail: str, *, source: Optional[str] = None,
                 sent_message_id: Optional[str] = None, similarity: Optional[float] = None) -> None:
        now = _now()
        conn.execute(
            "UPDATE drafts SET status = ?, outcome_detail = ?, source = ?, sent_message_id = ?, "
            "similarity = ?, resolved_at = ?, updated_at = ?, draft_content = NULL, auto_queued = 0 "
            "WHERE id = ?",
            (status, detail, source, sent_message_id, similarity, now, now, draft_id),
        )

    # ------------------------------------------------------------------
    # Cache API (signatures and return values unchanged)
    # ------------------------------------------------------------------

    def save_draft(
        self,
        thread_id: str,
        last_message_id: str,
        draft_content: str,
        processing_info: Dict[str, Any] = None,
    ) -> bool:
        """
        Save a generated draft. An open draft for the same thread becomes
        "superseded"; a pending auto-draft notification for it carries over
        to the new draft, so Thunderbird is offered the newest text.

        Returns:
            True if save successful, False otherwise
        """
        try:
            now = _now()
            processing_info_json = json.dumps(processing_info or {})

            with connect(self.db_path, immediate=True) as conn:
                queued = (0, None, None)
                old = self._open_row(conn, thread_id)
                if old:
                    q = conn.execute(
                        "SELECT auto_queued, auto_subject, auto_queued_at FROM drafts WHERE id = ?",
                        (old[0],),
                    ).fetchone()
                    if q and q[0]:
                        queued = q
                    self._resolve(conn, old[0], STATUS_SUPERSEDED, DETAIL_NEWER_DRAFT)
                conn.execute(
                    "INSERT INTO drafts (user_id, thread_id, last_message_id, draft_content, "
                    "processing_info, status, created_at, updated_at, auto_queued, auto_subject, "
                    "auto_queued_at) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)",
                    (self.user_id, thread_id, last_message_id, draft_content, processing_info_json,
                     now, now, queued[0], queued[1], queued[2]),
                )

            logger.info(f"✅ Draft cached for thread {thread_id}")
            logger.info(f"   User: {self.user_id}")
            logger.info(f"   Message ID: {last_message_id}")
            logger.info(f"   Draft size: {len(draft_content or '')} chars")
            return True

        except Exception as e:
            logger.error(f"❌ Failed to save draft to cache: {e}")
            return False

    def get_draft(self, thread_id: str, last_message_id: str) -> Optional[Dict[str, Any]]:
        """
        Return the open draft for this thread if it was written for
        last_message_id, else None.
        """
        try:
            with connect(self.db_path) as conn:
                row = self._open_row(conn, thread_id)

            if not row:
                logger.info(f"ℹ️  No cached draft for thread {thread_id}")
                return None

            _id, cached_message_id, draft_content, processing_info_json, _created = row

            if cached_message_id != last_message_id:
                logger.info(f"⚠️  Cache mismatch for thread {thread_id}")
                logger.info(f"   Cached message ID: {cached_message_id}")
                logger.info(f"   Current message ID: {last_message_id}")
                logger.info(f"   Cache is stale — will regenerate draft")
                return None

            processing_info = json.loads(processing_info_json) if processing_info_json else {}
            logger.info(f"✅ Draft cache HIT for thread {thread_id}")
            logger.info(f"   User: {self.user_id}")
            logger.info(f"   Message ID: {last_message_id}")
            logger.info(f"   Draft size: {len(draft_content or '')} chars")

            return {
                "draft_content": draft_content,
                "processing_info": processing_info,
                "cached": True
            }

        except Exception as e:
            logger.error(f"❌ Failed to retrieve draft from cache: {e}")
            return None

    def delete_draft(self, thread_id: str) -> bool:
        """
        Mark the open draft for this thread "discarded" (the thread or draft
        was deleted). True on success, including when there was none.
        """
        try:
            with connect(self.db_path, immediate=True) as conn:
                row = self._open_row(conn, thread_id)
                if row:
                    self._resolve(conn, row[0], STATUS_DISCARDED, DETAIL_DELETED)

            logger.info(f"✅ Deleted cached draft for thread {thread_id}")
            return True

        except Exception as e:
            logger.error(f"❌ Failed to delete draft from cache: {e}")
            return False

    def invalidate_stale_cache(self, thread_id: str, last_message_id: str) -> bool:
        """
        If the open draft for this thread was written for a different
        last_message_id, mark it "superseded".

        Returns:
            True if a stale draft was resolved, False if valid or not found
        """
        try:
            with connect(self.db_path, immediate=True) as conn:
                row = self._open_row(conn, thread_id)
                if not row:
                    return False
                cached_message_id = row[1]
                stale = cached_message_id != last_message_id
                if stale:
                    self._resolve(conn, row[0], STATUS_SUPERSEDED, DETAIL_NEWER_MESSAGE)

            if stale:
                logger.warning(f"🗑️  [Stale Cache] Superseded cached draft for thread {thread_id}")
                logger.warning(f"   Cached message ID: {cached_message_id}")
                logger.warning(f"   Current message ID: {last_message_id}")
                logger.warning(f"   Reason: Last message in thread has changed")
                return True
            return False

        except Exception as e:
            logger.error(f"❌ Failed to validate cache staleness: {e}")
            return False

    def purge_expired(self, max_age_days: int = None) -> int:
        """Mark open drafts not updated within max_age_days "expired", and
        prune old history. Returns the number of drafts expired."""
        days = DRAFT_CACHE_TTL_DAYS if max_age_days is None else max_age_days
        cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
        history_cutoff = (datetime.utcnow() - timedelta(days=HISTORY_MAX_AGE_DAYS)).isoformat()
        try:
            now = _now()
            with connect(self.db_path, immediate=True) as conn:
                cur = conn.execute(
                    "UPDATE drafts SET status = ?, outcome_detail = ?, resolved_at = ?, updated_at = ?, "
                    "draft_content = NULL, auto_queued = 0 "
                    "WHERE user_id = ? AND status = 'open' AND updated_at < ?",
                    (STATUS_EXPIRED, DETAIL_AGED_OUT, now, now, self.user_id, cutoff),
                )
                expired = cur.rowcount or 0
                conn.execute(
                    "DELETE FROM drafts WHERE user_id = ? AND status != 'open' "
                    "AND COALESCE(resolved_at, updated_at) < ?",
                    (self.user_id, history_cutoff),
                )
                conn.execute(
                    "DELETE FROM drafts WHERE id IN (SELECT id FROM drafts "
                    "WHERE user_id = ? AND status != 'open' "
                    "ORDER BY COALESCE(resolved_at, updated_at) DESC, id DESC LIMIT -1 OFFSET ?)",
                    (self.user_id, HISTORY_MAX_ROWS),
                )
            if expired:
                logger.info(f"🗑️  Expired {expired} draft(s) older than {days}d for {self.user_id}")
            return expired
        except Exception as e:
            logger.error(f"❌ Failed to purge expired drafts: {e}")
            return 0

    def sync_with_thread(self, thread_id: str, last_message_id: Optional[str], last_sender: Optional[str]) -> Optional[str]:
        """
        Resolve the open draft for `thread_id` if the thread has moved past it.
        Called whenever a client reports the thread's messages (log / label).

        - The newest message is from the user: they replied. The draft is
          marked "sent" (no text to compare) and is not offered again.
        - The newest message differs from the one the draft was written for:
          "superseded".

        Returns the reason the draft was resolved, or None.
        """
        try:
            with connect(self.db_path, immediate=True) as conn:
                row = self._open_row(conn, thread_id)
                if not row:
                    return None
                cached_last_id = row[1]
                reason = None
                if last_sender and self._is_user(last_sender):
                    reason = "user replied in thread"
                    self._resolve(conn, row[0], STATUS_SENT, DETAIL_USER_REPLIED, source="thread",
                                  sent_message_id=last_message_id or None)
                elif last_message_id and cached_last_id not in (last_message_id, thread_id):
                    # cached_last_id == thread_id means the client never sent a
                    # message id when drafting, so there is nothing to compare.
                    reason = "newer message in thread"
                    self._resolve(conn, row[0], STATUS_SUPERSEDED, DETAIL_NEWER_MESSAGE, source="thread")
        except Exception as e:
            logger.error(f"❌ Failed to sync draft cache with thread: {e}")
            return None

        if reason:
            logger.info(f"🗑️  Draft cache cleared for thread {thread_id}: {reason}")
        return reason

    def _is_user(self, sender: str) -> bool:
        me = (self.user_id or "").strip().lower()
        return any(addr.strip().lower() == me for _, addr in getaddresses([sender]))

    def clear_all_drafts(self) -> bool:
        """
        Mark every open draft for this user "discarded". History is kept.

        Returns:
            True if clear successful, False otherwise
        """
        try:
            now = _now()
            with connect(self.db_path) as conn:
                conn.execute(
                    "UPDATE drafts SET status = ?, outcome_detail = ?, resolved_at = ?, updated_at = ?, "
                    "draft_content = NULL, auto_queued = 0 WHERE user_id = ? AND status = 'open'",
                    (STATUS_DISCARDED, DETAIL_CLEARED, now, now, self.user_id),
                )

            logger.info(f"✅ Cleared all cached drafts for user {self.user_id}")
            return True

        except Exception as e:
            logger.error(f"❌ Failed to clear draft cache: {e}")
            return False

    def get_cache_stats(self) -> Dict[str, Any]:
        """
        Statistics about the open drafts for this user.

        Returns:
            Dict with total_threads, cache_size_mb, created_at, updated_at
        """
        try:
            with connect(self.db_path) as conn:
                row = conn.execute(
                    "SELECT COUNT(*), SUM(LENGTH(draft_content)), MIN(created_at), MAX(updated_at) "
                    "FROM drafts WHERE user_id = ? AND status = 'open'",
                    (self.user_id,),
                ).fetchone()

            if not row:
                return {
                    "total_threads": 0,
                    "cache_size_mb": 0,
                    "created_at": None,
                    "updated_at": None
                }

            total, size_bytes, created_at, updated_at = row
            size_mb = (size_bytes or 0) / (1024 * 1024)

            return {
                "total_threads": total or 0,
                "cache_size_mb": round(size_mb, 2),
                "created_at": created_at,
                "updated_at": updated_at
            }

        except Exception as e:
            logger.error(f"❌ Failed to get cache stats: {e}")
            return {}

    # ------------------------------------------------------------------
    # Outcome tracking
    # ------------------------------------------------------------------

    def has_open_drafts(self) -> bool:
        with connect(self.db_path) as conn:
            return conn.execute(
                "SELECT 1 FROM drafts WHERE user_id = ? AND status = 'open' LIMIT 1",
                (self.user_id,),
            ).fetchone() is not None

    def open_draft_message_id(self, thread_id: str) -> Optional[str]:
        """last_message_id the thread's open draft was written for ("" if not
        recorded), or None when the thread has no open draft."""
        with connect(self.db_path) as conn:
            row = self._open_row(conn, thread_id)
        return None if not row else (row[1] or "")

    def open_thread_ids(self, candidates: Iterable[str]) -> List[str]:
        """The candidates (in their given order) that have an open draft."""
        cands = [c for c in dict.fromkeys(candidates) if c]
        if not cands:
            return []
        marks = ",".join("?" * len(cands))
        with connect(self.db_path) as conn:
            found = {r[0] for r in conn.execute(
                f"SELECT thread_id FROM drafts WHERE user_id = ? AND status = 'open' "
                f"AND thread_id IN ({marks})",
                (self.user_id, *cands),
            )}
        return [c for c in cands if c in found]

    def record_sent(
        self,
        thread_id: str,
        message_id: str,
        sent_at: Any,
        body: Optional[str] = None,
        source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        A message the user sent in `thread_id` (already normalised). Resolves
        the thread's open draft as sent / sent_edited, or does nothing.

        Idempotent: a message_id already recorded returns the stored outcome
        and changes nothing.

        Returns {"outcome": "sent"|"sent_edited"|"no_draft", "similarity": float|None}.
        """
        sent_dt = _parse_utc(sent_at)
        with connect(self.db_path, immediate=True) as conn:
            if message_id:
                prior = conn.execute(
                    "SELECT status, outcome_detail, similarity FROM drafts "
                    "WHERE user_id = ? AND sent_message_id = ? AND status IN (?, ?) "
                    "ORDER BY id DESC LIMIT 1",
                    (self.user_id, message_id, STATUS_SENT, STATUS_SENT_EDITED),
                ).fetchone()
                if prior:
                    return {"outcome": _response_outcome(prior[0], prior[1]), "similarity": prior[2]}

            row = self._open_row(conn, thread_id)
            if not row:
                return {"outcome": OUTCOME_NO_DRAFT, "similarity": None}
            draft_id, _last_id, draft_content, _info, created_at = row
            created_dt = _parse_utc(created_at)
            if sent_dt is not None and created_dt is not None and \
                    created_dt > sent_dt + timedelta(seconds=SENT_AT_CLOCK_SKEW_SECONDS):
                # The draft was written after this message was sent.
                return {"outcome": OUTCOME_NO_DRAFT, "similarity": None}

            if body is None or not str(body).strip():
                status, detail, similarity = STATUS_SENT_EDITED, DETAIL_NO_BODY, None
            else:
                similarity = round(reply_similarity(draft_content, body), 4)
                status = STATUS_SENT if similarity >= DRAFT_SENT_SIMILARITY_THRESHOLD else STATUS_SENT_EDITED
                detail = DETAIL_COMPARED
            self._resolve(conn, draft_id, status, detail, source=source,
                          sent_message_id=message_id or None, similarity=similarity)

        logger.info(
            f"Draft outcome for {self.user_id} thread {thread_id}: {status} "
            f"({detail}, similarity={similarity}, source={source}, message {message_id})"
        )
        return {"outcome": _response_outcome(status, detail), "similarity": similarity}

    def get_history(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Newest first. No draft text."""
        limit = max(1, min(int(limit or 50), HISTORY_MAX_ROWS))
        with connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT thread_id, last_message_id, status, created_at, resolved_at, "
                "sent_message_id, similarity, source FROM drafts WHERE user_id = ? "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (self.user_id, limit),
            ).fetchall()
        keys = ("thread_id", "last_message_id", "status", "created_at", "resolved_at",
                "sent_message_id", "similarity", "source")
        return [dict(zip(keys, r)) for r in rows]

    # ------------------------------------------------------------------
    # Thunderbird auto-draft queue
    # ------------------------------------------------------------------

    def queue_auto_draft(self, thread_id: str, draft_content: str, subject: str = "",
                         max_age: timedelta = timedelta(hours=24), max_per_user: int = 50) -> None:
        """Queue the open draft for this thread for Thunderbird. If there is
        no open draft (saving it failed), one is stored first."""
        now = _now()
        with connect(self.db_path, immediate=True) as conn:
            row = self._open_row(conn, thread_id)
            if row is None:
                conn.execute(
                    "INSERT INTO drafts (user_id, thread_id, last_message_id, draft_content, "
                    "processing_info, status, created_at, updated_at) VALUES (?, ?, ?, ?, '{}', 'open', ?, ?)",
                    (self.user_id, thread_id, thread_id, draft_content, now, now),
                )
                row = self._open_row(conn, thread_id)
            conn.execute(
                "UPDATE drafts SET auto_queued = 1, auto_subject = ?, auto_queued_at = ? WHERE id = ?",
                (subject, now, row[0]),
            )
            self._prune_queue_locked(conn, max_age, max_per_user)

    def unqueue_auto_draft(self, thread_id: str) -> None:
        """Take this thread off the Thunderbird queue; its draft stays open."""
        with connect(self.db_path) as conn:
            conn.execute(
                "UPDATE drafts SET auto_queued = 0 WHERE user_id = ? AND thread_id = ? AND auto_queued = 1",
                (self.user_id, thread_id),
            )

    def _prune_queue_locked(self, conn, max_age: timedelta, max_per_user: int) -> None:
        cutoff = (datetime.utcnow() - max_age).isoformat()
        conn.execute(
            "UPDATE drafts SET auto_queued = 0 WHERE user_id = ? AND auto_queued = 1 "
            "AND (status != 'open' OR auto_queued_at < ?)",
            (self.user_id, cutoff),
        )
        conn.execute(
            "UPDATE drafts SET auto_queued = 0 WHERE id IN (SELECT id FROM drafts "
            "WHERE user_id = ? AND auto_queued = 1 ORDER BY auto_queued_at DESC, id DESC "
            "LIMIT -1 OFFSET ?)",
            (self.user_id, max_per_user),
        )

    def take_auto_drafts(self, consume: bool = False, max_age: timedelta = timedelta(hours=24),
                         max_per_user: int = 50) -> List[Dict[str, Any]]:
        """Queued drafts, oldest first, as {thread_id, draft_content, subject,
        created_at}; with consume=True they are not returned again."""
        with connect(self.db_path, immediate=True) as conn:
            self._prune_queue_locked(conn, max_age, max_per_user)
            rows = conn.execute(
                "SELECT id, thread_id, draft_content, auto_subject, auto_queued_at FROM drafts "
                "WHERE user_id = ? AND auto_queued = 1 AND status = 'open' "
                "ORDER BY auto_queued_at, id",
                (self.user_id,),
            ).fetchall()
            if consume and rows:
                conn.execute(
                    f"UPDATE drafts SET auto_queued = 0 WHERE id IN ({','.join('?' * len(rows))})",
                    [r[0] for r in rows],
                )
        return [
            {"thread_id": r[1], "draft_content": r[2] or "", "subject": r[3] or "", "created_at": r[4]}
            for r in rows
        ]


def report_sent(
    user_id: str,
    source: str,
    items: Iterable[Any],
    normalize: Callable[[str], str],
) -> List[Dict[str, Any]]:
    """
    The logic behind POST /api/drafts/sent, shared with the IMAP Sent check.

    items: objects or dicts with thread_id, message_id, optional in_reply_to,
    sent_at, optional body. normalize: backend.main.normalize_thread_id.
    Returns [{thread_id (normalised), message_id, outcome}].
    """
    def field(it, name):
        return it.get(name) if isinstance(it, dict) else getattr(it, name, None)

    mgr = DraftCacheManager(user_id)
    results = []
    for it in items:
        tid = normalize(field(it, "thread_id") or "") or ""
        mid = (field(it, "message_id") or "").strip()
        # Clients do not always file a conversation under the id the draft was
        # stored under (Gmail's hex thread id vs the root Message-ID; IMAP mail
        # under the incoming Message-ID, which is the reply's In-Reply-To). Try
        # every id the client gave and use the first that has an open draft.
        candidates = [tid]
        for alt in list(field(it, "alt_thread_ids") or [])[:MAX_ALT_THREAD_IDS] + [field(it, "in_reply_to")]:
            if isinstance(alt, str) and alt.strip():
                candidates.append(normalize(alt.strip()) or "")
        matched = mgr.open_thread_ids(candidates)
        res = mgr.record_sent(matched[0] if matched else tid, mid,
                              field(it, "sent_at"), field(it, "body"), source)
        results.append({"thread_id": tid, "message_id": mid, "outcome": res["outcome"]})
    return results
