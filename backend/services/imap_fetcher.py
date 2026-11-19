"""
IMAP Email Fetcher Service
Fetches emails from IMAP servers for multiple users and sends them to the agent for processing

FIX (2026-08-24): Label application was silently failing because
`imap.search()` returns message SEQUENCE NUMBERS, not UIDs, but the code
was storing that value as "uid" and later calling `imap.uid('COPY', ...)`
with it. A `UID COPY` for a UID that doesn't exist returns OK with zero
messages copied -- so the code logged "success" while nothing actually
happened.

Fix: use `imap.uid('search', ...)` and `imap.uid('fetch', ...)` so we work
with real UIDs end-to-end, and track which folder each email was found in
so labeling selects the SAME folder (UIDs are only valid within the folder
they were read from).
"""
import imaplib
import email
import re
import requests
import time
from email.header import decode_header
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple
import threading
import logging

from .imap_database import IMAPDatabaseManager
from .imap_sent import check_sent_folder
from . import imap_deletions


logger = logging.getLogger("openmailbot.backend.imap_fetcher")

# Socket timeout for every IMAP connection (connect, login and each command).
IMAP_TIMEOUT_SECONDS = 30
# Per user, per monitor cycle: how many emails to take and how long to spend.
# Anything beyond this stays on the server and is handled on later cycles.
MAX_EMAILS_PER_CYCLE = 25
USER_TIME_BUDGET_SECONDS = 300
# Cycles to retry an email whose label pipeline failed before moving past it.
MAX_ATTEMPTS_PER_EMAIL = 3
LABEL_QUEUE_BUSY_WAIT_SECONDS = 300  # how long to wait on a full or backed-up job queue


class IMAPFetcherService:
    """
    Service for fetching emails from IMAP servers for multiple users.
    Integrates with agent endpoint for email processing.
    """

    def __init__(
        self,
        db_manager: Optional[IMAPDatabaseManager] = None,
        agent_url: str = "http://localhost:5051",
        enable_label_classification: bool = True,
        extra_headers: Optional[Dict[str, str]] = None
    ):
        """
        Initialize IMAP fetcher service.

        Parameters
        ----------
        db_manager : Optional[IMAPDatabaseManager]
            Database manager for user credentials. If None, creates default.
        agent_url : str
            Agent server URL for processing emails
        enable_label_classification : bool
            Enable external label API calls. Set to False to skip classification when agent is unavailable.
        """
        self.db = db_manager or IMAPDatabaseManager()
        self.agent_url = agent_url
        self.enable_label_classification = enable_label_classification
        # Sent with every call to the agent (identifies this process as internal)
        self._headers = {"Content-Type": "application/json", **(extra_headers or {})}
        self._running = False
        self._thread = None
        self._user_locks: Dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # (user_id, folder, uidvalidity, uid) -> failed attempts so far
        self._attempts: Dict[Tuple[str, str, int, int], int] = {}

    @staticmethod
    def _decode_header_value(header_value: str) -> str:
        """Fully decode a potentially RFC-2047-encoded header string."""
        if not header_value:
            return ""
        parts = decode_header(header_value)
        decoded_parts = []
        for part, charset in parts:
            if isinstance(part, bytes):
                decoded_parts.append(part.decode(charset or "utf-8", errors="replace"))
            else:
                decoded_parts.append(part)
        return "".join(decoded_parts)

    @staticmethod
    def _extract_email_address(from_field: str) -> str:
        """Pull the bare address out of 'Display Name <addr@host>'."""
        match = re.search(r"<(.+?)>", from_field)
        return match.group(1).strip() if match else from_field.strip()

    @staticmethod
    def _get_plain_body(msg) -> str:
        """Extract the plain-text body from an email.Message object."""
        body = ""
        if msg.is_multipart():
            for part in msg.walk():
                if (
                    part.get_content_type() == "text/plain"
                    and part.get("Content-Disposition") != "attachment"
                ):
                    payload = part.get_payload(decode=True)
                    if payload:
                        charset = part.get_content_charset() or "utf-8"
                        body = payload.decode(charset, errors="replace")
                        break
        else:
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                body = payload.decode(charset, errors="replace")
        return body

    @staticmethod
    def _parse_timestamp(msg) -> datetime:
        """Return a datetime object from the email Date header (UTC)."""
        date_str = msg.get("Date", "")
        try:
            dt = parsedate_to_datetime(date_str)
            # Normalize to UTC
            return dt.astimezone(timezone.utc)
        except Exception:
            return datetime.now(timezone.utc)

    # ------------------------------------------------------------------
    # Connection / sync-position helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _connect(imap_host: str, imap_port: int) -> imaplib.IMAP4_SSL:
        """Open an IMAP connection with a socket timeout, so a stalled server
        cannot hang the monitor thread (which serves every user)."""
        return imaplib.IMAP4_SSL(imap_host, imap_port, timeout=IMAP_TIMEOUT_SECONDS)

    @staticmethod
    def _mailbox_arg(folder: str) -> str:
        """imaplib sends mailbox names verbatim, so names with spaces
        (e.g. "[Gmail]/All Mail") must be quoted by the caller."""
        if folder.startswith('"') or not re.search(r'[\s"\\]', folder):
            return folder
        return '"' + folder.replace('\\', '\\\\').replace('"', '\\"') + '"'

    @staticmethod
    def _response_int(imap, name: str) -> Optional[int]:
        """Read an untagged numeric response code (UIDVALIDITY, UIDNEXT) from the last SELECT."""
        try:
            _typ, data = imap.response(name)
            if data and data[0]:
                return int(data[0])
        except Exception:
            pass
        return None

    @staticmethod
    def _parse_uid_list(data) -> List[int]:
        if not data or not data[0]:
            return []
        return sorted(int(u) for u in data[0].split())

    def _fetch_internaldates(self, imap, uids: List[int]) -> Dict[int, datetime]:
        """Server arrival time (UTC) per UID. Metadata only - no bodies are downloaded."""
        dates: Dict[int, datetime] = {}
        for i in range(0, len(uids), 500):
            uid_set = ",".join(str(u) for u in uids[i:i + 500])
            status, data = imap.uid('fetch', uid_set, '(INTERNALDATE)')
            if status != "OK":
                continue
            for item in data or []:
                raw = item[0] if isinstance(item, tuple) else item
                if not isinstance(raw, bytes):
                    continue
                uid_match = re.search(rb'UID (\d+)', raw)
                tm = imaplib.Internaldate2tuple(raw)
                if uid_match and tm:
                    dates[int(uid_match.group(1))] = datetime.fromtimestamp(
                        time.mktime(tm), tz=timezone.utc
                    )
        return dates

    def _select_new_uids(
        self,
        imap,
        user_id: str,
        folder: str,
        uidvalidity: int,
        last_check: datetime,
    ) -> List[int]:
        """
        Return the UIDs in the selected folder that have not been handled yet,
        oldest first.

        Normal case: everything above the stored last_uid. Mail that arrives
        while a batch is being processed simply has a higher UID and is picked
        up on the next cycle - nothing depends on wall-clock time.

        First sync of a folder (or after the server reset UIDVALIDITY): there
        is no position yet, so start from mail that arrived after last_check,
        using the server's INTERNALDATE rather than the sender's Date header.
        """
        state = self.db.get_folder_state(user_id, folder)

        if state and state[0] == uidvalidity:
            last_uid = state[1]
            status, data = imap.uid('search', None, f"UID {last_uid + 1}:*")
            if status != "OK":
                return []
            # "N:*" always matches the newest message, even when its UID is below N.
            return [u for u in self._parse_uid_list(data) if u > last_uid]

        if state:
            logger.warning(
                f"UIDVALIDITY changed for {user_id} / {folder} "
                f"({state[0]} -> {uidvalidity}); re-establishing sync position"
            )

        since_str = last_check.strftime("%d-%b-%Y")  # IMAP SINCE is day-granular
        status, data = imap.uid('search', None, f"SINCE {since_str}")
        candidates = self._parse_uid_list(data) if status == "OK" else []
        dates = self._fetch_internaldates(imap, candidates) if candidates else {}

        first_new = next(
            (u for u in candidates if u in dates and dates[u] >= last_check), None
        )
        if first_new is not None:
            self.db.set_folder_state(user_id, folder, uidvalidity, first_new - 1)
            return [u for u in candidates if u >= first_new]

        # Nothing new. Park the position at the current end of the folder so the
        # next cycle is incremental. If the server did not report UIDNEXT, stay
        # in first-sync mode rather than guess (a wrong guess would mean
        # treating the whole mailbox as new).
        uidnext = self._response_int(imap, 'UIDNEXT')
        if uidnext:
            self.db.set_folder_state(user_id, folder, uidvalidity, uidnext - 1)
        return []

    def fetch_emails_for_user(
        self,
        user_id: str,
        email_address: str,
        app_password: str,
        last_check: Optional[datetime] = None,
        imap_host: str = "imap.gmail.com",
        imap_port: int = 993,
        max_emails: int = MAX_EMAILS_PER_CYCLE,
    ) -> List[Dict[str, Any]]:
        """
        Fetch not-yet-handled emails from IMAP for a single user.

        Sync position is the highest handled UID per folder (stored in
        imap_folder_state), so only genuinely new messages are downloaded.
        The caller advances that position after handling each email; this
        method only sets it when establishing a first-sync baseline.

        Parameters
        ----------
        last_check : Optional[datetime]
            Only used the first time a folder is synced: mail that arrived
            after this instant is treated as new. Defaults to one day ago.
        max_emails : int
            Upper bound on emails returned per call; the rest stay on the
            server and are returned by later calls.

        Returns
        -------
        List[Dict[str, Any]]
            Email dicts, oldest first. Each carries "uid" (a real IMAP UID),
            "folder" and "uidvalidity" so it can be labeled and checkpointed.
            A message that could not be read is returned as
            {"uid", "folder", "uidvalidity", "unreadable": True} so the caller
            can step past it.
        """
        if last_check is None:
            last_check = datetime.now(timezone.utc) - timedelta(days=1)
        elif last_check.tzinfo is None:
            last_check = last_check.replace(tzinfo=timezone.utc)
        else:
            last_check = last_check.astimezone(timezone.utc)

        try:
            imap = self._connect(imap_host, imap_port)
        except Exception as e:
            logger.error(f"Failed to connect to IMAP server {imap_host}:{imap_port} for {user_id}: {e}")
            return []

        emails: List[Dict[str, Any]] = []
        try:
            imap.login(email_address.strip(), app_password.strip())

            # INBOX is the sync folder; Gmail's All Mail is only a fallback
            # for accounts where INBOX cannot be opened.
            folders = ["INBOX"]
            if "gmail" in imap_host.lower():
                folders.append("[Gmail]/All Mail")

            folder = None
            for candidate in folders:
                try:
                    status, _ = imap.select(self._mailbox_arg(candidate), readonly=True)
                except imaplib.IMAP4.error as e:
                    logger.warning(f"Could not select folder {candidate} for {user_id}: {e}")
                    continue
                if status == "OK":
                    folder = candidate
                    break

            if folder is None:
                logger.error(f"No selectable folder for {user_id}")
                return []

            uidvalidity = self._response_int(imap, 'UIDVALIDITY') or 0
            uids = self._select_new_uids(imap, user_id, folder, uidvalidity, last_check)

            if not uids:
                logger.info(f"No new messages in {folder} for {user_id}")
                return []

            if len(uids) > max_emails:
                logger.info(
                    f"{len(uids)} new email(s) in {folder} for {user_id}; "
                    f"taking the oldest {max_emails} this cycle"
                )
                uids = uids[:max_emails]

            for uid in uids:
                # BODY.PEEK[] = full message without setting \Seen
                status, msg_data = imap.uid('fetch', str(uid), "(BODY.PEEK[])")

                msg = None
                if status == "OK":
                    for item in msg_data or []:
                        if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes):
                            msg = email.message_from_bytes(item[1])
                            break

                if msg is None:
                    logger.warning(f"Could not read message UID {uid} in {folder} for {user_id}; skipping it")
                    emails.append({
                        "uid": str(uid), "folder": folder,
                        "uidvalidity": uidvalidity, "unreadable": True,
                    })
                    continue

                msg_dt = self._parse_timestamp(msg)
                from_raw = self._decode_header_value(msg.get("From", ""))

                emails.append({
                    "message_id":    (msg.get("Message-ID") or "").strip().strip("<>"),
                    "from_address":  self._extract_email_address(from_raw),
                    "to_address":    self._decode_header_value(msg.get("To", "")),
                    "cc":            self._decode_header_value(msg.get("Cc", "")),
                    "in_reply_to":   (msg.get("In-Reply-To") or "").strip().strip("<>"),
                    "references_ids": (msg.get("References") or "").strip(),
                    "subject":       self._decode_header_value(msg.get("Subject", "(no subject)")),
                    "timestamp":     msg_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "body":          self._get_plain_body(msg),
                    "uid":           str(uid),
                    "folder":        folder,
                    "uidvalidity":   uidvalidity,
                })

        except Exception as e:
            # Whatever was fetched before the failure is still a contiguous,
            # oldest-first prefix, so it is safe to hand back and process.
            logger.error(f"Error fetching emails for {user_id} (keeping {len(emails)} already fetched): {e}")
        finally:
            try:
                imap.close()
            except Exception:
                pass
            try:
                imap.logout()
            except Exception:
                pass

        if emails:
            logger.info(f"Fetched {len(emails)} new email(s) for {user_id}")
        return emails

    def get_label_from_api(
        self,
        user_id: str,
        emails: List[Dict[str, Any]]
    ) -> Optional[str]:
        """
        Send emails to label endpoint for AI classification.

        Parameters
        ----------
        user_id : str
            User identifier
        emails : List[Dict[str, Any]]
            List of email dictionaries

        Returns
        -------
        Optional[str]
            Label name if successful, None otherwise
        """
        if not emails:
            return None

        # Skip if label classification is disabled
        if not self.enable_label_classification:
            logger.debug(f"â¹ï¸  Label classification disabled for user {user_id}")
            return None

        # Use first email for thread identification
        first_email = emails[0]
        thread_id = first_email.get('message_id', 'unknown_thread')

        # Convert timestamps to ISO format
        messages = []
        for em in emails:
            try:
                dt = datetime.strptime(em['timestamp'], "%Y-%m-%d %H:%M:%S")
                dt = dt.replace(tzinfo=timezone.utc)
                iso_timestamp = dt.isoformat()
            except Exception:
                iso_timestamp = em['timestamp']

            messages.append({
                "message_id": em['message_id'],
                "from_address": em['from_address'],
                "to": [user_id],
                "subject": em['subject'],
                "timestamp": iso_timestamp,
                "body": em['body']
            })

        payload = {
            "user_id": user_id,
            "thread_id": thread_id,
            "messages": messages
        }

        # Call label endpoint
        endpoint = f"{self.agent_url}/api/label-email"

        try:
            logger.info(f"ð Classifying {len(messages)} email(s)...")
            response = requests.post(
                endpoint,
                json=payload,
                headers=self._headers,
                timeout=30
            )

            if response.status_code == 200:
                data = response.json()
                label = data.get('label')
                method = data.get('classification_method', 'unknown')
                logger.info(f"â Label: {label} (method: {method})")
                return label
            else:
                logger.warning(f"â ï¸  Label API error: HTTP {response.status_code}")
                return None

        except requests.exceptions.RequestException as e:
            logger.warning(f"â ï¸  Label API request failed: {e}")
            return None

    def get_label_and_run_pipeline(
        self,
        user_id: str,
        emails: List[Dict[str, Any]],
        poll_interval: float = 2.0,
        poll_timeout: float = 120.0
    ) -> Tuple[Optional[str], Dict[str, Any]]:
        """
        Run the SAME full pipeline used for Thunderbird-received mail:
        label -> (if Escalation/Response) auto-draft + cache.
        This calls /api/label-email-async (a background job)
        and polls /api/job-status/{job_id} until it finishes, so IMAP-fetched
        emails get identical draft handling to the add-on flow.

        The "imap_addon" access_token sentinel tells the backend to skip the
        Gmail REST API label push (we apply the label ourselves via IMAP COPY).

        Parameters
        ----------
        user_id : str
            User identifier
        emails : List[Dict[str, Any]]
            List of email dictionaries
        poll_interval : float
            Seconds to wait between job-status polls
        poll_timeout : float
            Max seconds to wait for the pipeline to finish before giving up

        Returns
        -------
        Tuple[Optional[str], Dict[str, Any]]
            (label, job_result). job_result includes "auto_draft" details on
            success, or {} if the request/job failed.
        """
        if not emails:
            return None, {}

        if not self.enable_label_classification:
            logger.debug(f"â¹ï¸  Label classification disabled for user {user_id}")
            return None, {}

        first_email = emails[0]
        thread_id = first_email.get('message_id', 'unknown_thread')

        messages = []
        for em in emails:
            try:
                dt = datetime.strptime(em['timestamp'], "%Y-%m-%d %H:%M:%S")
                dt = dt.replace(tzinfo=timezone.utc)
                iso_timestamp = dt.isoformat()
            except Exception:
                iso_timestamp = em['timestamp']

            messages.append({
                "message_id": em['message_id'],
                "from_address": em['from_address'],
                "to": [user_id],
                "subject": em['subject'],
                "timestamp": iso_timestamp,
                "body": em['body']
            })

        payload = {
            "user_id": user_id,
            "thread_id": thread_id,
            "messages": messages,
            "access_token": "imap_addon",
        }

        endpoint = f"{self.agent_url}/api/label-email-async"

        # 429 / 503 mean the server's job queue is full, not that this email is
        # bad: wait and ask again instead of reporting a failed attempt.
        busy_deadline = time.monotonic() + LABEL_QUEUE_BUSY_WAIT_SECONDS
        while True:
            try:
                logger.info(f"Queuing label/draft pipeline for {len(messages)} email(s)...")
                response = requests.post(
                    endpoint,
                    json=payload,
                    headers=self._headers,
                    timeout=30
                )
            except requests.exceptions.RequestException as e:
                logger.warning(f"label-email-async request failed: {e}")
                return None, {}
            if response.status_code not in (429, 503) or time.monotonic() >= busy_deadline:
                break
            try:
                wait = float(response.headers.get("Retry-After", 15))
            except ValueError:
                wait = 15.0
            logger.info(f"Label queue is full (HTTP {response.status_code}); retrying in {wait:.0f}s")
            time.sleep(min(max(wait, 1.0), 60.0))

        if response.status_code != 202:
            logger.warning(f"â ï¸  label-email-async API error: HTTP {response.status_code}")
            return None, {}

        job_id = response.json().get("job_id")
        if not job_id:
            logger.warning("â ï¸  label-email-async did not return a job_id")
            return None, {}

        status_endpoint = f"{self.agent_url}/api/job-status/{job_id}"
        # poll_timeout covers the time the job spends running. Time spent
        # waiting in the server's queue is allowed for separately, so a busy
        # server does not make a healthy email look like a failure.
        queue_deadline = time.monotonic() + LABEL_QUEUE_BUSY_WAIT_SECONDS
        deadline = None

        while True:
            now = time.monotonic()
            if deadline is None:
                if now >= queue_deadline:
                    break
            elif now >= deadline:
                break
            time.sleep(poll_interval)
            try:
                status_resp = requests.get(status_endpoint, headers=self._headers, timeout=15)
            except requests.exceptions.RequestException as e:
                logger.warning(f"â ï¸  Job status poll failed: {e}")
                continue

            if status_resp.status_code != 200:
                continue

            job = status_resp.json()
            status = job.get("status")
            if status != "pending" and deadline is None:
                deadline = time.monotonic() + poll_timeout

            if status == "done":
                result = job.get("result") or {}
                label = result.get("label")
                auto_draft = result.get("auto_draft")
                if auto_draft:
                    if auto_draft.get("generated") is False:
                        logger.warning(f"â ï¸  Auto-draft not generated: {auto_draft.get('error')}")
                    else:
                        logger.info(f"â Auto-draft generated for thread {thread_id}")
                logger.info(f"â Label: {label} (method: pipeline)")
                return label, result

            if status == "error":
                logger.warning(f"â ï¸  label-email-async job failed: {job.get('error')}")
                return None, {}
            # else "pending"/"processing" â keep polling

        logger.warning(f"â ï¸  Timed out waiting for label-email-async job {job_id}")
        return None, {}

    def apply_label_via_imap(
        self,
        user_id: str,
        email_address: str,
        app_password: str,
        email_uids: List[str],
        label_name: str,
        source_folder: str = "INBOX",
        imap_host: str = "imap.gmail.com",
        imap_port: int = 993
    ) -> bool:
        """
        Apply a Gmail label to specific emails.

        FIX (2026-08-31): Labels were silently failing to apply whenever the
        label name contained a space (e.g. "Awaiting reply"). The old code
        did `imap.uid('COPY', uid, label_name)` with an unquoted mailbox
        name; imaplib joins args with spaces, so the IMAP server received
        something like `UID COPY 123 Awaiting reply`, which is invalid
        syntax (2 atoms instead of 1 mailbox name) and the command failed.

        Fix: for Gmail hosts, use Gmail's documented IMAP extension
        `STORE +X-GM-LABELS ("label")` instead of COPY-to-folder. This is
        the officially recommended way to set Gmail labels over IMAP
        (see https://developers.google.com/workspace/gmail/imap/imap-extensions),
        it quotes the label correctly, and it auto-creates the label if it
        doesn't exist yet (no separate CREATE call needed).

        For non-Gmail IMAP servers (label == folder), we fall back to the
        old COPY approach but with the mailbox name properly quoted.

        Parameters
        ----------
        user_id : str
            User identifier (for logging)
        email_address : str
            Email address for IMAP login
        app_password : str
            IMAP app password
        email_uids : List[str]
            List of real IMAP UIDs to label (must come from UID SEARCH/FETCH,
            not message sequence numbers)
        label_name : str
            Label name to apply
        source_folder : str
            The folder the UIDs belong to. UIDs are only meaningful within the
            folder they were read from, so this MUST match the folder used in
            fetch_emails_for_user (returned as "folder" on each email dict).
        imap_host : str
            IMAP server hostname
        imap_port : int
            IMAP SSL port

        Returns
        -------
        bool
            True only if the label was actually applied to at least one UID.
        """
        if not email_uids:
            return False

        try:
            imap = self._connect(imap_host, imap_port)
        except Exception as e:
            logger.error(f"Failed to connect to IMAP server to apply label for {user_id}: {e}")
            return False
        any_success = False
        try:
            imap.login(email_address.strip(), app_password.strip())
            # IMPORTANT: select the SAME folder the UIDs came from, not always INBOX
            status, _ = imap.select(self._mailbox_arg(source_folder), readonly=False)
            if status != "OK":
                logger.error(f"â Could not select folder '{source_folder}' to apply label")
                return False

            is_gmail = "gmail" in imap_host.lower()

            if is_gmail:
                any_success = self._apply_label_gmail_x_labels(imap, email_uids, label_name)
            else:
                any_success = self._apply_label_via_copy(imap, email_uids, label_name)

            if any_success:
                logger.info(f"ð·ï¸  Applied label '{label_name}' to email(s) in folder '{source_folder}'")
            else:
                logger.error(f"â Label '{label_name}' was NOT applied to any email")

            return any_success

        except Exception as e:
            logger.error(f"â Error applying labels: {e}")
            return False
        finally:
            try:
                imap.close()
            except Exception:
                pass
            try:
                imap.logout()
            except Exception:
                pass

    @staticmethod
    def _quote_imap_string(value: str) -> str:
        """Quote a value for use as an IMAP quoted-string (escape \\ and ")."""
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'

    def _apply_label_gmail_x_labels(self, imap: imaplib.IMAP4_SSL, email_uids: List[str], label_name: str) -> bool:
        """
        Apply a label using Gmail's IMAP extension: STORE +X-GM-LABELS ("label").
        Auto-creates the label if it doesn't already exist. Properly quotes
        label names containing spaces (e.g. "Awaiting reply"), unlike a bare
        UID COPY which breaks on multi-word label/folder names.
        """
        label_arg = f'({self._quote_imap_string(label_name)})'
        any_success = False
        for uid in email_uids:
            try:
                status, data = imap.uid('STORE', uid, '+X-GM-LABELS', label_arg)
                if status == "OK":
                    logger.info(f"â Applied label '{label_name}' via X-GM-LABELS (UID {uid})")
                    any_success = True
                else:
                    logger.warning(f"â STORE X-GM-LABELS failed for UID {uid}: {data}")
            except Exception as e:
                logger.warning(f"â Error applying label '{label_name}' to UID {uid}: {e}")
        return any_success

    def _apply_label_via_copy(self, imap: imaplib.IMAP4_SSL, email_uids: List[str], label_name: str) -> bool:
        """
        Fallback for non-Gmail IMAP servers where labels are plain folders:
        UID COPY the message into the label folder, creating it if needed.
        The folder name is quoted so multi-word names don't break the command.
        """
        quoted_label = self._quote_imap_string(label_name)
        any_success = False
        for uid in email_uids:
            try:
                status, data = imap.uid('COPY', uid, quoted_label)
                if status == "OK":
                    logger.info(f"â Copied email to label folder '{label_name}' (UID {uid})")
                    any_success = True
                else:
                    logger.warning(f"â Failed to copy email to label folder '{label_name}' (UID {uid}): {data}")
            except imaplib.IMAP4.error as e:
                logger.warning(f"â COPY failed for UID {uid}, attempting to create folder '{label_name}': {e}")
                try:
                    imap.create(quoted_label)
                    status, data = imap.uid('COPY', uid, quoted_label)
                    if status == "OK":
                        logger.info(f"â Created folder and copied email to label '{label_name}' (UID {uid})")
                        any_success = True
                    else:
                        logger.warning(f"â Retry failed to copy email to label '{label_name}' (UID {uid}): {data}")
                except Exception as e2:
                    logger.warning(f"â Could not create/copy to label '{label_name}': {e2}")
            except Exception as e:
                logger.warning(f"â Error copying email to label '{label_name}': {e}")
        return any_success

    def send_emails_to_agent(
        self,
        user_id: str,
        emails: List[Dict[str, Any]],
        endpoint: str = "/api/log-email"
    ) -> Tuple[bool, Optional[str]]:
        """
        Send fetched emails to agent for storage and processing.

        Parameters
        ----------
        user_id : str
            User identifier
        emails : List[Dict[str, Any]]
            List of email dictionaries from fetch_emails_for_user()
        endpoint : str
            Agent endpoint to send emails to (default: /api/log-email)

        Returns
        -------
        Tuple[bool, Optional[str]]
            (success, error_message)
        """
        if not emails:
            return True, None

        url = f"{self.agent_url}{endpoint}"

        # Group emails by thread (first email's message_id)
        # For simplicity, send each email as a separate thread
        for email_data in emails:
            try:
                # Convert timestamp to ISO format with timezone
                dt = datetime.strptime(email_data['timestamp'], "%Y-%m-%d %H:%M:%S")
                dt = dt.replace(tzinfo=timezone.utc)
                iso_timestamp = dt.isoformat()
            except Exception:
                iso_timestamp = email_data['timestamp']

            payload = {
                "user_id": user_id,
                "thread_id": email_data['message_id'],
                "messages": [{
                    "message_id": email_data['message_id'],
                    "from_address": email_data['from_address'],
                    "to": [user_id],  # Assume email was sent to user
                    "subject": email_data['subject'],
                    "timestamp": iso_timestamp,
                    "body": email_data['body']
                }]
            }

            try:
                logger.debug(f"ð¤ Sending email {email_data['message_id']} to agent...")
                response = requests.post(
                    url,
                    json=payload,
                    headers=self._headers,
                    timeout=30
                )

                if response.status_code == 200:
                    logger.debug(f"â Email {email_data['message_id']} sent to agent successfully")
                else:
                    logger.warning(f"â ï¸  Agent returned HTTP {response.status_code} for {email_data['message_id']}")

            except requests.exceptions.RequestException as e:
                logger.error(f"â Failed to send email {email_data['message_id']} to agent: {e}")
                return False, str(e)

        logger.info(f"â Sent {len(emails)} email(s) to agent for {user_id}")
        return True, None

    def _fetch_parent_emails(
        self,
        user: dict,
        ref_ids: List[str],
        username: str,
    ) -> List[Dict[str, Any]]:
        """
        Fetch thread-parent emails from IMAP that are not yet in the local cache.

        ref_ids: message-ids to look up (from References / In-Reply-To headers).
        Returns a list of email dicts (same format as fetch_emails_for_user) for
        those that were found in IMAP and were not already stored locally.
        Capped at 10 lookups to keep overhead low.
        """
        if not ref_ids:
            return []

        # Only look up ones we don't already have
        try:
            from agent_backend.database.user_emails_db import get_message_ids_in_db
            existing = get_message_ids_in_db(username, ref_ids)
            to_fetch = [mid for mid in ref_ids if mid not in existing]
        except Exception:
            to_fetch = list(ref_ids)

        to_fetch = to_fetch[:10]
        if not to_fetch:
            return []

        logger.debug(f"  [thread] fetching {len(to_fetch)} parent email(s) from IMAP for {username}")
        fetched: List[Dict[str, Any]] = []

        try:
            imap = self._connect(user["imap_host"], user["imap_port"])
        except Exception as e:
            logger.warning(f"â ï¸  _fetch_parent_emails: IMAP connect failed: {e}")
            return []

        try:
            imap.login(user["email"].strip(), user["app_password"].strip())

            folders_to_try = ["INBOX"]
            if "gmail" in user.get("imap_host", "").lower():
                folders_to_try += ["[Gmail]/All Mail", "[Gmail]/Sent Mail"]

            remaining = list(to_fetch)
            for folder in folders_to_try:
                if not remaining:
                    break
                try:
                    status, _ = imap.select(self._mailbox_arg(folder), readonly=True)
                    if status != "OK":
                        continue
                except Exception:
                    continue

                for mid in list(remaining):
                    for search_term in [f'HEADER Message-ID "<{mid}>"',
                                        f'HEADER Message-ID "{mid}"']:
                        try:
                            status, data = imap.uid("search", None, search_term)
                            if status != "OK" or not data[0]:
                                continue
                            uids = data[0].split()[:1]
                            if not uids:
                                continue
                            uid_str = uids[0].decode() if isinstance(uids[0], bytes) else str(uids[0])
                            status2, msg_data = imap.uid("fetch", uid_str, "(RFC822)")
                            if status2 != "OK" or not msg_data or not msg_data[0]:
                                continue
                            for item in msg_data:
                                if not (isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes)):
                                    continue
                                try:
                                    msg = email.message_from_bytes(item[1])
                                    msg_dt = self._parse_timestamp(msg)
                                    subj = self._decode_header_value(msg.get("Subject", "(no subject)"))
                                    from_raw = self._decode_header_value(msg.get("From", ""))
                                    found_mid = (msg.get("Message-ID") or "").strip().strip("<>") or mid
                                    fetched.append({
                                        "message_id":    found_mid,
                                        "from_address":  self._extract_email_address(from_raw),
                                        "to_address":    self._decode_header_value(msg.get("To", "")),
                                        "cc":            self._decode_header_value(msg.get("Cc", "")),
                                        "in_reply_to":   (msg.get("In-Reply-To") or "").strip().strip("<>"),
                                        "references_ids": (msg.get("References") or "").strip(),
                                        "subject":       subj,
                                        "timestamp":     msg_dt.strftime("%Y-%m-%d %H:%M:%S"),
                                        "body":          self._get_plain_body(msg),
                                        "uid":           uid_str,
                                        "folder":        folder,
                                    })
                                    remaining.remove(mid)
                                    break
                                except Exception:
                                    pass
                            break
                        except Exception:
                            continue
        except Exception as e:
            logger.warning(f"â ï¸  _fetch_parent_emails error: {e}")
        finally:
            try:
                imap.close()
            except Exception:
                pass
            try:
                imap.logout()
            except Exception:
                pass

        if fetched:
            logger.debug(f"  [thread] fetched {len(fetched)} parent email(s) for {username}")
        return fetched

    def _user_lock(self, user_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._user_locks.setdefault(user_id, threading.Lock())

    def fetch_and_process_for_user(self, user_id: str) -> Tuple[int, Optional[str]]:
        """
        Fetch and process new emails for a single user:
        1. Fetch emails above the stored per-folder UID position
        2. Run the label -> auto-draft pipeline via /api/label-email-async
           (identical to the pipeline used for Thunderbird-received mail)
        3. Apply returned label via IMAP
        4. Store email data via /api/log-email
        5. Advance the UID position past that email

        The position moves one email at a time, so a crash or restart resumes
        at the first unhandled email instead of redoing or dropping the batch.

        Returns
        -------
        Tuple[int, Optional[str]]
            (number_of_emails_processed, error_message)
        """
        # The monitor loop, /api/imap/fetch and the settings routes can all
        # trigger a sync; two at once would label and draft every email twice.
        lock = self._user_lock(user_id)
        if not lock.acquire(blocking=False):
            logger.info(f"IMAP sync already running for {user_id}; skipping this trigger")
            return 0, None
        try:
            started = time.monotonic()
            result = self._fetch_and_process_locked(user_id)
            imap_deletions.maybe_check_deletions(self, user_id, started + USER_TIME_BUDGET_SECONDS)
            return result
        finally:
            lock.release()

    def _process_one_email(
        self, user_id: str, user: dict, email_data: Dict[str, Any]
    ) -> Tuple[bool, bool]:
        """
        Cache, classify and label one email.

        Returns (ok, labeled). ok is False when the label pipeline produced no
        label although classification is enabled - the caller retries those.
        """
        # Persist full thread to user_emails SQLite (cleanup > 2 days old rows first)
        try:
            from agent_backend.database.user_emails_db import store_email_and_cleanup

            # If this is a reply, fetch and store missing parent emails first
            # so the cache always holds the full thread context.
            in_reply_to = email_data.get("in_reply_to", "")
            references_raw = email_data.get("references_ids", "")
            if in_reply_to or references_raw:
                ref_ids: List[str] = []
                if references_raw:
                    ref_ids = [r.strip("<>") for r in references_raw.split() if r.strip("<>")]
                if in_reply_to and in_reply_to not in ref_ids:
                    ref_ids.insert(0, in_reply_to)
                if ref_ids:
                    for parent in self._fetch_parent_emails(user, ref_ids, user['email']):
                        store_email_and_cleanup(user['email'], parent)

            store_email_and_cleanup(user['email'], email_data)
            logger.info("[EMAIL STORED] %s -> user_emails DB", email_data.get('subject', '')[:50])
        except Exception as _store_err:
            logger.warning("user_emails_db store skipped: %s", _store_err)

        # Run the full label -> auto-draft pipeline
        # (same background job used for Thunderbird-received mail)
        label, _pipeline_result = self.get_label_and_run_pipeline(user_id, [email_data])

        if not label:
            if self.enable_label_classification:
                logger.warning("No label returned from API")
                return False, False
            return True, False

        # Apply label via IMAP (using real UID + correct folder)
        labeled = self.apply_label_via_imap(
            user_id=user_id,
            email_address=user['email'],
            app_password=user['app_password'],
            email_uids=[email_data['uid']],
            label_name=label,
            source_folder=email_data.get('folder', 'INBOX'),
            imap_host=user['imap_host'],
            imap_port=user['imap_port']
        )
        if not labeled:
            logger.warning(f"Label '{label}' was not actually applied for UID {email_data['uid']}")
        return True, labeled

    def _fetch_and_process_locked(self, user_id: str) -> Tuple[int, Optional[str]]:
        user = self.db.get_user(user_id)
        if not user:
            return 0, f"User {user_id} not found in database"

        if not user['enabled']:
            return 0, f"IMAP disabled for user {user_id}"

        # Sent folder first: resolves drafts the user sent (see imap_sent.py).
        check_sent_folder(self, user_id, user)

        # last_check only seeds the very first sync of a folder; after that the
        # per-folder UID position decides what is new.
        last_check = None
        if user['last_check']:
            try:
                last_check = datetime.fromisoformat(user['last_check'])
            except (TypeError, ValueError):
                pass

        emails = self.fetch_emails_for_user(
            user_id=user_id,
            email_address=user['email'],
            app_password=user['app_password'],
            last_check=last_check,
            imap_host=user['imap_host'],
            imap_port=user['imap_port']
        )

        if not emails:
            return 0, None

        logger.info(f"Processing {len(emails)} email(s) for {user_id}...")

        processed_count = 0
        labeled_count = 0
        stored_count = 0
        started = time.monotonic()

        for email_data in emails:
            # One user's backlog must not hold up every other user on the
            # shared monitor thread; the rest is picked up next cycle.
            if time.monotonic() - started > USER_TIME_BUDGET_SECONDS:
                logger.info(
                    f"Time budget used for {user_id} after {processed_count} email(s); "
                    f"continuing next cycle"
                )
                break

            uid = int(email_data['uid'])
            folder = email_data['folder']
            uidvalidity = email_data['uidvalidity']
            attempt_key = (user_id, folder, uidvalidity, uid)

            if email_data.get("unreadable"):
                self.db.set_folder_state(user_id, folder, uidvalidity, uid)
                continue

            logger.info(f"Processing: {email_data['subject'][:50]}")

            ok = labeled = False
            try:
                ok, labeled = self._process_one_email(user_id, user, email_data)
            except Exception as e:
                logger.error(f"Error processing email UID {uid}: {e}")

            if not ok:
                attempts = self._attempts.get(attempt_key, 0) + 1
                if attempts < MAX_ATTEMPTS_PER_EMAIL:
                    # Leave the position where it is: this email and everything
                    # after it are retried on the next cycle.
                    self._attempts[attempt_key] = attempts
                    logger.warning(
                        f"Email UID {uid} for {user_id} not processed "
                        f"(attempt {attempts}/{MAX_ATTEMPTS_PER_EMAIL}); retrying next cycle"
                    )
                    break
                logger.error(
                    f"Giving up on email UID {uid} for {user_id} after "
                    f"{MAX_ATTEMPTS_PER_EMAIL} attempts; moving on unlabeled"
                )
            self._attempts.pop(attempt_key, None)

            if labeled:
                labeled_count += 1

            # Store email data via /api/log-email
            try:
                log_success, _ = self.send_emails_to_agent(
                    user_id,
                    [email_data],
                    endpoint="/api/log-email"
                )
                if log_success:
                    stored_count += 1
            except Exception as e:
                logger.warning(f"Failed to store email: {e}")

            # Checkpoint: this email is done and will not be fetched again.
            self.db.set_folder_state(user_id, folder, uidvalidity, uid)
            imap_deletions.record_ingested(self.db, user_id, email_data)
            processed_count += 1

        if processed_count > 0:
            self.db.update_last_check(user_id, datetime.now(timezone.utc))

        logger.info(f"Completed: {processed_count} processed, {labeled_count} labeled, {stored_count} stored")

        return processed_count, None

    def fetch_and_process_all_users(self) -> Dict[str, Any]:
        """
        Fetch and process emails for all enabled users.

        Returns
        -------
        Dict[str, Any]
            Summary of processing results
        """
        users = self.db.get_all_enabled_users()

        if not users:
            logger.info("ð­ No enabled users found in IMAP database")
            return {"total_users": 0, "results": []}

        logger.info(f"ð§ Starting IMAP fetch for {len(users)} user(s)...")

        results = []
        total_emails = 0

        for user in users:
            user_id = user['user_id']
            logger.info(f"ð Processing user: {user_id}")

            count, error = self.fetch_and_process_for_user(user_id)

            results.append({
                "user_id": user_id,
                "emails_fetched": count,
                "success": error is None,
                "error": error
            })

            total_emails += count

        logger.info(f"â IMAP fetch completed: {total_emails} total email(s) from {len(users)} user(s)")

        return {
            "total_users": len(users),
            "total_emails": total_emails,
            "results": results
        }

    def start_background_monitoring(self, interval_seconds: int = 60):
        """
        Start background monitoring thread that fetches emails periodically.

        Parameters
        ----------
        interval_seconds : int
            Interval between fetch runs (default: 60 seconds)
        """
        if self._running:
            logger.warning("â ï¸  Background monitoring already running")
            return

        self._running = True

        def monitor_loop():
            logger.info(f"ð Started IMAP background monitoring (interval: {interval_seconds}s)")
            while self._running:
                try:
                    self.fetch_and_process_all_users()
                except Exception as e:
                    logger.error(f"â Error in monitoring loop: {e}")

                # Wait for next interval
                for _ in range(interval_seconds):
                    if not self._running:
                        break
                    time.sleep(1)

            logger.info("ð Stopped IMAP background monitoring")

        self._thread = threading.Thread(target=monitor_loop, daemon=True)
        self._thread.start()

    def stop_background_monitoring(self):
        """Stop background monitoring thread."""
        if not self._running:
            return

        logger.info("ð Stopping IMAP background monitoring...")
        self._running = False

        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None