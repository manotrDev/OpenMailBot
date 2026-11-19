"""
agent_backend/database/short_term_memory.py
============================================
Per-user short-term memory: stores the last N user-AI conversation pairs
on disk, one JSON file per user, isolated by user_id.

Layout on disk (agent.data_paths):
  {AGENT_DATA_DIR}/chat_history/{user_id}/memory.json
  (default agent/data/chat_history/{user_id}/memory.json)

It used to be agent_backend/database/short_term_memory/{user_id}/memory.json.
The first time a user's memory is touched and the new folder has no
memory.json, the old folder is moved into place (os.rename). If that fails
(e.g. the two roots are on different filesystems) the folder is copied, the
copy is checked byte for byte, and the old folder is renamed to
``{user_id}.migrated``. Nothing is deleted.

JSON structure:
  {"pairs": [{"user": "...", "ai": "...", "timestamp": "2026-10-19T10:30:00Z"}, ...]}

Only the final AI answer is stored (no tool calls). Up to MAX_PAIRS kept.
"""

import datetime
import filecmp
import json
import logging
import os
import shutil
import tempfile
import threading

from agent.data_paths import chat_history_dir

MAX_PAIRS = 5

_OLD_BASE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "short_term_memory")

_logger = logging.getLogger("openmailbot.chat_history")
_migrate_lock = threading.Lock()


def _same_tree(a: str, b: str) -> bool:
    """True when every file under ``a`` exists under ``b`` with identical bytes."""
    for root, _dirs, files in os.walk(a):
        rel = os.path.relpath(root, a)
        for name in files:
            other = os.path.join(b, rel, name)
            if not os.path.isfile(other) or not filecmp.cmp(os.path.join(root, name), other, shallow=False):
                return False
    return True


def _migrate_old_dir(uid: str, new_dir: str) -> str:
    """Move this user's folder from the old location, once. Never deletes.

    Returns the folder to use: ``new_dir``, or the old folder if it could not
    be moved or copied safely (so the user keeps their memory meanwhile).
    """
    old_dir = os.path.join(_OLD_BASE_DIR, uid)
    if os.path.exists(os.path.join(new_dir, "memory.json")) or not os.path.isdir(old_dir):
        return new_dir
    with _migrate_lock:
        if os.path.exists(os.path.join(new_dir, "memory.json")) or not os.path.isdir(old_dir):
            return new_dir
        os.makedirs(os.path.dirname(new_dir), exist_ok=True)
        try:
            if os.path.isdir(new_dir) and not os.listdir(new_dir):
                os.rmdir(new_dir)  # an empty placeholder would block the rename
            os.rename(old_dir, new_dir)
            _logger.info("Chat history for user %s moved to the agent data folder", uid)
            return new_dir
        except OSError:
            pass
        # Fallback: copy, verify, then set the old folder aside.
        tmp = tempfile.mkdtemp(dir=os.path.dirname(new_dir), prefix=f".{uid}.")
        copy_dir = os.path.join(tmp, uid)
        try:
            shutil.copytree(old_dir, copy_dir)
            if not _same_tree(old_dir, copy_dir):
                raise OSError("copy of chat history does not match the original")
            if os.path.isdir(new_dir):
                for name in os.listdir(copy_dir):  # new_dir exists without memory.json
                    target = os.path.join(new_dir, name)
                    if not os.path.exists(target):
                        os.replace(os.path.join(copy_dir, name), target)
                if not _same_tree(old_dir, new_dir):
                    raise OSError("merged chat history does not match the original")
            else:
                os.replace(copy_dir, new_dir)
        except OSError as e:
            _logger.error("Chat history copy for user %s failed, old folder kept in use: %s", uid, e)
            return old_dir
        finally:
            shutil.rmtree(tmp, ignore_errors=True)  # only our scratch copy
        try:
            os.rename(old_dir, old_dir + ".migrated")
        except OSError:
            pass  # the new memory.json exists now, so this is not retried
        _logger.info("Chat history for user %s copied to the agent data folder", uid)
        return new_dir


def _user_dir(user_id: int) -> str:
    uid = str(int(user_id))
    new_dir = chat_history_dir(uid)
    try:
        return _migrate_old_dir(uid, new_dir)
    except Exception as e:  # never block a chat turn on the move
        _logger.error("Chat history migration for user %s failed: %s", uid, type(e).__name__)
        old_dir = os.path.join(_OLD_BASE_DIR, uid)
        if not os.path.exists(os.path.join(new_dir, "memory.json")) and os.path.isdir(old_dir):
            return old_dir
        return new_dir


def _memory_path(user_id: int) -> str:
    return os.path.join(_user_dir(user_id), "memory.json")


def _load(user_id: int) -> list:
    """Return stored pairs list for user_id; empty list if none yet."""
    path = _memory_path(user_id)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        pairs = data.get("pairs", [])
        if isinstance(pairs, list):
            return pairs
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return []


def _save(user_id: int, pairs: list) -> None:
    """Atomically write pairs to disk (temp file + rename)."""
    d = _user_dir(user_id)
    os.makedirs(d, exist_ok=True)
    path = _memory_path(user_id)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pairs": pairs}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def add_pair(user_id: int, user_msg: str, ai_msg: str) -> None:
    """Append a new user-AI pair and trim to MAX_PAIRS."""
    pairs = _load(user_id)
    pairs.append({
        "user": user_msg,
        "ai": ai_msg,
        "timestamp": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    if len(pairs) > MAX_PAIRS:
        pairs = pairs[-MAX_PAIRS:]
    _save(user_id, pairs)


def get_pairs(user_id: int) -> list:
    """Return raw stored pairs for the user (for API responses)."""
    return _load(user_id)


def clear(user_id: int) -> None:
    """Wipe memory for a user (new conversation)."""
    path = _memory_path(user_id)
    try:
        os.makedirs(_user_dir(user_id), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"pairs": []}, f)
    except OSError:
        pass


def get_context_block(user_id: int) -> str:
    """Return a formatted prompt block with the stored pairs, or empty string."""
    pairs = _load(user_id)
    if not pairs:
        return ""
    lines = ["Recent conversation (short-term memory, for context only):"]
    for i, p in enumerate(pairs, 1):
        lines.append(f"[Turn {i}]")
        lines.append(f"User: {p.get('user', '')}")
        lines.append(f"Assistant: {p.get('ai', '')}")
    lines.append("--- end of short-term memory ---")
    return "\n".join(lines)
