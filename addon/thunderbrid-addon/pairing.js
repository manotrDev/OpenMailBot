// Pairs this Thunderbird with an OpenMailBot server (backend/pairing.py).
//
// Runs in the background page, not the popup: the popup closes as soon as the
// approval page takes focus, and the pairing has to outlive it.
//
//   1. make a random verifier, keep it in memory, send only its SHA-256
//   2. show the user the 6-character code the server returns
//   3. open the server's approval page, where they type that code
//   4. poll until approved, then store the key (auth_fetch.js sends it from then on)
//
// The key is never displayed and never typed.

const PAIRING_STATE_STORAGE = "pairing_state";   // what the popup renders
const DISCONNECTED_STORAGE = "device_disconnected";   // { base, at }: set by Disconnect, cleared by a new pairing
const PAIRING_POLL_MS = 2000;
const PAIRING_NOTIFICATION_ID = "omb-pairing";

let _pairingRun = 0;   // bumping this stops an in-flight poll loop

function _base64Url(bytes) {
  let s = "";
  bytes.forEach((b) => { s += String.fromCharCode(b); });
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function _sha256Hex(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

function _formatCode(code) {
  return code.length === 6 ? code.slice(0, 3) + " " + code.slice(3) : code;
}

async function _deviceName() {
  const names = { mac: "macOS", win: "Windows", linux: "Linux" };
  try {
    const info = await browser.runtime.getPlatformInfo();
    return "Thunderbird on " + (names[info.os] || info.os);
  } catch {
    return "Thunderbird";
  }
}

// Every address this add-on may send as user_id. The key is only valid for the
// mailboxes approved at pairing, so this must cover all of them.
async function _allMailboxAddresses() {
  const found = new Set();
  const accounts = await browser.accounts.list();
  for (const account of accounts) {
    if (account.type === "none") continue;            // "Local Folders"
    for (const identity of account.identities || []) {
      if (identity.email) found.add(identity.email.trim().toLowerCase());
    }
    try {
      const primary = await getAccountEmail(account.id);   // background.js: the id it actually sends
      if (primary) found.add(String(primary).trim().toLowerCase());
    } catch { /* identities above are enough */ }
  }
  return Array.from(found);
}

async function _setPairingState(state) {
  await browser.storage.local.set({ [PAIRING_STATE_STORAGE]: state });
}

function _notify(title, message) {
  browser.notifications
    .create(PAIRING_NOTIFICATION_ID, { type: "basic", iconUrl: "icons/icon.svg", title, message })
    .catch(() => {});
}

async function _openApprovalPage(url) {
  try {
    await browser.windows.openDefaultBrowser(url);   // the user's real browser
  } catch {
    await browser.tabs.create({ url });              // fall back to a Thunderbird tab
  }
}

async function _pollForKey(run, base, pairId, verifier, expiresAt, mailboxes) {
  while (run === _pairingRun && Date.now() < expiresAt) {
    await new Promise((resolve) => setTimeout(resolve, PAIRING_POLL_MS));
    if (run !== _pairingRun) return;

    let res, data;
    try {
      res = await fetch(`${base}/api/pair/${encodeURIComponent(pairId)}/claim`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ verifier }),
      });
      data = await res.json().catch(() => ({}));
    } catch {
      continue;   // server briefly unreachable; keep waiting until the pairing expires
    }
    if (run !== _pairingRun) return;

    if (res.status === 404) break;   // expired or cancelled on the server
    if (!res.ok) {
      await _setPairingState({ status: "failed", baseUrl: base, message: data.detail || `Server returned HTTP ${res.status}` });
      return;
    }
    if (data.status === "approved" && data.key) {
      await OMBDeviceKeys.set(base, data.key);
      await browser.storage.local.remove(DISCONNECTED_STORAGE);
      await _setPairingState({ status: "paired", baseUrl: base, mailboxes: data.user_ids || mailboxes, pairedAt: Date.now() });
      _notify("OpenMailBot connected", "This Thunderbird is now paired with your server.");
      return;
    }
    if (data.status === "denied") {
      await _setPairingState({ status: "denied", baseUrl: base });
      return;
    }
  }
  if (run === _pairingRun) await _setPairingState({ status: "expired", baseUrl: base });
}

// Popup -> background: start pairing with the server at baseUrl.
async function handleStartPairing({ baseUrl }) {
  const base = OMBDeviceKeys.normalizeBase(baseUrl);
  if (!base) return { success: false, message: "No server address" };

  if (await OMBDeviceKeys.has(base)) {
    return { success: true, alreadyPaired: true };
  }

  const mailboxes = await _allMailboxAddresses();
  if (!mailboxes.length) {
    return { success: false, message: "No mail account found in Thunderbird to pair." };
  }

  const verifier = _base64Url(crypto.getRandomValues(new Uint8Array(32)));
  let res, data;
  try {
    res = await fetch(`${base}/api/pair/start`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        user_ids: mailboxes,
        device_name: await _deviceName(),
        challenge: await _sha256Hex(verifier),
      }),
    });
    data = await res.json().catch(() => ({}));
  } catch (e) {
    return { success: false, message: "Could not reach the server to start pairing." };
  }

  if (res.status === 404 || res.status === 405) {
    // An older server without pairing: it does not check keys either.
    return { success: true, unsupported: true };
  }
  if (!res.ok || !data.pair_id) {
    return { success: false, message: (typeof data.detail === "string" && data.detail) || `Server returned HTTP ${res.status}` };
  }

  const run = ++_pairingRun;
  const expiresAt = Date.now() + (data.expires_in || 600) * 1000;
  const approveUrl = base + data.approve_path;
  const code = _formatCode(data.code);

  await _setPairingState({ status: "pending", baseUrl: base, code, approveUrl, expiresAt, mailboxes });
  _notify("OpenMailBot pairing code: " + code, "Type this code on the page that just opened to connect Thunderbird.");
  await _openApprovalPage(approveUrl);
  _pollForKey(run, base, data.pair_id, verifier, expiresAt, mailboxes);   // not awaited

  return { success: true, code, approveUrl, expiresAt };
}

// Popup -> background: what to show for this server right now.
async function handleGetPairingState({ baseUrl } = {}) {
  const stored = (await browser.storage.local.get([PAIRING_STATE_STORAGE, "device_key_problem"])) || {};
  let state = stored[PAIRING_STATE_STORAGE] || { status: "none" };
  const base = OMBDeviceKeys.normalizeBase(baseUrl || state.baseUrl || "");

  if (state.status === "pending" && Date.now() > state.expiresAt) {
    state = { status: "expired", baseUrl: state.baseUrl };
    await _setPairingState(state);
  }
  const paired = base ? await OMBDeviceKeys.has(base) : false;
  const problem = stored.device_key_problem;
  return {
    success: true,
    state: !base || state.baseUrl === base ? state : { status: "none" },
    paired,
    needsReconnect: !!(paired && problem && problem.base === base),
  };
}

async function handleCancelPairing() {
  _pairingRun++;
  await browser.storage.local.remove(PAIRING_STATE_STORAGE);
  return { success: true };
}

// Forget this device on the server and locally. The local key is always
// cleared. serverRevoked tells the popup whether the server confirmed it
// (2xx, or 401/404 meaning it no longer knows this device); false means the
// server may still list this device and it has to be removed from the server side.
async function handleDisconnectDevice({ baseUrl } = {}) {
  const base = OMBDeviceKeys.normalizeBase(baseUrl);
  let wasPaired = false;
  let serverRevoked = null;   // null: nothing to revoke
  let reason = "";

  if (base && (await OMBDeviceKeys.has(base))) {
    wasPaired = true;
    try {
      const status = await OMBDeviceKeys.revokeCurrent(base);
      serverRevoked = (status >= 200 && status < 300) || status === 401 || status === 404;
      if (!serverRevoked) reason = `Server returned HTTP ${status}`;
    } catch (e) {
      serverRevoked = false;
      reason = "Could not reach the server";
    }
    await OMBDeviceKeys.remove(base);
  }
  _pairingRun++;   // also stops an in-flight pairing poll
  await browser.storage.local.remove([PAIRING_STATE_STORAGE, "device_key_problem"]);
  // Background work (background.js) idles until the user connects again.
  if (wasPaired) await browser.storage.local.set({ [DISCONNECTED_STORAGE]: { base, at: Date.now() } });
  return { success: true, wasPaired, serverRevoked, reason };
}

// A pairing cannot survive a restart (the verifier lived in memory only).
browser.storage.local.get(PAIRING_STATE_STORAGE).then((r) => {
  const state = r[PAIRING_STATE_STORAGE];
  if (state && state.status === "pending") browser.storage.local.remove(PAIRING_STATE_STORAGE);
});

// Tell the user once when the server stops accepting this device's key.
browser.storage.onChanged.addListener((changes, area) => {
  const change = area === "local" && changes.device_key_problem;
  if (change && change.newValue && !change.oldValue) {
    _notify("OpenMailBot needs reconnecting", "Your server no longer recognises this Thunderbird. Open OpenMailBot and press Connect.");
  }
});
