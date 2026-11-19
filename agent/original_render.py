"""
agent/original_render.py
=======================================================================
Renders one email (IMAP, Gmail, or Zoho) as a self-contained, sanitized
HTML page -- the "open original" feature used by GET /api/email/original
in agent_backend/main.py.

Ported from impa-agent/impa_agent/app.py's _sanitize_email_html /
render_original_email, split into two entry points so both MIME-based
providers (IMAP, Gmail -- both hand us a parsed email.message.Message)
and Zoho (whose REST API gives JSON fields, not raw MIME) can share the
same sanitizing + page template:

  render_mime_message(msg)  -> IMAP / Gmail
  render_email_page(fields) -> Zoho

Inline (cid:) images are embedded as data URIs, remote images are
blocked by default (anti-tracking), scripts/handlers are stripped, and
real attachments are listed as downloadable data-URI links.
=======================================================================
"""

import base64
import html
import re
from typing import Dict, List, Optional

from bs4 import BeautifulSoup

from agent.mail_utils import decode_header_value


def _decode_part_payload(part) -> bytes:
    payload = part.get_payload(decode=True)
    return payload or b""


def _part_filename(part) -> Optional[str]:
    filename = part.get_filename()
    if filename:
        return decode_header_value(filename)
    content_type_raw = part.get("Content-Type", "")
    match = re.search(r'name="?([^";]+)"?', content_type_raw, re.IGNORECASE)
    if match:
        return decode_header_value(match.group(1))
    return None


def sanitize_email_html(html_content: str, inline_by_cid: Optional[Dict] = None):
    """
    Strip scripts/handlers, neutralize javascript: links, inline cid:
    images as data URIs (if inline_by_cid is given), and block remote
    images by default. Returns (sanitized_html, used_cids).
    """
    inline_by_cid = inline_by_cid or {}
    soup = BeautifulSoup(html_content, "html.parser")

    for tag in soup(["script", "iframe", "object", "embed", "link", "meta"]):
        tag.decompose()

    for tag in soup.find_all(True):
        for attr in list(tag.attrs):
            if attr.lower().startswith("on"):
                del tag.attrs[attr]
        style = tag.attrs.get("style")
        if style and "expression(" in style.lower():
            del tag.attrs["style"]

    for a in soup.find_all("a"):
        href = a.get("href", "")
        if href.strip().lower().startswith("javascript:"):
            del a["href"]
        a["target"] = "_blank"
        a["rel"] = "noopener noreferrer"

    used_cids = set()
    for img in soup.find_all("img"):
        src = img.get("src", "")
        if src.startswith("cid:"):
            cid = src[4:].strip("<>")
            part = inline_by_cid.get(cid)
            if part is not None:
                content_type = part.get_content_type()
                data = _decode_part_payload(part)
                b64 = base64.b64encode(data).decode("ascii")
                img["src"] = f"data:{content_type};base64,{b64}"
                used_cids.add(cid)
            else:
                img["src"] = ""
                img["alt"] = img.get("alt") or "[missing inline image]"
        else:
            img["data-original-src"] = src
            img["src"] = ""
            img["alt"] = img.get("alt") or "[remote image blocked]"

    return str(soup), used_cids


def render_email_page(fields: Dict) -> str:
    """
    The shared HTML page template. `fields`:
        subject, sender, recipient, cc (optional), date, body_html,
        attachments: [{"filename", "content_type", "size_kb", "data_uri"}]
    """
    subject = fields.get("subject") or "(No subject)"
    sender = fields.get("sender") or ""
    recipient = fields.get("recipient") or ""
    cc = fields.get("cc") or ""
    date_value = fields.get("date") or ""
    body_html = fields.get("body_html") or "<p><em>(No readable body)</em></p>"
    attachments = fields.get("attachments") or []

    attachments_html = ""
    if attachments:
        items = "".join(
            f'<li><a href="{a["data_uri"]}" download="{html.escape(a["filename"])}">'
            f'{html.escape(a["filename"])}</a> '
            f'<span class="meta">({a["content_type"]}, {a["size_kb"]} KB)</span></li>'
            for a in attachments
        )
        attachments_html = (
            f'<div class="attachments"><h3>Attachments ({len(attachments)})</h3>'
            f'<ul>{items}</ul></div>'
        )

    cc_row = f'<div class="row"><b>Cc:</b> {html.escape(cc)}</div>' if cc else ""

    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>{html.escape(subject)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #262624; color: #e5e3df; }}
  .email-header {{ padding: 20px 28px; border-bottom: 1px solid rgba(255,255,255,0.1); background: #2b2a28; }}
  .email-header h1 {{ font-size: 18px; margin: 0 0 10px; font-weight: 600; }}
  .email-header .row {{ font-size: 13px; color: #a8a29e; line-height: 1.6; }}
  .email-header .row b {{ color: #d6d3d1; font-weight: 500; }}
  .email-body {{ padding: 28px; background: #faf9f5; color: #1c1917; max-width: 900px; margin: 20px auto; border-radius: 8px; overflow-wrap: break-word; }}
  .plain-body {{ white-space: pre-wrap; font-family: inherit; margin: 0; }}
  .attachments {{ max-width: 900px; margin: 0 auto 40px; padding: 0 28px; }}
  .attachments h3 {{ font-size: 14px; color: #a8a29e; font-weight: 500; margin-bottom: 8px; }}
  .attachments ul {{ list-style: none; padding: 0; margin: 0; }}
  .attachments li {{ padding: 10px 14px; background: #2b2a28; border: 1px solid rgba(255,255,255,0.08); border-radius: 8px; margin-bottom: 8px; }}
  .attachments a {{ color: #da7756; text-decoration: none; font-weight: 500; }}
  .attachments a:hover {{ text-decoration: underline; }}
  .attachments .meta {{ color: #78716c; font-size: 12px; margin-left: 6px; }}
  img {{ max-width: 100%; height: auto; }}
</style>
</head>
<body>
  <div class="email-header">
    <h1>{html.escape(subject)}</h1>
    <div class="row"><b>From:</b> {html.escape(sender)}</div>
    <div class="row"><b>To:</b> {html.escape(recipient)}</div>
    {cc_row}
    <div class="row"><b>Date:</b> {html.escape(date_value)}</div>
  </div>
  <div class="email-body">{body_html}</div>
  {attachments_html}
</body>
</html>"""


def extract_mime_attachments(msg) -> List[Dict]:
    """Return [{filename, content_type, size_kb, data_uri}] for real attachments in a MIME message."""
    inline_by_cid: Dict = {}
    attachment_parts = []
    html_part = None

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            content_type = part.get_content_type()
            cid = part.get("Content-ID")
            if cid:
                inline_by_cid[cid.strip("<>")] = part
            if content_type == "text/html" and html_part is None:
                html_part = part
            filename = _part_filename(part)
            disposition = str(part.get("Content-Disposition", "")).lower()
            if filename and content_type not in ("text/html", "text/plain"):
                attachment_parts.append(part)
            elif filename and "attachment" in disposition:
                attachment_parts.append(part)

    used_cids: set = set()
    if html_part is not None:
        charset = html_part.get_content_charset() or "utf-8"
        raw_html = _decode_part_payload(html_part).decode(charset, errors="replace")
        _, used_cids = sanitize_email_html(raw_html, inline_by_cid)

    attachments: List[Dict] = []
    for part in attachment_parts:
        cid = part.get("Content-ID")
        cid_stripped = cid.strip("<>") if cid else None
        if cid_stripped and cid_stripped in used_cids:
            continue
        data = _decode_part_payload(part)
        if not data:
            continue
        filename = _part_filename(part) or "attachment"
        content_type = part.get_content_type()
        b64 = base64.b64encode(data).decode("ascii")
        attachments.append({
            "filename": filename,
            "content_type": content_type,
            "size_kb": round(len(data) / 1024, 1),
            "data_uri": f"data:{content_type};base64,{b64}",
        })
    return attachments


def data_uri_to_attachment(att: Dict) -> Optional[Dict]:
    """{filename, content_type, data_uri} -> the {filename, content_type,
    content_base64} shape the send/draft tools and connectors accept."""
    uri = att.get("data_uri") or ""
    _, _, b64 = uri.partition("base64,")
    if not b64:
        return None
    return {
        "filename": att.get("filename") or "attachment",
        "content_type": att.get("content_type") or "application/octet-stream",
        "content_base64": b64,
    }


def mime_attachments_for_resend(msg) -> List[Dict]:
    """Every file part of `msg`, ready to re-attach when forwarding.

    Unlike extract_mime_attachments() this keeps inline (cid:) images and
    files sent with Content-Disposition: inline (Apple Mail does this for
    PDFs) -- the forward is rebuilt from the plain-text body, so anything not
    re-attached here would be lost."""
    out: List[Dict] = []
    if not msg.is_multipart():
        return out
    for part in msg.walk():
        if part.is_multipart():
            continue
        content_type = part.get_content_type()
        filename = _part_filename(part)
        disposition = str(part.get("Content-Disposition", "")).lower()
        is_file = (filename and content_type not in ("text/plain", "text/html")) or "attachment" in disposition
        if not is_file:
            continue
        data = _decode_part_payload(part)
        if not data:
            continue
        out.append({
            "filename": filename or "attachment",
            "content_type": content_type,
            "content_base64": base64.b64encode(data).decode("ascii"),
        })
    return out


def render_mime_message(msg) -> str:
    """Render a parsed email.message.Message (IMAP / Gmail raw fetch) as a
    sanitized HTML page."""
    sender = decode_header_value(msg.get("From"))
    recipient = decode_header_value(msg.get("To"))
    cc = decode_header_value(msg.get("Cc"))
    subject = decode_header_value(msg.get("Subject")) or "(No subject)"
    date_value = msg.get("Date") or ""

    inline_by_cid = {}
    attachment_parts = []
    html_part = None
    plain_part = None

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            content_type = part.get_content_type()
            cid = part.get("Content-ID")
            if cid:
                inline_by_cid[cid.strip("<>")] = part
            if content_type == "text/html" and html_part is None:
                html_part = part
            elif content_type == "text/plain" and plain_part is None:
                plain_part = part

            filename = _part_filename(part)
            disposition = str(part.get("Content-Disposition", "")).lower()
            if filename and content_type not in ("text/html", "text/plain"):
                attachment_parts.append(part)
            elif filename and "attachment" in disposition:
                attachment_parts.append(part)
    else:
        if msg.get_content_type() == "text/html":
            html_part = msg
        else:
            plain_part = msg

    used_cids = set()
    if html_part is not None:
        charset = html_part.get_content_charset() or "utf-8"
        raw_html = _decode_part_payload(html_part).decode(charset, errors="replace")
        body_html, used_cids = sanitize_email_html(raw_html, inline_by_cid)
    elif plain_part is not None:
        charset = plain_part.get_content_charset() or "utf-8"
        text = _decode_part_payload(plain_part).decode(charset, errors="replace")
        body_html = f"<pre class='plain-body'>{html.escape(text)}</pre>"
    else:
        body_html = "<p><em>(No readable body)</em></p>"

    attachments: List[Dict] = []
    for part in attachment_parts:
        cid = part.get("Content-ID")
        cid_stripped = cid.strip("<>") if cid else None
        if cid_stripped and cid_stripped in used_cids:
            continue
        data = _decode_part_payload(part)
        if not data:
            continue
        filename = _part_filename(part) or "attachment"
        content_type = part.get_content_type()
        b64 = base64.b64encode(data).decode("ascii")
        attachments.append({
            "filename": filename,
            "content_type": content_type,
            "size_kb": round(len(data) / 1024, 1),
            "data_uri": f"data:{content_type};base64,{b64}",
        })

    return render_email_page({
        "subject": subject,
        "sender": sender,
        "recipient": recipient,
        "cc": cc,
        "date": date_value,
        "body_html": body_html,
        "attachments": attachments,
    })
