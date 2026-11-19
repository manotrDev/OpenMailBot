"""
agent_backend/tasks.py
=======================================================================
Huey task queue for background / scheduled work.

Currently defines one task:
  send_scheduled_email_task  -- sends an email at a scheduled time,
                                 called from agent/tool.py's
                                 schedule_email_later tool.

Run the worker from the project root:
    huey_consumer.py agent_backend.tasks.huey
=======================================================================
"""

import logging
import os
import sys

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_BACKEND_DIR)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from dotenv import load_dotenv
load_dotenv(os.path.join(_BACKEND_DIR, ".env"))
load_dotenv(os.path.join(_PROJECT_ROOT, ".env"))

from huey import SqliteHuey

_DB_PATH = os.getenv(
    "SCHEDULED_EMAILS_DB",
    os.path.join(_BACKEND_DIR, "database", "scheduled_emails.db"),
)

huey = SqliteHuey(filename=_DB_PATH)
logger = logging.getLogger("agent_backend.tasks")


@huey.task()
def send_scheduled_email_task(
    email_addr: str,
    provider: str,
    to: str,
    subject: str,
    content: str,
    cc=None,
    bcc=None,
):
    """Send a scheduled email. Called by the Huey worker at the scheduled time.

    email_addr + provider are stored at schedule-time so the worker can
    rebuild the account context without needing the live ContextVar that
    the FastAPI request sets (agent/connectors.py use_accounts).
    """
    try:
        from email.message import EmailMessage

        from agent.connectors import get_connector, use_accounts
        from agent.tool import (
            _append_footer,
            _build_html_body,
            get_smtp_connection,
            get_user,
        )

        account = {"email": email_addr, "provider": provider}

        with use_accounts([account]):
            connector = get_connector(account)
            raw_content = content
            full_content = _append_footer(content, email_addr)
            html_content = _build_html_body(raw_content, email_addr)

            if connector is not None:
                connector.send(to, subject, full_content, cc, bcc, html_content=html_content)
                logger.info(
                    "Scheduled email sent via %s connector: from=%s to=%s subject=%s",
                    provider, email_addr, to, subject,
                )
            else:
                user = get_user(email_addr)
                msg = EmailMessage()
                msg["From"] = user["email"]
                msg["To"] = to
                msg["Subject"] = subject
                if cc:
                    msg["Cc"] = cc
                if bcc:
                    msg["Bcc"] = bcc
                msg.set_content(full_content)
                msg.add_alternative(html_content, subtype="html")

                smtp = get_smtp_connection(email_addr)
                try:
                    smtp.send_message(msg)
                    logger.info(
                        "Scheduled email sent via SMTP: from=%s to=%s subject=%s",
                        user["email"], to, subject,
                    )
                finally:
                    smtp.quit()

    except Exception:
        logger.exception(
            "Failed to send scheduled email: from=%s provider=%s to=%s subject=%s",
            email_addr, provider, to, subject,
        )
        raise
