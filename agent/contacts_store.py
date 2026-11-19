"""
agent/contacts_store.py -- the one place the chat agent opens its contacts vectors.

Each mailbox has its own ChromaDB store at ``contacts_dir(account_email)``
(= ``{DATA_DIR}/{mailbox}/contacts/``) with one collection, ``contacts``.

Rows keep the shape they had in the old shared store:

* id        ``u{chat_user_id}_{account_email}_{contact_email}``
* document  ``"{name} ---- {email}"`` (or just the email)
* metadata  ``user_id`` (chat user id from app.db), ``account_email``,
            ``email``, ``name``, ``source``

so a mailbox connected by two chat users still holds one row per
(chat user, contact) inside that mailbox's store.

Writers (``agent/tool.py`` contact sync after a fetch, ``agent_backend/main.py``
sync after connecting an account) call :func:`embed_and_upsert`; lookups
(``search_participants``) call :func:`query_contacts` with the accounts of the
current session. A lookup only ever opens the stores of the accounts it is
given, so it cannot return another mailbox's contacts.

Before this module, every contact lived in ONE shared store at
``agent_backend/database/chroma_db`` (``CHROMA_DB_PATH`` overrides it).
:func:`migrate_shared_contacts` copies those rows into the per-mailbox stores;
``CHROMA_DB_PATH`` now only names that old store. Run it by hand with::

    python -m agent.contacts_store --dry-run
    python -m agent.contacts_store

The collection is created exactly as before (``get_or_create_collection`` with
no metadata, i.e. Chroma's default ``l2`` space), so migrated vectors and new
ones from ``call_embed_api`` are compared the same way the old store compared
them.
"""

import datetime
import json
import logging
import os
import tempfile
import threading
from typing import Dict, Iterable, List, Optional, Tuple

from agent.data_paths import DATA_DIR, contacts_dir

logger = logging.getLogger("openmailbot.contacts")

COLLECTION = "contacts"

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_SHARED_PATH = os.path.join(_REPO_ROOT, "agent_backend", "database", "chroma_db")

MIGRATION_MARKER = os.path.join(DATA_DIR, ".contacts_per_mailbox_migrated.json")
_MIGRATION_PAGE = 500

_migration_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Client / collection
# ---------------------------------------------------------------------------

def _open_client(path: str):
    """A Chroma client on ``path``. Tests replace this with an in-memory stand-in."""
    import chromadb
    from chromadb.config import Settings as ChromaSettings

    return chromadb.PersistentClient(path=path, settings=ChromaSettings(anonymized_telemetry=False))


def _norm(account_email) -> str:
    return str(account_email or "").strip().lower()


def store_path(account_email: str) -> str:
    return contacts_dir(account_email)


def get_collection(account_email: str):
    """This mailbox's ``contacts`` collection, created if missing (same call as the old store)."""
    path = store_path(account_email)
    os.makedirs(path, exist_ok=True)
    return _open_client(path).get_or_create_collection(name=COLLECTION)


def shared_store_path() -> str:
    """The OLD shared store. Only the migration reads it."""
    raw = (os.getenv("CHROMA_DB_PATH") or "").strip()
    return os.path.abspath(raw) if raw else _DEFAULT_SHARED_PATH


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def _usable_embedding(emb) -> bool:
    """A real vector: a non-empty list of numbers that is not all zeros."""
    if not isinstance(emb, (list, tuple)) or not emb:
        return False
    try:
        return any(float(x) != 0.0 for x in emb)
    except (TypeError, ValueError):
        return False


def embed_and_upsert(account_email: str, docs: List[str], metas: List[Dict], ids: List[str]) -> List[str]:
    """Embed ``docs`` and upsert them into ``account_email``'s store.

    Every row must belong to that mailbox (``metadata["account_email"]``);
    a row for another mailbox raises instead of landing in the wrong store.

    A row whose embedding could not be made is left out (a contact stored
    with an empty vector can never be found by name). Returns the ids that
    were stored, so the caller can record only those as synced and try the
    rest again next time.
    """
    if not docs:
        return []
    if not (len(docs) == len(metas) == len(ids)):
        raise ValueError("docs, metas and ids must have the same length")
    wanted = _norm(account_email)
    for meta in metas:
        if _norm(meta.get("account_email")) != wanted:
            raise ValueError("contact row belongs to a different mailbox than the target store")

    from agent.utils import call_embed_api

    keep_docs, keep_metas, keep_ids, embeddings = [], [], [], []
    for doc, meta, row_id in zip(docs, metas, ids):
        emb = call_embed_api(doc)
        if not _usable_embedding(emb):
            continue
        keep_docs.append(doc)
        keep_metas.append(meta)
        keep_ids.append(row_id)
        embeddings.append(list(emb))
    skipped = len(ids) - len(keep_ids)
    if skipped:
        logger.warning("Contacts for mailbox %s: %d of %d not stored, the embedding service gave no vector",
                       wanted, skipped, len(ids))
    if keep_ids:
        get_collection(account_email).upsert(documents=keep_docs, embeddings=embeddings,
                                             metadatas=keep_metas, ids=keep_ids)
    return keep_ids


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------

def query_contacts(account_emails: Iterable[str], query_embedding, n_results: int = 5
                   ) -> List[Tuple[str, Dict, float]]:
    """Nearest contacts across the given mailboxes, merged by distance (closest first).

    Opens only the stores of ``account_emails``; a mailbox with no store yet
    contributes nothing (no empty store is created). Rows whose metadata names
    another mailbox are dropped as a second guard. Returns at most
    ``n_results`` ``(document, metadata, distance)`` tuples.
    """
    merged: List[Tuple[str, Dict, float]] = []
    seen_accounts = set()
    for account in account_emails or []:
        acc = _norm(account)
        if not acc or acc in seen_accounts:
            continue
        seen_accounts.add(acc)
        try:
            path = store_path(acc)
        except ValueError:
            continue
        if not os.path.isdir(path):
            continue
        try:
            collection = _open_client(path).get_or_create_collection(name=COLLECTION)
            count = collection.count()
            if not count:
                continue
            res = collection.query(query_embeddings=[query_embedding], n_results=min(n_results, count))
        except Exception as e:
            logger.warning("Contacts lookup failed for mailbox %s: %s", acc, type(e).__name__)
            continue
        docs = (res.get("documents") or [[]])[0] or []
        metas = (res.get("metadatas") or [[]])[0] or []
        dists = (res.get("distances") or [[]])[0] or []
        for doc, meta, dist in zip(docs, metas, dists):
            meta = meta or {}
            if _norm(meta.get("account_email")) != acc:
                continue
            merged.append((doc, meta, float(dist)))
    merged.sort(key=lambda row: row[2])
    return merged[:n_results]


# ---------------------------------------------------------------------------
# Migration from the old shared store
# ---------------------------------------------------------------------------

def _read_marker() -> Optional[Dict]:
    try:
        with open(MIGRATION_MARKER, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_marker(data: Dict) -> None:
    os.makedirs(os.path.dirname(MIGRATION_MARKER), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(MIGRATION_MARKER), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, MIGRATION_MARKER)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _as_list(vector):
    if vector is None:
        return None
    if hasattr(vector, "tolist"):
        vector = vector.tolist()
    return [float(x) for x in vector]


def _column(page: Dict, key: str, n: int) -> list:
    col = page.get(key)
    if col is None:
        return [None] * n
    return list(col)


def migrate_shared_contacts(dry_run: bool = False, force: bool = False,
                            page_size: int = _MIGRATION_PAGE) -> Dict:
    """Copy contacts from the old shared store into one store per mailbox.

    * reads the shared ``contacts`` collection in pages (ids, documents,
      metadatas, embeddings) and never writes to it;
    * groups rows by ``metadata["account_email"]``; a row without one is
      counted (``no_account``) and left behind; a row without a stored
      embedding is counted (``no_embedding``) and left behind (never re-embedded);
    * copies only ids the target store does not already hold, with the stored
      embedding, so a newer row written there since is never overwritten;
    * writes the marker file only after a full pass with no failures, and
      skips the work on later calls while the marker names the same source.

    Returns counts (and mailbox ids); never contact names or addresses.
    """
    with _migration_lock:
        source = shared_store_path()
        summary: Dict = {
            "source": source,
            "dry_run": dry_run,
            "status": "",
            "read": 0,
            "copied": 0,
            "already_present": 0,
            "no_account": 0,
            "no_embedding": 0,
            "invalid_account": 0,
            "failed": 0,
            "mailboxes": {},
        }

        marker = _read_marker()
        if marker and marker.get("source") == source and not force:
            summary["status"] = "already_migrated"
            return summary

        if not os.path.isdir(source):
            summary["status"] = "no_source"
            return summary

        try:
            old = _open_client(source).get_collection(name=COLLECTION)
        except Exception:
            summary["status"] = "no_collection"
            return summary

        space = (getattr(old, "metadata", None) or {}).get("hnsw:space")
        if space not in (None, "l2"):
            # New stores are created with the default space; refuse rather than mix metrics.
            logger.error("Contacts migration stopped: shared store uses distance %r, new stores use l2", space)
            summary["status"] = "distance_mismatch"
            summary["failed"] = 1
            return summary

        offset = 0
        while True:
            try:
                page = old.get(include=["documents", "metadatas", "embeddings"], limit=page_size, offset=offset)
            except Exception as e:
                logger.error("Contacts migration: reading the shared store failed at offset %d: %s",
                             offset, type(e).__name__)
                summary["failed"] += 1
                break
            ids = list(page.get("ids") or [])
            if not ids:
                break
            n = len(ids)
            offset += n
            summary["read"] += n
            docs = _column(page, "documents", n)
            metas = _column(page, "metadatas", n)
            embs = _column(page, "embeddings", n)

            groups: Dict[str, Dict[str, list]] = {}
            for rid, doc, meta, emb in zip(ids, docs, metas, embs):
                meta = meta or {}
                acc = _norm(meta.get("account_email"))
                if not acc:
                    summary["no_account"] += 1
                    continue
                try:
                    store_path(acc)
                except ValueError:
                    summary["invalid_account"] += 1
                    continue
                vector = _as_list(emb)
                if vector is None:
                    summary["no_embedding"] += 1
                    continue
                g = groups.setdefault(acc, {"ids": [], "docs": [], "metas": [], "embs": []})
                g["ids"].append(rid)
                g["docs"].append(doc if doc is not None else "")
                g["metas"].append(meta)
                g["embs"].append(vector)

            for acc, g in groups.items():
                box = summary["mailboxes"].setdefault(acc, {"copied": 0, "already_present": 0, "failed": 0})
                try:
                    path = store_path(acc)
                    target, present = None, set()
                    if os.path.isdir(path):
                        client = _open_client(path)
                        try:
                            target = (client.get_collection(name=COLLECTION) if dry_run
                                      else client.get_or_create_collection(name=COLLECTION))
                        except Exception:
                            target = None  # dry run, store dir without a collection yet
                        if target is not None:
                            present = set(target.get(ids=g["ids"], include=[]).get("ids") or [])
                    keep = [i for i, rid in enumerate(g["ids"]) if rid not in present]
                    box["already_present"] += len(g["ids"]) - len(keep)
                    summary["already_present"] += len(g["ids"]) - len(keep)
                    if not keep:
                        continue
                    if dry_run:
                        box["copied"] += len(keep)
                        summary["copied"] += len(keep)
                        continue
                    if target is None:
                        target = get_collection(acc)
                    new_ids = [g["ids"][i] for i in keep]
                    target.upsert(
                        ids=new_ids,
                        documents=[g["docs"][i] for i in keep],
                        metadatas=[g["metas"][i] for i in keep],
                        embeddings=[g["embs"][i] for i in keep],
                    )
                    landed = set(target.get(ids=new_ids, include=[]).get("ids") or [])
                    missing = len(set(new_ids) - landed)
                    box["copied"] += len(new_ids) - missing
                    summary["copied"] += len(new_ids) - missing
                    box["failed"] += missing
                    summary["failed"] += missing
                except Exception as e:
                    logger.error("Contacts migration: writing mailbox %s failed: %s", acc, type(e).__name__)
                    box["failed"] += len(g["ids"])
                    summary["failed"] += len(g["ids"])

            if n < page_size:
                break

        if summary["failed"]:
            summary["status"] = "incomplete"
        elif dry_run:
            summary["status"] = "dry_run"
        else:
            summary["status"] = "migrated"
            _write_marker({
                "source": source,
                "finished_at": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                **{k: summary[k] for k in ("read", "copied", "already_present", "no_account",
                                           "no_embedding", "invalid_account")},
                "mailboxes": sorted(summary["mailboxes"]),
            })

        logger.info(
            "Contacts migration %s: read=%d copied=%d already_present=%d no_account=%d "
            "no_embedding=%d invalid_account=%d failed=%d mailboxes=%s",
            summary["status"], summary["read"], summary["copied"], summary["already_present"],
            summary["no_account"], summary["no_embedding"], summary["invalid_account"],
            summary["failed"], sorted(summary["mailboxes"]),
        )
        return summary


def migrate_shared_contacts_safely() -> None:
    """Startup hook: run the migration, never raise."""
    try:
        migrate_shared_contacts()
    except Exception as e:
        logger.error("Contacts migration failed (non-fatal): %s", type(e).__name__)


def _main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Copy contacts from the old shared store into per-mailbox stores.")
    parser.add_argument("--dry-run", action="store_true", help="count what would be copied, write nothing")
    parser.add_argument("--force", action="store_true", help="run even if the marker file says it is done")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    summary = migrate_shared_contacts(dry_run=args.dry_run, force=args.force)
    printable = dict(summary)
    printable["mailboxes"] = {k: v for k, v in sorted(summary["mailboxes"].items())}
    print(json.dumps(printable, indent=2))
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(_main())
