// OpenMailBot "Add accounts" page â talks to agent_backend/main.py:
//   GET /api/accounts, POST /api/accounts/imap, DELETE /api/accounts/{id}
//   GET /api/preferences, PUT /api/preferences
// Google / Zoho buttons are plain links to /auth/google and /auth/zoho; the
// OAuth callbacks redirect back here with ?connected=... or ?error=...

const el = (id) => document.getElementById(id);

const PROVIDER_LABELS = { google: "Google", zoho: "Zoho", imap: "IMAP" };
const PROVIDER_BADGES = {
  google: "bg-blue-500/10 text-blue-300 border-blue-500/30",
  zoho: "bg-emerald-500/10 text-emerald-300 border-emerald-500/30",
  imap: "bg-orange-500/10 text-orange-300 border-orange-500/30",
};

const flash = el("flash");
const accountList = el("accountList");
const emptyAccounts = el("emptyAccounts");
const toChat = el("toChat");
const imapForm = el("imapForm");
const imapError = el("imapError");
const imapSubmit = el("imapSubmit");

function showFlash(text, ok) {
  flash.textContent = text;
  flash.className =
    "text-sm rounded-xl px-4 py-3 border " +
    (ok ? "bg-emerald-500/10 border-emerald-500/30 text-emerald-300" : "bg-red-500/10 border-red-500/30 text-red-400");
}

async function api(path, options = {}) {
  const res = await OMB.fetch(path, { cache: "no-store", ...options });
  if (res.status === 401) {
    location.href = "/login/";
    throw new Error("Not logged in");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
  return data;
}

// --- connected accounts list ----------------------------------------------

function renderAccounts(accounts) {
  accountList.innerHTML = "";
  emptyAccounts.classList.toggle("hidden", accounts.length > 0);
  toChat.classList.toggle("hidden", accounts.length === 0);

  accounts.forEach((acc) => {
    const row = document.createElement("div");
    row.className = "flex items-center gap-3 rounded-xl border border-neutral-800 bg-neutral-900 px-4 py-3";

    const badge = document.createElement("span");
    badge.className = "shrink-0 text-[11px] font-medium border rounded-md px-2 py-0.5 " + PROVIDER_BADGES[acc.provider];
    badge.textContent = PROVIDER_LABELS[acc.provider] || acc.provider;

    const info = document.createElement("div");
    info.className = "flex-1 min-w-0";
    const email = document.createElement("p");
    email.className = "text-sm text-neutral-100 truncate";
    email.textContent = acc.email;
    const where = document.createElement("p");
    where.className = "text-[11px] text-neutral-600 truncate";
    where.textContent = acc.storage_db ? `${acc.credential_type} Â· ${acc.storage_db} âº ${acc.storage_table}` : "";
    where.title = where.textContent;
    info.append(email, where);

    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "shrink-0 text-xs text-neutral-500 hover:text-red-400 rounded-lg px-2 py-1 transition-colors";
    remove.textContent = "Remove";
    remove.addEventListener("click", async () => {
      if (!confirm(`Remove ${acc.email} from your accounts?`)) return;
      try {
        await api(`/api/accounts/${acc.id}`, { method: "DELETE" });
        loadAccounts();
      } catch (err) {
        showFlash(err.message, false);
      }
    });

    row.append(badge, info, remove);
    accountList.appendChild(row);
  });
}

async function loadAccounts() {
  try {
    const data = await api("/api/accounts");
    renderAccounts(data.accounts || []);
  } catch (err) {
    if (err.message !== "Not logged in") showFlash(err.message, false);
  }
}

// --- IMAP form ------------------------------------------------------------

el("imapToggle").addEventListener("click", () => {
  const open = imapForm.classList.toggle("hidden") === false;
  el("imapChevron").style.transform = open ? "rotate(180deg)" : "";
  if (open) el("imapEmail").focus();
});

function showImapError(msg) {
  imapError.textContent = msg;
  imapError.classList.toggle("hidden", !msg);
}

imapForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = {
    email: el("imapEmail").value.trim(),
    app_password: el("imapPassword").value,
    imap_host: el("imapHost").value.trim() || "imap.gmail.com",
    imap_port: parseInt(el("imapPort").value, 10) || 993,
  };
  if (!body.email || !body.app_password) return showImapError("Enter your email and app password.");

  showImapError("");
  imapSubmit.disabled = true;
  imapSubmit.textContent = "Testing loginâ¦";

  try {
    const data = await api("/api/accounts/imap", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    imapForm.reset();
    el("imapHost").value = "imap.gmail.com";
    el("imapPort").value = "993";
    showFlash(`Connected ${data.account.email} via IMAP.`, true);
    loadAccounts();
  } catch (err) {
    showImapError(err.message);
  } finally {
    imapSubmit.disabled = false;
    imapSubmit.textContent = "Connect account";
  }
});

// --- tab switching ----------------------------------------------------------

const TAB_ACTIVE_CLS   = ["bg-neutral-950", "text-orange-300", "shadow-sm"];
const TAB_INACTIVE_CLS = ["text-neutral-500", "hover:text-neutral-300"];

function switchTab(name) {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    const active = btn.dataset.tab === name;
    btn.classList.remove(...TAB_ACTIVE_CLS, ...TAB_INACTIVE_CLS);
    btn.classList.add(...(active ? TAB_ACTIVE_CLS : TAB_INACTIVE_CLS));
  });
  el("panelAccounts").classList.toggle("hidden", name !== "accounts");
  el("panelPrefs").classList.toggle("hidden", name !== "prefs");
}

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

// --- preferences -----------------------------------------------------------

let _importedEmails = [];

function renderImportedChips() {
  const list = el("importedEmailList");
  list.innerHTML = "";
  _importedEmails.forEach((email) => {
    const chip = document.createElement("span");
    chip.className = "inline-flex items-center gap-1.5 bg-neutral-800 border border-neutral-700 text-neutral-300 text-xs rounded-lg px-2.5 py-1";
    chip.innerHTML = `${email}<button type="button" class="text-neutral-500 hover:text-red-400 leading-none" data-email="${email}">Ã</button>`;
    chip.querySelector("button").addEventListener("click", () => {
      _importedEmails = _importedEmails.filter((e) => e !== email);
      renderImportedChips();
    });
    list.appendChild(chip);
  });
}

function isValidEmail(v) {
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(v.trim());
}

el("addImportedEmail").addEventListener("click", () => {
  const input = el("importedEmailInput");
  const val = input.value.trim().toLowerCase();
  const errEl = el("importedEmailError");
  if (!val) return;
  if (!isValidEmail(val)) {
    errEl.textContent = "Enter a valid email address.";
    errEl.classList.remove("hidden");
    return;
  }
  if (_importedEmails.includes(val)) {
    errEl.textContent = "Already in the list.";
    errEl.classList.remove("hidden");
    return;
  }
  errEl.classList.add("hidden");
  _importedEmails.push(val);
  renderImportedChips();
  input.value = "";
  input.focus();
});

el("importedEmailInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); el("addImportedEmail").click(); }
});

async function loadPreferences() {
  try {
    const prefs = await api("/api/preferences");
    el("prefName").value = prefs.display_name || "";
    el("prefSpecial").value = prefs.special_requests || "";
    el("prefSignature").value = prefs.signature || "";
    _importedEmails = Array.isArray(prefs.imported_emails) ? prefs.imported_emails : [];
    renderImportedChips();
  } catch (err) {
    if (err.message !== "Not logged in") console.warn("Could not load preferences:", err.message);
  }
}

el("prefsForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = el("prefsError");
  errEl.classList.add("hidden");
  const btn = el("prefsSubmit");
  btn.disabled = true;
  btn.textContent = "Savingâ¦";
  try {
    await api("/api/preferences", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        display_name: el("prefName").value.trim(),
        special_requests: el("prefSpecial").value.trim(),
        imported_emails: _importedEmails,
        signature: el("prefSignature").value.trim(),
      }),
    });
    showFlash("Preferences saved.", true);
    switchTab("accounts");
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  } finally {
    btn.disabled = false;
    btn.textContent = "Save preferences";
  }
});

// --- Google / Zoho connect --------------------------------------------------
// These are page navigations to the server (it runs the OAuth redirect), so
// they must go to the chosen server, not to whichever site serves this page.

document.querySelectorAll('a[href^="/auth/"]').forEach((link) => {
  link.addEventListener("click", async (e) => {
    e.preventDefault();
    try {
      location.href = await OMB.navigationUrl(link.getAttribute("href"));
    } catch {
      location.href = "/login/";
    }
  });
});

// --- header ----------------------------------------------------------------

el("logoutBtn").addEventListener("click", async () => {
  await OMB.signOut();
  location.href = "/login/";
});

// --- boot -------------------------------------------------------------------

(async () => {
  const params = new URLSearchParams(location.search);
  if (params.get("connected")) {
    showFlash(`Connected ${params.get("email")} via ${PROVIDER_LABELS[params.get("connected")] || params.get("connected")}.`, true);
  } else if (params.get("error")) {
    showFlash(params.get("error"), false);
  }
  if (params.get("tab") === "prefs") switchTab("prefs");
  if (params.toString()) history.replaceState(null, "", location.pathname);

  try {
    const me = await api("/api/auth/me");
    el("usernameLabel").textContent = me.user.username;
    loadAccounts();
    loadPreferences();
    switchTab("accounts");
  } catch {
    /* api() already redirected to /login/ */
  }
})();
