"""
agent/mail_utils.py
=======================================================================
Provider-independent email parsing / cleaning helpers, shared by the IMAP
code in agent/tool.py and the Gmail / Zoho connectors in agent/connectors.py.
(Moved out of agent/tool.py unchanged; tool.py re-imports them.)
=======================================================================
"""

import re
import html
import email
import email.header
from email.header import decode_header

def decode_header_value(value):
    if not value:
        return ""

    decoded = email.header.decode_header(value)

    result = []

    for part, encoding in decoded:
        if isinstance(part, bytes):
            result.append(part.decode(encoding or "utf-8", errors="replace"))
        else:
            result.append(part)

    return "".join(result)


def get_email_body(msg) -> str:
    """
    Extract a readable text body from an email.

    Preference:
    1. text/plain
    2. text/html
    """

    if msg.is_multipart():
        plain_text = None
        html_text = None

        for part in msg.walk():
            content_type = part.get_content_type()
            disposition = str(part.get("Content-Disposition", ""))

            if "attachment" in disposition.lower():
                continue

            payload = part.get_payload(decode=True)

            if payload is None:
                continue

            charset = part.get_content_charset() or "utf-8"

            try:
                text = payload.decode(charset, errors="replace")
            except Exception:
                text = payload.decode("utf-8", errors="replace")

            if content_type == "text/plain":
                plain_text = text

            elif content_type == "text/html":
                html_text = text

        return plain_text or html_text or ""

    payload = msg.get_payload(decode=True)

    if payload is None:
        return ""

    charset = msg.get_content_charset() or "utf-8"

    try:
        return payload.decode(charset, errors="replace")
    except Exception:
        return payload.decode("utf-8", errors="replace")


def clean_email_body(body):
    """
    Clean email body by removing:
    - HTML tags and code
    - All URLs/links
    - Email disclaimers
    - Excessive whitespace
    """
    if not body:
        return ""

    body = html.unescape(body)
    body = re.sub(r'<!--.*?-->', '', body, flags=re.DOTALL)
    body = re.sub(r'<script[^>]*>.*?</script>', '', body, flags=re.DOTALL | re.IGNORECASE)
    body = re.sub(r'<style[^>]*>.*?</style>', '', body, flags=re.DOTALL | re.IGNORECASE)
    body = re.sub(r'<[^>]+>', '', body)

    body = re.sub(r'https?://[^\s<>"{}|\\^`\[\]]+', '', body)
    body = re.sub(r'www\.[^\s<>"{}|\\^`\[\]]+', '', body)
    body = re.sub(r'<[^\s]+@[^\s]+>', '', body)
    body = re.sub(r'mailto:[^\s]+', '', body)

    disclaimer_patterns = [
        r'this\s+email.*?confidential.*?intended.*?recipient.*?(?:\n|$)',
        r'confidentiality\s+notice:.*?(?:\n\n|\Z)',
        r'disclaimer:.*?(?:\n\n|\Z)',
        r'this\s+message.*?confidential.*?(?:\n\n|\Z)',
        r'if\s+you.*?not.*?intended\s+recipient.*?(?:\n\n|\Z)',
        r'please\s+consider\s+the\s+environment\s+before\s+printing.*?(?:\n|$)',
        r'virus.*?free.*?checked.*?(?:\n\n|\Z)',
        r'unsubscribe.*?(?:\n\n|\Z)',
        r'to\s+unsubscribe.*?(?:\n|$)',
        r'click\s+here\s+to.*?(?:\n|$)',
        r'you\s+received\s+this\s+email\s+because.*?(?:\n\n|\Z)',
    ]
    for pattern in disclaimer_patterns:
        body = re.sub(pattern, '', body, flags=re.IGNORECASE | re.DOTALL)

    body = re.sub(r'\n--\s*\n.*', '', body, flags=re.DOTALL)
    body = re.sub(r'\n_{5,}.*', '', body, flags=re.DOTALL)
    body = re.sub(r'\n={5,}.*', '', body, flags=re.DOTALL)
    body = re.sub(r'\n-{5,}.*', '', body, flags=re.DOTALL)
    body = re.sub(r'\n(best\s+regards?|sincerely|thanks?|cheers|regards),?\s*\n.*', '', body, flags=re.DOTALL | re.IGNORECASE)

    body = re.sub(r'\n{3,}', '\n\n', body)
    body = re.sub(r'[ \t]+', ' ', body)
    body = re.sub(r' +\n', '\n', body)
    body = re.sub(r'\n ', '\n', body)

    return body.strip()


def extract_new_content(body):
    """
    Remove quoted/nested email content from body.
    Returns only the new content written in this specific message.
    """
    if not body:
        return ""

    lines = body.split('\n')
    new_content = []

    for line in lines:
        if re.match(r'^On .+wrote:\s*$', line.strip()):
            break
        if re.match(r'^>\s*', line):
            break
        if re.match(r'^From:\s*', line.strip()):
            break
        if re.match(r'^-{3,}', line.strip()):
            break
        if 'wrote:' in line and '@' in line and '<' in line:
            break
        new_content.append(line)

    result = '\n'.join(new_content).strip()
    result = re.sub(r'\n{3,}', '\n\n', result)
    return result


def clean_header_str(header_value):
    """Decode MIME email headers safely."""

    if not header_value:
        return ""

    decoded_list = decode_header(header_value)

    text_parts = []

    for bytes_or_str, encoding in decoded_list:

        if isinstance(bytes_or_str, bytes):
            text_parts.append(
                bytes_or_str.decode(
                    encoding or "utf-8",
                    errors="replace"
                )
            )
        else:
            text_parts.append(str(bytes_or_str))

    return "".join(text_parts)


def get_max_attachment_size_kb(msg):
    """
    Return the largest attachment size in KB.

    Only actual attachments / parts with filenames
    are considered.
    """

    if not msg.is_multipart():
        return 0.0

    max_att_bytes = 0

    for part in msg.walk():

        content_disposition = str(
            part.get_content_disposition() or ""
        ).lower()

        content_type = str(
            part.get_content_type() or ""
        ).lower()

        filename = part.get_filename()

        # Check name parameter in Content-Type
        if not filename:

            content_type_raw = part.get(
                "Content-Type",
                ""
            )

            match = re.search(
                r'name="?([^";]+)"?',
                content_type_raw,
                re.IGNORECASE
            )

            if match:
                filename = match.group(1)

        # Skip normal email body parts
        if content_type in [
            "text/plain",
            "text/html",
            "multipart/alternative",
            "multipart/related"
        ]:

            if (
                "attachment" not in content_disposition
                and not filename
            ):
                continue

        # Attachment
        if "attachment" in content_disposition or filename:

            payload = part.get_payload(
                decode=True
            )

            if payload:

                att_size = len(payload)

                if att_size > max_att_bytes:
                    max_att_bytes = att_size

    return max_att_bytes / 1024.0
