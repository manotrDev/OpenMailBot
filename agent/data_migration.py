"""
One-time move of the live email/attachment vector stores into the mail tree.

Before this change ``agent/vector/chroma_client.py`` kept each user's live
Chroma store at ``{AGENT_DATA_DIR}/{user}/vector_db``. It now lives at
``{DATA_DIR}/{user}/vector_db/emails`` (see ``agent.data_paths``). This module
moves existing stores there.

Rules (this is real user mail):

* The move is ``os.rename`` -- atomic on one filesystem, nothing is copied and
  then deleted.
* If the roots are on different filesystems (``EXDEV``) the store is copied to a
  temporary sibling of the destination, the copy is verified (file count and
  total bytes), the copy is renamed into place, and the source is renamed to
  ``vector_db.migrated-<date>`` next to where it was. Nothing is deleted except
  a temporary copy of our own that failed verification or lost a race.
* A user whose destination already exists and is not empty is skipped with a
  warning. Two Chroma stores are never merged.
* Idempotent: a user whose source is gone is done. Safe when two processes run
  it at once: a per-user lock file (``fcntl.flock``, where available) serialises
  them, and on top of that only one ``rename`` of the source can succeed.
* Folders under ``AGENT_DATA_DIR`` that are not users (``system``,
  ``lockbook``, ``chat_history``, anything without a ``vector_db`` folder) are
  ignored.

Only user ids and paths are logged.

Usage::

    python -m agent.data_migration [--dry-run]
"""

import argparse
import errno
import logging
import os
import shutil
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Tuple

from agent import data_paths

logger = logging.getLogger(__name__)

# Folders under AGENT_DATA_DIR that are never mailboxes.
NON_USER_DIRS = frozenset({"system", "lockbook", "chat_history"})

LOCK_NAME = ".emails-migration.lock"

# Result statuses
MOVED = "moved"                      # renamed in place
COPIED = "copied"                    # cross-filesystem copy; source kept as .migrated-<date>
WOULD_MOVE = "would_move"            # dry run
NOTHING_TO_DO = "nothing_to_do"      # no old store (never had one, or already migrated)
SKIPPED_EXISTS = "skipped_destination_exists"
FAILED = "failed"

try:  # POSIX only; on other platforms rename atomicity is the only guard
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover
    fcntl = None


def _is_nonempty_dir(path: str) -> bool:
    try:
        with os.scandir(path) as it:
            return any(True for _ in it)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _tree_stats(path: str) -> Tuple[int, int]:
    """(file count, total bytes) of a tree, not following symlinks."""
    files = total = 0
    for dirpath, _dirs, names in os.walk(path):
        for name in names:
            files += 1
            total += os.lstat(os.path.join(dirpath, name)).st_size
    return files, total


def _free_name(path: str) -> str:
    """``path`` if it does not exist, else ``path-2``, ``path-3``, ..."""
    if not os.path.lexists(path):
        return path
    n = 2
    while os.path.lexists(f"{path}-{n}"):
        n += 1
    return f"{path}-{n}"


@contextmanager
def _user_lock(user_id: str):
    """Exclusive per-user lock in the destination's parent folder."""
    if fcntl is None:
        yield
        return
    root = data_paths.vector_root(user_id)
    os.makedirs(root, exist_ok=True)
    fd = os.open(os.path.join(root, LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _rename_into_place(src: str, dst: str) -> None:
    """rename(src, dst), replacing ``dst`` only if it is an empty folder."""
    if os.path.isdir(dst) and not os.path.islink(dst) and not _is_nonempty_dir(dst):
        try:
            os.rmdir(dst)
        except OSError:
            pass  # someone else got there; rename below decides
    os.rename(src, dst)


def _copy_across_filesystems(user_id: str, src: str, dst: str) -> Dict[str, Any]:
    parent = os.path.dirname(dst)
    tmp = os.path.join(parent, f".emails.migrating-{os.getpid()}-{int(time.time())}")
    shutil.copytree(src, tmp, symlinks=True)
    want = _tree_stats(src)
    got = _tree_stats(tmp)
    if want != got:
        shutil.rmtree(tmp, ignore_errors=True)  # our own incomplete copy
        logger.warning(
            "Vector migration for %s: copy of %s to %s did not verify; source left in place",
            user_id, src, dst)
        return {"status": FAILED, "reason": "copy verification failed"}
    try:
        _rename_into_place(tmp, dst)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)  # duplicate of a store that is still at src
        raise
    kept = _free_name(f"{src}.migrated-{time.strftime('%Y%m%d')}")
    try:
        os.rename(src, kept)
    except OSError as e:
        # The data is in place; the old copy stays where it was. Next run sees a
        # non-empty destination and skips with a warning, nothing is lost.
        logger.warning(
            "Vector migration for %s: copied to %s but could not rename source %s (%s)",
            user_id, dst, src, type(e).__name__)
        return {"status": COPIED, "files": got[0], "bytes": got[1], "source_kept_at": src}
    return {"status": COPIED, "files": got[0], "bytes": got[1], "source_kept_at": kept}


def migrate_user_vectors(user_id: str, dry_run: bool = False) -> Dict[str, Any]:
    """Move ``old_agent_vector_dir(user_id)`` to ``vector_dir(user_id)``.

    Returns ``{"user_id", "status", "source", "destination", ...}``. Never
    raises for an expected filesystem condition; unexpected errors are
    reported as ``status: failed``.
    """
    src = data_paths.old_agent_vector_dir(user_id)
    dst = data_paths.vector_dir(user_id)
    result: Dict[str, Any] = {"user_id": user_id, "source": src, "destination": dst}

    if not os.path.isdir(src):
        result["status"] = NOTHING_TO_DO
        return result

    if dry_run:
        if _is_nonempty_dir(dst) or (os.path.lexists(dst) and not os.path.isdir(dst)):
            result["status"] = SKIPPED_EXISTS
        else:
            result["status"] = WOULD_MOVE
            result["files"], result["bytes"] = _tree_stats(src)
        return result

    try:
        with _user_lock(user_id):
            # Re-check under the lock: another process may have finished.
            if not os.path.isdir(src):
                result["status"] = NOTHING_TO_DO
                return result
            if _is_nonempty_dir(dst) or (os.path.lexists(dst) and not os.path.isdir(dst)):
                logger.warning(
                    "Vector migration skipped for %s: destination %s already exists; "
                    "old store left at %s",
                    user_id, dst, src)
                result["status"] = SKIPPED_EXISTS
                return result
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                _rename_into_place(src, dst)
            except FileNotFoundError:
                # Source vanished between check and rename: another process
                # without the lock (non-POSIX) moved it. Done.
                result["status"] = NOTHING_TO_DO
                return result
            except OSError as e:
                if e.errno == errno.EXDEV:
                    result.update(_copy_across_filesystems(user_id, src, dst))
                    if result["status"] == COPIED:
                        logger.info("Vector store for %s copied from %s to %s (source kept at %s)",
                                    user_id, src, dst, result.get("source_kept_at"))
                    return result
                if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    logger.warning(
                        "Vector migration skipped for %s: destination %s already exists; "
                        "old store left at %s",
                        user_id, dst, src)
                    result["status"] = SKIPPED_EXISTS
                    return result
                raise
            result["status"] = MOVED
            logger.info("Vector store for %s moved from %s to %s", user_id, src, dst)
            return result
    except Exception as e:
        logger.warning("Vector migration failed for %s (%s -> %s): %s",
                       user_id, src, dst, type(e).__name__)
        result["status"] = FAILED
        result["reason"] = type(e).__name__
        return result


def candidate_users() -> List[str]:
    """Folders under AGENT_DATA_DIR that hold an old vector store."""
    root = data_paths.AGENT_DATA_DIR
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return []
    users = []
    for name in names:
        if name in NON_USER_DIRS or name.startswith("."):
            continue
        try:
            src = data_paths.old_agent_vector_dir(name)
        except ValueError:
            continue
        if os.path.isdir(os.path.join(root, name)) and os.path.isdir(src):
            users.append(name)
    return users


def migrate_all(dry_run: bool = False) -> List[Dict[str, Any]]:
    """Run :func:`migrate_user_vectors` for every user with an old store."""
    results = [migrate_user_vectors(u, dry_run=dry_run) for u in candidate_users()]
    if results:
        counts: Dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        logger.info("Vector migration%s: %s", " (dry run)" if dry_run else "",
                    ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m agent.data_migration",
        description="Move live vector stores from AGENT_DATA_DIR/{user}/vector_db "
                    "to DATA_DIR/{user}/vector_db/emails.")
    parser.add_argument("--dry-run", action="store_true", help="report what would move, change nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    print(f"old root: {data_paths.AGENT_DATA_DIR}")
    print(f"new root: {data_paths.DATA_DIR}")
    results = migrate_all(dry_run=args.dry_run)
    if not results:
        print("nothing to migrate")
    for r in results:
        extra = ""
        if "files" in r:
            extra = f" ({r['files']} files, {r['bytes']} bytes)"
        if r.get("source_kept_at"):
            extra += f" source kept at {r['source_kept_at']}"
        if r.get("reason"):
            extra += f" reason: {r['reason']}"
        print(f"{r['status']:<28} {r['user_id']}: {r['source']} -> {r['destination']}{extra}")
    return 1 if any(r["status"] == FAILED for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
