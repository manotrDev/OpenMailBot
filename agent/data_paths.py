"""
Where OpenMailBot keeps data on disk. Every module resolves paths through here.

Two roots:

``DATA_DIR`` (default ``backend/data``) -- everything that is mail content, one
tree per mailbox, whichever way the mail arrived (IMAP, an add-on, the chat
agent)::

    {DATA_DIR}/{mailbox_email}/
        log_emails/            preprocessed threads
        store_attachments/     attachment files and metadata
        vector_db/emails/      email and attachment vectors (the live store)
        vector_db/cdb_{user}/  older ``email_threads`` collection
        contacts/              this mailbox's contacts (vector store)
        sql_data/              tracking and draft databases

``AGENT_DATA_DIR`` (default ``agent/data``) -- chat agent state that is not
mail content::

    {AGENT_DATA_DIR}/
        chat_history/{chat_user_id}/memory.json
        lockbook/

Both roots can be overridden with an environment variable of the same name
(absolute, or relative to the repository root). They are read once, at import.
This module imports nothing from the rest of the project on purpose, so every
process (backend, agent_backend, scripts) can use it.
"""

import os

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

try:  # the servers already load .env; this covers scripts that import us first
    from dotenv import load_dotenv

    load_dotenv(os.path.join(_REPO_ROOT, ".env"))
except Exception:  # python-dotenv missing or unreadable file: defaults apply
    pass


def _resolve_root(env_name: str, *default_parts: str) -> str:
    raw = (os.environ.get(env_name) or "").strip()
    path = raw if raw else os.path.join(_REPO_ROOT, *default_parts)
    if not os.path.isabs(path):
        path = os.path.join(_REPO_ROOT, path)
    return os.path.abspath(path)


DATA_DIR = _resolve_root("DATA_DIR", "backend", "data")
AGENT_DATA_DIR = _resolve_root("AGENT_DATA_DIR", "agent", "data")


def _safe_segment(value) -> str:
    """One path segment. Refuses anything that could leave the root."""
    segment = str(value).strip()
    if (
        not segment
        or segment in (".", "..")
        or "/" in segment
        or "\\" in segment
        or "\x00" in segment
    ):
        raise ValueError("invalid id for a data path")
    return segment


def user_dir(user_id: str) -> str:
    """{DATA_DIR}/{mailbox_email}"""
    return os.path.join(DATA_DIR, _safe_segment(user_id))


def vector_root(user_id: str) -> str:
    """{DATA_DIR}/{mailbox}/vector_db"""
    return os.path.join(user_dir(user_id), "vector_db")


def vector_dir(user_id: str) -> str:
    """Live email and attachment vectors: {DATA_DIR}/{mailbox}/vector_db/emails"""
    return os.path.join(vector_root(user_id), "emails")


def legacy_vector_dir(user_id: str) -> str:
    """Older email_threads collection: {DATA_DIR}/{mailbox}/vector_db/cdb_{mailbox}"""
    return os.path.join(vector_root(user_id), f"cdb_{_safe_segment(user_id)}")


def old_agent_vector_dir(user_id: str) -> str:
    """Where live vectors used to be written: {AGENT_DATA_DIR}/{mailbox}/vector_db"""
    return os.path.join(AGENT_DATA_DIR, _safe_segment(user_id), "vector_db")


def contacts_dir(account_email: str) -> str:
    """This mailbox's contacts store: {DATA_DIR}/{mailbox}/contacts"""
    return os.path.join(user_dir(str(account_email).strip().lower()), "contacts")


def sql_dir(user_id: str) -> str:
    return os.path.join(user_dir(user_id), "sql_data")


def chat_history_root() -> str:
    """{AGENT_DATA_DIR}/chat_history"""
    return os.path.join(AGENT_DATA_DIR, "chat_history")


def chat_history_dir(chat_user_id) -> str:
    """{AGENT_DATA_DIR}/chat_history/{chat_user_id}"""
    return os.path.join(chat_history_root(), _safe_segment(chat_user_id))


def lockbook_dir() -> str:
    """{AGENT_DATA_DIR}/lockbook"""
    return os.path.join(AGENT_DATA_DIR, "lockbook")
