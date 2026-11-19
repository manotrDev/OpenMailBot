"""
HTTP side of add-on pairing and device keys (see backend/services/device_keys.py
for the protocol and why it is shaped the way it is).

Routes
    POST   /api/pair/start            add-on: begin a pairing
    GET    /pair/{pair_id}            person at the server: approval page
    POST   /api/pair/{pair_id}/approve
    POST   /api/pair/{pair_id}/deny
    POST   /api/pair/{pair_id}/claim  add-on: collect the key (once)
    GET    /api/devices               paired device: list devices for its mailboxes
    DELETE /api/devices/{id|current}  paired device: revoke one

`enforce_device_key` is installed as an app-wide dependency. A request that
presents a device key is held to the mailboxes that key was approved for. The
Gmail add-on, which cannot pair, presents a Google identity token instead
(backend/google_identity.py); once GOOGLE_ADDON_CLIENT_IDS is set, a valid one
holds the request to the single mailbox in the token. Requests with neither are
still accepted unless REQUIRE_DEVICE_KEY is on.
"""
import hmac
import html
import ipaddress
import secrets
import threading
import time
from typing import List, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from agent.config import settings
from backend import admin_auth, google_identity
from backend.services import user_admin
from backend.services.device_keys import (
    KEY_PREFIX, DeviceKeyStore, PairingError, PairingManager, normalize_pairing_key,
)

router = APIRouter()
device_keys = DeviceKeyStore()
pairings = PairingManager(device_keys)

# Lets this process call its own API (the IMAP sync loop does) when
# REQUIRE_DEVICE_KEY is on. Regenerated at every start, never leaves memory.
INTERNAL_HEADER = "X-OMB-Internal"
INTERNAL_SECRET = secrets.token_urlsafe(32)
INTERNAL_HEADERS = {INTERNAL_HEADER: INTERNAL_SECRET}

# Reachable without a device key even when REQUIRE_DEVICE_KEY is on.
_OPEN_PATHS = {"/", "/health", "/handshake", "/favicon.ico", "/docs", "/redoc",
               "/openapi.json", "/admin", "/api/public-key"}
_OPEN_PREFIXES = ("/pair/", "/api/pair/", "/api/admin/")


# ---------------------------------------------------------------------------
# App-wide check
# ---------------------------------------------------------------------------

def _bearer(request: Request) -> str:
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


async def _claimed_user_ids(request: Request) -> List[str]:
    """Every user_id this request names: path, query string and JSON body."""
    claimed = [request.path_params.get("user_id"), request.query_params.get("user_id")]
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and \
            "json" in (request.headers.get("content-type") or ""):
        try:
            body = await request.json()   # cached by Starlette; the route can read it again
        except Exception:
            body = None
        if isinstance(body, dict):
            claimed += [body.get("user_id"), body.get("userId")]
    return [str(c).strip().lower() for c in claimed if isinstance(c, str) and c.strip()]


async def _require_mailboxes(request: Request, allowed: List[str], detail: str) -> None:
    """403 unless every mailbox the request names is one of `allowed`."""
    for claimed in await _claimed_user_ids(request):
        if claimed not in allowed:
            raise HTTPException(status_code=403, detail=detail)


async def _refuse_deactivated(request: Request) -> None:
    """403 when the request names a mailbox the admin has deactivated. The
    admin panel itself (admin routes, or any call with an admin token) is let
    through so the mailbox can still be inspected and reactivated."""
    store = user_admin.status_store()
    if not store.deactivated():
        return
    if request.url.path.startswith("/api/admin/") or admin_auth.is_admin(request):
        return
    for claimed in await _claimed_user_ids(request):
        if store.is_deactivated(claimed):
            raise HTTPException(status_code=403,
                                detail="This mailbox has been deactivated by the administrator.")


async def enforce_device_key(request: Request) -> None:
    await _refuse_deactivated(request)
    token = _bearer(request)
    # Other bearer values (the admin panel sends its own) are not ours to judge.
    # Device keys carry KEY_PREFIX; identity tokens are JWTs ("eyJ…" with two dots).
    is_device_key = token.startswith(KEY_PREFIX)
    device = device_keys.lookup(token) if is_device_key else None

    if is_device_key and device is None:
        raise HTTPException(status_code=401, detail="This device is no longer paired. Connect again from the add-on.")

    # Gmail add-on: a Google identity token, accepted only once the operator has
    # listed the add-on's client id. With the list empty it is ignored here.
    if not is_device_key and google_identity.enabled() and google_identity.looks_like_identity_token(token):
        try:
            mailbox = await google_identity.verify(token)
        except google_identity.IdentityError as e:
            raise HTTPException(status_code=e.status, detail=e.reason)
        request.state.google_identity = mailbox
        await _require_mailboxes(request, [mailbox], "This Google sign-in is not for that mailbox.")
        return

    if device is None:
        path = request.url.path
        internal = hmac.compare_digest(request.headers.get(INTERNAL_HEADER, ""), INTERNAL_SECRET)
        is_open = path in _OPEN_PATHS or path.startswith(_OPEN_PREFIXES)
        if settings.REQUIRE_DEVICE_KEY and not internal and not is_open:
            raise HTTPException(status_code=401, detail="This server only accepts paired devices. Use Connect in the add-on.")
        return

    request.state.device = device
    await _require_mailboxes(request, device["user_ids"], "This device is not paired for that mailbox.")


# ---------------------------------------------------------------------------
# Who may approve
# ---------------------------------------------------------------------------

def _is_at_the_server(request: Request) -> bool:
    """True when the browser is on the server machine itself. A reverse proxy
    also connects from loopback, so any forwarding header means "not local"."""
    if any(h in request.headers for h in ("x-forwarded-for", "forwarded", "x-real-ip")):
        return False
    try:
        return ipaddress.ip_address(request.client.host).is_loopback
    except (AttributeError, ValueError):
        return False


def _require_same_origin(request: Request) -> None:
    """Only our own approval page may answer a pairing. Without this, any web
    page open in a browser on the server machine could approve its own request."""
    origin = request.headers.get("origin") or ""
    fetch_site = request.headers.get("sec-fetch-site")
    same_host = bool(origin) and urlparse(origin).netloc == (request.headers.get("host") or "")
    if not same_host or (fetch_site is not None and fetch_site != "same-origin"):
        raise HTTPException(status_code=403, detail="Approve from the pairing page on this server.")


# Wrong pairing keys across all requests. Each request already dies after a few
# wrong attempts; this stops someone opening request after request to keep guessing.
_WRONG_KEY_WINDOW_SECONDS = 10 * 60
_WRONG_KEY_LIMIT = 20
_wrong_keys: List[float] = []
_wrong_keys_lock = threading.Lock()


def _pairing_key_matches(typed: str) -> bool:
    """PAIRING_PASSWORD from .env, when set, replaces the generated key."""
    override = settings.PAIRING_PASSWORD
    if override:
        return hmac.compare_digest(typed.encode(), override.encode())
    expected = normalize_pairing_key(device_keys.get_pairing_key())
    return hmac.compare_digest(normalize_pairing_key(typed).encode(), expected.encode())


def _require_approver(request: Request, pair_id: str, typed_key: Optional[str]) -> None:
    """On the server machine anyone may answer; from anywhere else the server's
    pairing key is required."""
    if _is_at_the_server(request):
        return
    typed_key = (typed_key or "").strip()
    if not typed_key:
        raise HTTPException(status_code=403, detail="Enter the server pairing key.")

    now = time.time()
    with _wrong_keys_lock:
        _wrong_keys[:] = [t for t in _wrong_keys if t > now - _WRONG_KEY_WINDOW_SECONDS]
        locked_out = len(_wrong_keys) >= _WRONG_KEY_LIMIT
    if locked_out:
        raise HTTPException(
            status_code=429,
            detail="Too many wrong pairing keys. Wait ten minutes, or approve on the server machine.",
        )

    if not _pairing_key_matches(typed_key):
        with _wrong_keys_lock:
            _wrong_keys.append(now)
        try:
            pairings.count_failed_attempt(pair_id)
        except PairingError as e:
            _raise(e)
        raise HTTPException(status_code=403, detail="Wrong pairing key.")


def _raise(err: PairingError):
    raise HTTPException(status_code=err.status, detail=err.message)


# ---------------------------------------------------------------------------
# Add-on side
# ---------------------------------------------------------------------------

class PairStartRequest(BaseModel):
    user_ids: List[str]
    device_name: str = "Mail add-on"
    challenge: str            # hex SHA-256 of the verifier the add-on keeps


class PairClaimRequest(BaseModel):
    verifier: str


@router.post("/api/pair/start")
async def pair_start(payload: PairStartRequest, request: Request):
    try:
        started = pairings.start(
            payload.user_ids, payload.device_name, payload.challenge,
            requested_from=request.client.host if request.client else "",
        )
    except PairingError as e:
        _raise(e)
    return {**started, "approve_path": f"/pair/{started['pair_id']}"}


@router.post("/api/pair/{pair_id}/claim")
async def pair_claim(pair_id: str, payload: PairClaimRequest):
    try:
        return pairings.claim(pair_id, payload.verifier)
    except PairingError as e:
        _raise(e)


# ---------------------------------------------------------------------------
# Approval side
# ---------------------------------------------------------------------------

class PairApproveRequest(BaseModel):
    code: str
    pairing_key: Optional[str] = None


class PairDenyRequest(BaseModel):
    pairing_key: Optional[str] = None


@router.post("/api/pair/{pair_id}/approve")
async def pair_approve(pair_id: str, payload: PairApproveRequest, request: Request):
    _require_same_origin(request)
    _require_approver(request, pair_id, payload.pairing_key)
    try:
        pairings.approve(pair_id, payload.code)
    except PairingError as e:
        _raise(e)
    return {"status": "approved"}


@router.post("/api/pair/{pair_id}/deny")
async def pair_deny(pair_id: str, payload: PairDenyRequest, request: Request):
    _require_same_origin(request)
    _require_approver(request, pair_id, payload.pairing_key)
    try:
        pairings.deny(pair_id)
    except PairingError as e:
        _raise(e)
    return {"status": "denied"}


_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
    ),
}

_PAGE_STYLE = """
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
       background:#0a0a0a;color:#e5e5e5;font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;padding:24px}
  main{width:100%;max-width:420px;background:#171717;border:1px solid #3f2a14;border-radius:16px;padding:28px}
  h1{font-size:19px;margin:0 0 6px;color:#fdba74}
  p{margin:0 0 14px;color:#a3a3a3}
  p.hint{font-size:12px;margin:6px 0 0;color:#737373}
  dl{margin:0 0 18px;padding:14px;background:#0a0a0a;border:1px solid #262626;border-radius:10px}
  dt{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:#737373;margin-top:10px}
  dt:first-child{margin-top:0}
  dd{margin:2px 0 0;word-break:break-word}
  label{display:block;font-size:12px;color:#a3a3a3;margin:14px 0 6px}
  input{width:100%;box-sizing:border-box;background:#0a0a0a;border:1px solid #7c4a1e;border-radius:8px;
        color:#fafafa;padding:11px 12px;font-size:16px}
  input#code{letter-spacing:.3em;text-transform:uppercase;text-align:center;font-size:20px}
  .row{display:flex;gap:10px;margin-top:20px}
  button{flex:1;border-radius:10px;padding:11px;font-size:15px;font-weight:600;cursor:pointer;border:1px solid transparent}
  #approve{background:#f97316;color:#000}
  #deny{background:transparent;color:#d4d4d4;border-color:#404040}
  button:disabled{opacity:.45;cursor:default}
  #msg{margin-top:14px;font-size:13px;border-radius:8px;padding:10px 12px;display:none}
  #msg.err{display:block;background:#2a0f0f;border:1px solid #7f1d1d;color:#fca5a5}
  #msg.ok{display:block;background:#0c2417;border:1px solid #166534;color:#86efac}
"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    doc = (
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Pair a device · OpenMailBot</title>"
        f"<style>{_PAGE_STYLE}</style></head><body><main>{body}</main></body></html>"
    )
    return HTMLResponse(doc, status_code=status, headers=_PAGE_HEADERS)


@router.get("/pair/{pair_id}", response_class=HTMLResponse)
async def pair_page(pair_id: str, request: Request):
    try:
        info = pairings.describe(pair_id)
    except PairingError as e:
        return _page(f"<h1>Pairing request not found</h1><p>{html.escape(e.message)}</p>", status=404)

    if info["status"] != "pending":
        return _page(f"<h1>Already answered</h1><p>This request was {html.escape(info['status'])}. "
                     "You can close this page.</p>")

    local = _is_at_the_server(request)

    mailboxes = "<br>".join(html.escape(u) for u in info["user_ids"])
    password_field = "" if local else (
        "<label for=\"pairing-key\">Server pairing key</label>"
        "<input id=\"pairing-key\" autocomplete=\"off\" autocapitalize=\"characters\" spellcheck=\"false\">"
        "<p class=\"hint\">It is printed when the OpenMailBot server starts and shown in its admin "
        "dashboard. Not needed when you open this page on the server machine itself.</p>"
    )
    body = f"""
<h1>Pair a device with OpenMailBot?</h1>
<p>A mail add-on is asking to work with this server. Approve only if you just pressed Connect in it.</p>
<dl>
  <dt>Device</dt><dd>{html.escape(info['device_name'])}</dd>
  <dt>Mailboxes it will act for</dt><dd>{mailboxes}</dd>
  <dt>Asked from</dt><dd>{html.escape(info['requested_from'] or 'unknown')}</dd>
</dl>
<label for="code">Type the 6-character code shown in the add-on</label>
<input id="code" maxlength="8" autocomplete="off" autocapitalize="characters" spellcheck="false" autofocus>
{password_field}
<div class="row"><button id="deny" type="button">Deny</button><button id="approve" type="button">Approve</button></div>
<div id="msg" role="status"></div>
<script>
(function () {{
  var base = "/api/pair/" + encodeURIComponent({pair_id!r});
  var msg = document.getElementById("msg");
  var buttons = [document.getElementById("approve"), document.getElementById("deny")];
  function show(text, ok) {{ msg.textContent = text; msg.className = ok ? "ok" : "err"; }}
  function send(action, body) {{
    buttons.forEach(function (b) {{ b.disabled = true; }});
    var pk = document.getElementById("pairing-key");
    if (pk) body.pairing_key = pk.value;
    fetch(base + "/" + action, {{
      method: "POST", headers: {{ "Content-Type": "application/json" }}, body: JSON.stringify(body)
    }}).then(function (res) {{
      return res.json().catch(function () {{ return {{}}; }}).then(function (data) {{
        if (res.ok) {{
          show(action === "approve" ? "Approved. Return to your mail app; it will finish connecting by itself."
                                    : "Denied. Nothing was paired.", action === "approve");
          document.getElementById("code").disabled = true;
          return;
        }}
        show(typeof data.detail === "string" ? data.detail : "Could not complete the request.", false);
        buttons.forEach(function (b) {{ b.disabled = false; }});
      }});
    }}).catch(function () {{
      show("Could not reach the server.", false);
      buttons.forEach(function (b) {{ b.disabled = false; }});
    }});
  }}
  buttons[0].addEventListener("click", function () {{
    var code = document.getElementById("code").value.trim();
    if (!code) return show("Type the code shown in the add-on.", false);
    send("approve", {{ code: code }});
  }});
  buttons[1].addEventListener("click", function () {{ send("deny", {{}}); }});
  document.getElementById("code").addEventListener("keydown", function (e) {{
    if (e.key === "Enter") buttons[0].click();
  }});
}})();
</script>"""
    return _page(body)


# ---------------------------------------------------------------------------
# The pairing key: where the operator reads it
# ---------------------------------------------------------------------------

def announce_pairing_key() -> None:
    """Print the pairing key at startup. stdout only: it must not end up in the
    rotating log files."""
    if settings.PAIRING_PASSWORD:
        print("\n🔑 Add-on pairing: using PAIRING_PASSWORD from .env for approvals from other devices.\n", flush=True)
        return
    print(
        "\n🔑 Add-on pairing key: " + device_keys.get_pairing_key() + "\n"
        "   Needed only when approving an add-on from another device.\n"
        "   On this machine, the approval page works without it.\n",
        flush=True,
    )


@router.get("/api/admin/pairing-key", dependencies=[Depends(admin_auth.require_admin)])
async def admin_get_pairing_key():
    if settings.PAIRING_PASSWORD:
        # Chosen by the operator in .env; not ours to display.
        return {"source": "env", "key": None}
    return {"source": "generated", "key": device_keys.get_pairing_key()}


@router.post("/api/admin/pairing-key/regenerate", dependencies=[Depends(admin_auth.require_admin)])
async def admin_regenerate_pairing_key():
    if settings.PAIRING_PASSWORD:
        raise HTTPException(status_code=409, detail="PAIRING_PASSWORD is set in .env; remove it to use a generated key.")
    return {"source": "generated", "key": device_keys.regenerate_pairing_key()}


# ---------------------------------------------------------------------------
# Paired devices
# ---------------------------------------------------------------------------

def _device(request: Request) -> dict:
    device = getattr(request.state, "device", None)
    if not device:
        raise HTTPException(status_code=401, detail="A paired device key is required.")
    return device


@router.get("/api/devices")
async def list_devices(request: Request):
    device = _device(request)
    return {"current": device["id"], "devices": device_keys.list_for_users(device["user_ids"])}


@router.delete("/api/devices/{device_id}")
async def revoke_device(device_id: str, request: Request):
    device = _device(request)
    target = device["id"] if device_id == "current" else device_id
    # A device may only revoke devices that share a mailbox with it.
    if target not in {d["id"] for d in device_keys.list_for_users(device["user_ids"])}:
        raise HTTPException(status_code=404, detail="Device not found")
    device_keys.revoke(target)
    return {"revoked": target}
