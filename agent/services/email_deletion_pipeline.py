"""
email_deletion_pipeline.py
==========================
Remove everything the server keeps about emails the user deleted in the
mailbox, so a deleted email can no longer be found by chat or pulled into a
draft. Used by ``POST /api/emails/deleted`` (backend/main.py), which the
add-ons and the IMAP deletion check (backend/services/imap_deletions.py) call.

What is deleted, per message or for a whole thread
--------------------------------------------------
Stage 1 - vectors
  * email body and attachment vectors in the user's configured vector store
    (Chroma / inbuilt at ``backend/data/{user}/vector_db/emails``, plus the old
    ``agent/data/{user}/vector_db`` while it has not been migrated; Pinecone,
    Weaviate), namespace
    ``sanitize_namespace(f"{user_id}_email_threads")``, matched on the
    ``thread_id`` / ``message_id`` / ``attachment_id`` metadata the store and
    chat pipelines write; through ``BaseVectorStore.delete_where``.
  * the legacy ``email_threads`` collection and the ``thread_summaries``
    collection in ``backend/data/{user}/vector_db/cdb_{user}``. Both are
    written by pipelines that use chromadb directly (no vector-client
    abstraction exists for them), so they are cleaned the same way. A thread
    summary is built from every message, so it goes when any message goes.
Stage 2 - tracking rows (SQLite, through agent.sqlite_db)
  * ``email_embeddings``, ``attachment_processing``, ``email_labels`` (when
    the whole thread goes or the label was computed from a deleted message),
    ``thread_summaries`` in ``sql_data/chat_thread_processing.db``
  * the IMAP user_emails cache (agent_backend), through its public
    ``delete_cached_email``
  * the cached draft (``draft_cache.db``) through ``DraftCacheManager.delete_draft``
    when the whole thread goes or the draft was written for a deleted message
Stage 3 - files
  * ``log_emails/{thread}/`` (whole thread) or the deleted messages inside
    ``{thread}.json``; ``store_attachments/{thread}/`` (whole thread) or the
    deleted messages' ``{message_id}_*`` files and ``{message_id}_metadata.json``

Order: a stage only runs when every earlier stage succeeded. A failure leaves
the message looking "still present" (tracking rows and files are what tell a
retry what to delete), and a retry finishes the job. Everything is idempotent:
deleting what is not there is success with zero counts.

Nothing here logs message content: ids and counts only.
"""

import json
import logging
import os
import re
import shutil
from typing import Any, Dict, Iterable, List, Optional, Set

from agent import data_paths
from agent.sqlite_db import connect

logger = logging.getLogger(__name__)

# Per-user mail data (log_emails, sql_data, vector_db, ...).
BACKEND_DATA_DIR = data_paths.DATA_DIR

MAX_MESSAGE_IDS = 500

_LOCAL_VECTOR_PROVIDERS = ("chroma", "local", "inbuilt", "manotr")


def sanitize_namespace(namespace: str) -> str:
    """Same rule as chat_pipeline / store_pipeline ([a-zA-Z0-9._-])."""
    sanitized = namespace.replace("@", ".").replace(":", "_")
    return re.sub(r"[^a-zA-Z0-9._\-]", "_", sanitized)


def message_id_variants(message_id: str) -> Set[str]:
    """Clients send Message-IDs with or without angle brackets; match both."""
    raw = (message_id or "").strip()
    core = raw.strip("<>").strip()
    if not core:
        return set()
    return {raw, core, f"<{core}>"}


def _empty_counts() -> Dict[str, int]:
    return {"vectors": 0, "tracking_rows": 0, "files": 0, "drafts": 0}


def _inside(path: str, base: str) -> bool:
    """True if ``path`` resolves to a location strictly inside ``base``."""
    real_base = os.path.realpath(base)
    real = os.path.realpath(path)
    return real != real_base and real.startswith(real_base + os.sep)


def _count_files(path: str) -> int:
    if os.path.isfile(path):
        return 1
    return sum(len(files) for _d, _s, files in os.walk(path))


def _table_exists(conn, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _placeholders(values: Iterable[Any]) -> str:
    return ",".join("?" for _ in values)


class EmailDeletionPipeline:
    """Delete stored data for deleted emails of one user.

    Built like every other pipeline: ``EmailDeletionPipeline(user_id=...,
    effective_settings=None)`` loads the user's encrypted settings through
    SettingsManager, so the vector store cleaned is the one the user's
    pipelines write to.
    """

    def __init__(self, user_id: Optional[str] = None, effective_settings: Optional[Dict] = None):
        self.user_id = user_id
        if effective_settings is None and user_id:
            from agent.services.settings_manager import SettingsManager
            effective_settings = SettingsManager(user_id).get_settings(setting_type="general") or {}
        self.effective_settings = dict(effective_settings or {})
        # Same fallback ChatWithThreadPipeline applies: a user without saved
        # settings had their vectors written to the inbuilt (Chroma) store.
        for key in ("vector_provider", "embedding_provider"):
            if not self.effective_settings.get(key):
                self.effective_settings[key] = "inbuilt"

    # ------------------------------------------------------------------
    # paths
    # ------------------------------------------------------------------

    def _user_dir(self) -> str:
        return data_paths.user_dir(self.user_id)

    def _tracking_db(self) -> str:
        return os.path.join(self._user_dir(), "sql_data", "chat_thread_processing.db")

    def _draft_db(self) -> str:
        return os.path.join(self._user_dir(), "sql_data", "draft_cache.db")

    def _thread_dir(self, kind: str, thread_id: str) -> Optional[str]:
        """log_emails/{thread} or store_attachments/{thread}; None if the
        thread id would resolve outside that folder."""
        base = os.path.join(self._user_dir(), kind)
        path = os.path.join(base, thread_id)
        return path if _inside(path, base) else None

    # ------------------------------------------------------------------
    # discovery (read-only; runs before anything is deleted)
    # ------------------------------------------------------------------

    def _tracking_rows_for_thread(self, thread_id: str) -> Dict[str, List[tuple]]:
        out = {"email_embeddings": [], "attachment_processing": [], "email_labels": []}
        db = self._tracking_db()
        if not os.path.exists(db):
            return out
        with connect(db, create_dirs=False) as conn:
            if _table_exists(conn, "email_embeddings"):
                out["email_embeddings"] = conn.execute(
                    "SELECT message_id FROM email_embeddings WHERE user_id=? AND thread_id=?",
                    (self.user_id, thread_id)).fetchall()
            if _table_exists(conn, "attachment_processing"):
                out["attachment_processing"] = conn.execute(
                    "SELECT message_id, attachment_id FROM attachment_processing "
                    "WHERE user_id=? AND thread_id=?", (self.user_id, thread_id)).fetchall()
            if _table_exists(conn, "email_labels"):
                out["email_labels"] = conn.execute(
                    "SELECT last_process_message_id FROM email_labels WHERE user_id=? AND thread_id=?",
                    (self.user_id, thread_id)).fetchall()
        return out

    def _log_message_ids(self, thread_id: str) -> Set[str]:
        d = self._thread_dir("log_emails", thread_id)
        path = os.path.join(d, f"{thread_id}.json") if d else None
        if not path or not os.path.isfile(path):
            return set()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {m.get("message_id") for m in data.get("messages", []) if m.get("message_id")}
        except (OSError, ValueError, AttributeError):
            return set()

    def _attachment_metadata(self, thread_id: str) -> List[Dict[str, Any]]:
        d = self._thread_dir("store_attachments", thread_id)
        if not d or not os.path.isdir(d):
            return []
        metas = []
        for name in os.listdir(d):
            if not name.endswith("_metadata.json"):
                continue
            try:
                with open(os.path.join(d, name), "r", encoding="utf-8") as f:
                    meta = json.load(f)
                if isinstance(meta, dict):
                    meta["_file"] = name
                    metas.append(meta)
            except (OSError, ValueError):
                continue
        return metas

    def _plan(self, thread_id: str, message_ids: Optional[List[str]], whole_thread: bool) -> Dict[str, Any]:
        rows = self._tracking_rows_for_thread(thread_id)
        metas = self._attachment_metadata(thread_id)

        known: Set[str] = set()
        known.update(r[0] for r in rows["email_embeddings"] if r[0])
        known.update(r[0] for r in rows["attachment_processing"] if r[0])
        known.update(r[0] for r in rows["email_labels"] if r[0])
        known.update(self._log_message_ids(thread_id))
        known.update(m.get("message_id") for m in metas if m.get("message_id"))
        known.discard(thread_id)  # attachment rows fall back to the thread id

        if whole_thread:
            variants: Set[str] = set()
            for mid in known:
                variants |= message_id_variants(mid)
            return {"whole": True, "variants": variants, "attachment_ids": set()}

        variants = set()
        for mid in message_ids or []:
            variants |= message_id_variants(mid)

        attachment_ids: Set[str] = set()
        prefixes = tuple(f"{v}_" for v in variants)
        for msg_id, att_id in rows["attachment_processing"]:
            if att_id and (msg_id in variants or att_id.startswith(prefixes)):
                attachment_ids.add(att_id)
        for meta in metas:
            if meta.get("message_id") in variants:
                for att in meta.get("attachments", []) or []:
                    if isinstance(att, dict) and att.get("filename"):
                        attachment_ids.add(att["filename"])
        d = self._thread_dir("store_attachments", thread_id)
        if d and os.path.isdir(d):
            for name in os.listdir(d):
                if name.startswith(prefixes) and not name.endswith("_metadata.json"):
                    attachment_ids.add(name)
        return {"whole": False, "variants": variants, "attachment_ids": attachment_ids}

    # ------------------------------------------------------------------
    # stage 1: vectors
    # ------------------------------------------------------------------

    def _is_local_provider(self) -> bool:
        return str(self.effective_settings.get("vector_provider") or "").lower() in _LOCAL_VECTOR_PROVIDERS

    def _vector_client(self):
        """The user's vector client, built the way the pipelines build it
        (EmbeddingService -> get_vector_client). None when the user has a
        local (Chroma) store that was never created, in either the current
        location or the old agent/data one - nothing to delete, and building
        the client would create an empty store. Building a local client
        migrates an old store into the current location first."""
        if self._is_local_provider() and not (
                os.path.isdir(data_paths.vector_dir(self.user_id))
                or os.path.isdir(data_paths.old_agent_vector_dir(self.user_id))):
            return None
        from agent.services.embeddings import EmbeddingService
        service = EmbeddingService({**self.effective_settings, "user_id": self.user_id})
        return service.vector_client

    def _unmigrated_vector_client(self, main_client):
        """A client on the old {AGENT_DATA_DIR}/{user}/vector_db store, if that
        store is still there after the main client was built (its migration
        was skipped or failed) and is not the store ``main_client`` opened.
        None otherwise."""
        if not self._is_local_provider():
            return None
        old_path = data_paths.old_agent_vector_dir(self.user_id)
        if not os.path.isdir(old_path):
            return None
        opened = getattr(main_client, "persistent_path", None)
        if opened and os.path.realpath(opened) == os.path.realpath(old_path):
            return None
        from agent.vector.chroma_client import ChromaDBClient
        return ChromaDBClient(settings={"user_id": self.user_id}, path=old_path)

    def delete_thread_vectors(self, thread_id: str) -> int:
        """Delete every live email/attachment vector of ``thread_id`` (already
        normalized) from the user's vector store, including an old store that
        has not been migrated yet. Returns the count; raises on failure.
        Used by POST /api/reset-and-reprocess-thread."""
        return self._delete_main_vectors(thread_id, {"whole": True, "variants": set(), "attachment_ids": set()})

    def _filters(self, thread_id: str, plan: Dict[str, Any]) -> List[Dict[str, Any]]:
        if plan["whole"]:
            return [{"thread_id": thread_id}]
        filters = []
        if plan["variants"]:
            filters.append({"$and": [{"thread_id": thread_id},
                                     {"message_id": {"$in": sorted(plan["variants"])}}]})
        if plan["attachment_ids"]:
            filters.append({"$and": [{"thread_id": thread_id},
                                     {"attachment_id": {"$in": sorted(plan["attachment_ids"])}}]})
        return filters

    def _delete_main_vectors(self, thread_id: str, plan: Dict[str, Any]) -> int:
        filters = self._filters(thread_id, plan)
        if not filters:
            return 0
        client = self._vector_client()
        if client is None:
            return 0
        namespace = sanitize_namespace(f"{self.user_id}_email_threads")
        prefix = f"{self.user_id}_{thread_id}_"
        total = 0
        clients = [client]
        old_client = self._unmigrated_vector_client(client)
        if old_client is not None:
            clients.append(old_client)
        for c in clients:
            for where in filters:
                total += self._run(c.delete_where(namespace, where, id_prefix=prefix))
        return total

    @staticmethod
    def _run(coro):
        """Run a vector-client coroutine from sync code (routes call this from
        the thread pool, the IMAP check from its own thread)."""
        import asyncio
        import concurrent.futures

        def _in_new_loop():
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(coro)
            finally:
                loop.close()

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return _in_new_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_in_new_loop).result()

    @staticmethod
    def _chroma_collection(path: str, name: str):
        """Existing collection in a direct-chromadb store, or None."""
        if not os.path.isdir(path):
            return None
        try:
            import chromadb
        except ImportError:
            return None  # without chromadb these stores are never written
        client = chromadb.PersistentClient(path=path)
        names = [c if isinstance(c, str) else getattr(c, "name", None) for c in client.list_collections()]
        if name not in names:
            return None
        return client.get_collection(name=name)

    def _delete_cdb_vectors(self, thread_id: str, plan: Dict[str, Any]) -> int:
        """Legacy email_threads + thread_summaries in backend/data/{user}/vector_db/cdb_{user}."""
        path = data_paths.legacy_vector_dir(self.user_id)
        if not os.path.isdir(path):
            return 0
        total = 0
        legacy = self._chroma_collection(path, "email_threads")
        if legacy is not None:
            for where in self._filters(thread_id, plan):
                ids = legacy.get(where=where, include=[]).get("ids") or []
                if ids:
                    legacy.delete(ids=list(ids))
                    total += len(ids)
        summaries = self._chroma_collection(path, "thread_summaries")
        if summaries is not None:
            summary_id = f"{self.user_id}_{thread_id}_summary"
            ids = summaries.get(ids=[summary_id], include=[]).get("ids") or []
            if ids:
                summaries.delete(ids=list(ids))
                total += len(ids)
        return total

    # ------------------------------------------------------------------
    # stage 2: tracking rows, caches, draft
    # ------------------------------------------------------------------

    def _delete_tracking_rows(self, thread_id: str, plan: Dict[str, Any]) -> int:
        db = self._tracking_db()
        if not os.path.exists(db):
            return 0
        uid, total = self.user_id, 0
        variants = sorted(plan["variants"])
        att_ids = sorted(plan["attachment_ids"])
        with connect(db, create_dirs=False, immediate=True) as conn:
            if _table_exists(conn, "email_embeddings"):
                if plan["whole"]:
                    cur = conn.execute("DELETE FROM email_embeddings WHERE user_id=? AND thread_id=?", (uid, thread_id))
                    total += cur.rowcount
                elif variants:
                    cur = conn.execute(
                        f"DELETE FROM email_embeddings WHERE user_id=? AND thread_id=? "
                        f"AND message_id IN ({_placeholders(variants)})", (uid, thread_id, *variants))
                    total += cur.rowcount
            if _table_exists(conn, "attachment_processing"):
                if plan["whole"]:
                    cur = conn.execute("DELETE FROM attachment_processing WHERE user_id=? AND thread_id=?", (uid, thread_id))
                    total += cur.rowcount
                else:
                    for col, vals in (("message_id", variants), ("attachment_id", att_ids)):
                        if vals:
                            cur = conn.execute(
                                f"DELETE FROM attachment_processing WHERE user_id=? AND thread_id=? "
                                f"AND {col} IN ({_placeholders(vals)})", (uid, thread_id, *vals))
                            total += cur.rowcount
            if _table_exists(conn, "email_labels"):
                if plan["whole"]:
                    cur = conn.execute("DELETE FROM email_labels WHERE user_id=? AND thread_id=?", (uid, thread_id))
                    total += cur.rowcount
                elif variants:
                    # The cached label short-circuits relabelling while the last
                    # message is unchanged; drop it if that message is gone.
                    cur = conn.execute(
                        f"DELETE FROM email_labels WHERE user_id=? AND thread_id=? "
                        f"AND last_process_message_id IN ({_placeholders(variants)})", (uid, thread_id, *variants))
                    total += cur.rowcount
            if _table_exists(conn, "thread_summaries"):
                cur = conn.execute("DELETE FROM thread_summaries WHERE user_id=? AND thread_id=?", (uid, thread_id))
                total += cur.rowcount
        return total

    def _delete_cached_emails(self, plan: Dict[str, Any], usernames: List[str]) -> int:
        cores = {v.strip("<>") for v in plan["variants"]}
        if not cores:
            return 0
        try:
            from agent_backend.database.user_emails_db import delete_cached_email
        except ImportError:
            return 0  # that store is not part of this deployment
        total = 0
        for username in usernames:
            for core in sorted(cores):
                total += delete_cached_email(username, f"msgid:{core}") or 0
        return total

    def _cached_draft_message_id(self, thread_id: str) -> Optional[str]:
        """last_message_id of the cached draft (read-only), "" if there is a
        draft whose message cannot be read, None if there is no draft."""
        from agent.services.draft_cache_manager import DraftCacheManager
        if not DraftCacheManager.store_exists(self.user_id):
            return None
        try:
            return DraftCacheManager(self.user_id).open_draft_message_id(thread_id)
        except Exception:
            return ""  # unreadable: treat as "a draft may be there"

    def _delete_draft(self, thread_id: str, plan: Dict[str, Any]) -> int:
        cached_for = self._cached_draft_message_id(thread_id)
        if cached_for is None:
            return 0
        if not plan["whole"] and cached_for and cached_for not in plan["variants"]:
            return 0
        from agent.services.draft_cache_manager import DraftCacheManager
        if not DraftCacheManager(self.user_id).delete_draft(thread_id):
            raise RuntimeError("delete_draft returned False")
        return 1

    # ------------------------------------------------------------------
    # stage 3: files
    # ------------------------------------------------------------------

    def _delete_files(self, thread_id: str, plan: Dict[str, Any]) -> int:
        removed = 0
        log_dir = self._thread_dir("log_emails", thread_id)
        att_dir = self._thread_dir("store_attachments", thread_id)

        if plan["whole"]:
            for d in (log_dir, att_dir):
                if d and os.path.isdir(d):
                    n = _count_files(d)
                    shutil.rmtree(d)
                    removed += n
            return removed

        variants = plan["variants"]
        if log_dir and os.path.isdir(log_dir):
            path = os.path.join(log_dir, f"{thread_id}.json")
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                messages = data.get("messages", []) if isinstance(data, dict) else []
                kept = [m for m in messages if m.get("message_id") not in variants]
                if len(kept) != len(messages):
                    if kept:
                        data["messages"] = kept
                        tmp = path + ".tmp"
                        with open(tmp, "w", encoding="utf-8") as f:
                            json.dump(data, f, indent=2, ensure_ascii=False)
                        os.replace(tmp, path)
                    else:
                        removed += _count_files(log_dir)
                        shutil.rmtree(log_dir)

        if att_dir and os.path.isdir(att_dir):
            targets: Set[str] = set()
            prefixes = tuple(f"{v}_" for v in variants)
            for name in os.listdir(att_dir):
                if name.startswith(prefixes):
                    targets.add(os.path.join(att_dir, name))
            for v in variants:
                meta_path = os.path.join(att_dir, f"{v}_metadata.json")
                if not os.path.isfile(meta_path):
                    continue
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        meta = json.load(f)
                    for att in meta.get("attachments", []) or []:
                        fp = att.get("filepath") if isinstance(att, dict) else None
                        if fp:
                            targets.add(fp)
                except (OSError, ValueError, AttributeError):
                    pass
                targets.add(meta_path)
            for fp in targets:
                if _inside(fp, att_dir) and os.path.isfile(fp):
                    os.remove(fp)
                    removed += 1
            if not os.listdir(att_dir):
                os.rmdir(att_dir)
        return removed

    # ------------------------------------------------------------------
    # entry point
    # ------------------------------------------------------------------

    def delete(
        self,
        thread_id: str,
        message_ids: Optional[List[str]] = None,
        whole_thread: bool = False,
        cache_usernames: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Delete stored data for ``message_ids`` of ``thread_id`` (already
        normalized), or for the whole thread. Returns
        ``{"success", "thread_id", "deleted": {...counts}, "errors": [...],
        "draft_removed": bool}``."""
        counts = _empty_counts()
        errors: List[str] = []
        result = {"success": False, "thread_id": thread_id, "deleted": counts,
                  "errors": errors, "draft_removed": False}
        usernames = sorted({u.strip().lower() for u in [self.user_id, *(cache_usernames or [])] if u and u.strip()})

        try:
            plan = self._plan(thread_id, message_ids, whole_thread)
        except Exception as e:
            logger.warning("Deletion plan failed for thread %s: %s", thread_id, type(e).__name__)
            errors.append("could not read tracking data")
            return result

        # Stage 1: vectors. Any failure stops here, so tracking rows and files
        # still say the message exists and a retry knows what to delete.
        for label, fn in (
            ("vector store", lambda: self._delete_main_vectors(thread_id, plan)),
            ("summary store", lambda: self._delete_cdb_vectors(thread_id, plan)),
        ):
            try:
                counts["vectors"] += fn()
            except Exception as e:
                logger.warning("Deleting from %s failed for thread %s: %s", label, thread_id, type(e).__name__)
                errors.append(f"{label} could not be cleaned")
        if errors:
            return result

        # Stage 2: tracking rows and caches.
        for label, key, fn in (
            ("tracking database", "tracking_rows", lambda: self._delete_tracking_rows(thread_id, plan)),
            ("email cache", "tracking_rows", lambda: self._delete_cached_emails(plan, usernames)),
            ("draft cache", "drafts", lambda: self._delete_draft(thread_id, plan)),
        ):
            try:
                counts[key] += fn()
            except Exception as e:
                logger.warning("Deleting from %s failed for thread %s: %s", label, thread_id, type(e).__name__)
                errors.append(f"{label} could not be cleaned")
        result["draft_removed"] = counts["drafts"] > 0
        if errors:
            return result

        # Stage 3: files.
        try:
            counts["files"] += self._delete_files(thread_id, plan)
        except Exception as e:
            logger.warning("Deleting files failed for thread %s: %s", thread_id, type(e).__name__)
            errors.append("stored files could not be removed")
            return result

        result["success"] = True
        logger.info(
            "Deleted data for %s in thread %s: %d vectors, %d rows, %d files, %d drafts",
            "whole thread" if plan["whole"] else f"{len(message_ids or [])} message(s)",
            thread_id, counts["vectors"], counts["tracking_rows"], counts["files"], counts["drafts"],
        )
        return result
