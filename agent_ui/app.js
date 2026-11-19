// BACKEND_URL and OMB come from backend.js (loaded first): the server this UI ships
// with, or the user's own server if they chose one on the sign-in page.
if (typeof BACKEND_URL === "undefined") window.BACKEND_URL = "";

// OpenMailBot chat UI â talks to agent_backend/main.py (:9003) on this same origin:
// POST /chat, /chat/resume, /chat/reset, GET /health, /api/auth/me, /api/accounts,
// /api/email/original. Requires login (session cookie); unauthenticated visitors go
// to /login/.

const CHAT_ENDPOINT = BACKEND_URL + "/chat";
const RESUME_ENDPOINT = BACKEND_URL + "/chat/resume";
const RESET_ENDPOINT = BACKEND_URL + "/chat/reset";
const HEALTH_ENDPOINT = BACKEND_URL + "/health";
const STORAGE_KEY = "openmailbot_account_id";
const DELETE_ENDPOINT = BACKEND_URL + "/api/email/delete";
const PROVIDER_LABELS = { google: "Google", zoho: "Zoho", imap: "IMAP" };
const ALL_INBOXES = "all";

// Speech-to-text API mounted at /stt/transcribe on this same server (agent_backend/main.py).
const TRANSCRIBE_ENDPOINT = BACKEND_URL + "/stt/transcribe";
const TRANSCRIBE_LANGUAGE = "en";
const TRANSCRIBE_MODE = "mixed";

const SUGGESTIONS = [
  "Show my unread emails from today",
  "Draft a reply to the last email from my manager",
  "Search for emails from a contact",
  "Summarize my inbox from this week",
  "List my saved folders",
  "What labels are on my recent emails?",
];

const TOOL_LABELS = {
  send_email: "Send Email",
  draft_email: "Save Draft",
  forward_email: "Forward Email",
  delete_email: "Delete Emails",
  delete_email_by_attachment_size: "Delete Emails (by attachment size)",
};

const ARG_LABELS = {
  to: "To",
  cc: "Cc",
  bcc: "Bcc",
  subject: "Subject",
  content: "Content",
  folder: "Folder",
  from_email: "From",
  to_email: "To",
  start_date: "Start date",
  end_date: "End date",
  attachment_size_kb: "Attachment size (KB)",
  confirm_delete: "Confirm delete",
  message_id: "Message ID",
  comment: "Comment",
  draft_folder: "Draft folder",
  include_attachments: "Include original attachments",
  reply_to_message_id: "Reply to message ID",
  reply_to_folder: "Reply to folder",
};

const ATTACHABLE_TOOLS = new Set(["send_email", "draft_email", "forward_email"]);

const el = (id) => document.getElementById(id);

const sidebar = el("sidebar");
const sidebarOverlay = el("sidebarOverlay");
const menuBtn = el("menuBtn");
const closeSidebarBtn = el("closeSidebarBtn");
const clearBtn = el("clearBtn");

const mainRow = el("mainRow");
const chatWindow = el("chatWindow");
const emptyState = el("emptyState");
const messageList = el("messageList");
const emptyStateSuggestions = el("emptyStateSuggestions");

const emailPanel = el("emailPanel");
const emailPanelList = el("emailPanelList");
const emailPanelFrame = el("emailPanelFrame");
const emailPanelTitle = el("emailPanelTitle");
const emailPanelBackBtn = el("emailPanelBackBtn");
const emailPanelCloseBtn = el("emailPanelCloseBtn");

const chatForm = el("chatForm");
const chatInput = el("chatInput");
const sendBtn = el("sendBtn");
const micBtn = el("micBtn");
const voiceStatus = el("voiceStatus");
const accountListEl = el("accountList");
const activeAccountTitle = el("activeAccountTitle");
const activeAccountLabel = el("activeAccountLabel");
const scopeChip = el("scopeChip");
const scopeChipText = el("scopeChipText");

const statusDot = el("statusDot");

let messageCount = 0;
let isSending = false;
let awaitingApproval = false; // true while a human-in-the-loop decision is pending

// --- session + account list ----------------------------------------------
// The sidebar lists the user's mailboxes. Clicking one scopes the agent to
// that mailbox only (the server keeps a separate conversation per mailbox).

let accounts = [];
let selectedAccountId = null; // String(account.id) or ALL_INBOXES

function selectedAccount() {
  if (selectedAccountId === ALL_INBOXES && accounts.length > 1) {
    return { id: ALL_INBOXES, email: "All inboxes", provider: "all" };
  }
  return accounts.find((a) => String(a.id) === selectedAccountId) || null;
}

function accountIdForEntry(entry, fallbackAccountId) {
  // "all inboxes" chats tag each email with which mailbox it came from;
  // single-mailbox chats don't need this, fallbackAccountId already is it.
  if (entry && entry.account) {
    const match = accounts.find((a) => a.email === entry.account);
    if (match) return match.id;
  }
  return fallbackAccountId;
}

function updateActiveAccountLabel() {
  const acc = selectedAccount();
  if (!acc) {
    activeAccountTitle.textContent = "Inbox Assistant";
    activeAccountLabel.textContent = "Pick an account to start";
  } else if (acc.id === ALL_INBOXES) {
    activeAccountTitle.textContent = "All inboxes";
    activeAccountLabel.textContent = `Answering from ${accounts.length} accounts`;
  } else {
    activeAccountTitle.textContent = acc.email;
    activeAccountLabel.textContent = `Answering only from this ${PROVIDER_LABELS[acc.provider] || acc.provider} account`;
  }
}

function savedAccountId() {
  try {
    return localStorage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

function accountButton(id, title, subtitle, initial) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.dataset.accountId = id;
  btn.className = "account-item w-full flex items-center gap-2.5 rounded-lg px-2 py-2 text-left transition-colors";
  btn.innerHTML =
    `<span class="account-avatar h-7 w-7 shrink-0 rounded-md flex items-center justify-center text-[11px] font-semibold">${escapeHtml(initial)}</span>` +
    `<span class="min-w-0 flex-1"><span class="block text-[13px] truncate">${escapeHtml(title)}</span>` +
    `<span class="block text-[10px] text-neutral-500 truncate">${escapeHtml(subtitle)}</span></span>`;
  btn.addEventListener("click", () => {
    selectAccount(id);
    closeSidebar();
  });
  return btn;
}

function renderAccountList() {
  accountListEl.innerHTML = "";
  if (accounts.length > 1) {
    accountListEl.appendChild(accountButton(ALL_INBOXES, "All inboxes", `${accounts.length} accounts`, "∗"));
  }
  accounts.forEach((acc) => {
    accountListEl.appendChild(
      accountButton(String(acc.id), acc.email, PROVIDER_LABELS[acc.provider] || acc.provider, acc.email[0].toUpperCase())
    );
  });
  markActiveAccount();
}

function markActiveAccount() {
  accountListEl.querySelectorAll(".account-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.accountId === selectedAccountId);
    btn.setAttribute("aria-current", btn.dataset.accountId === selectedAccountId ? "true" : "false");
  });
}

function selectAccount(id) {
  if (id === selectedAccountId) return;
  selectedAccountId = id;
  try {
    localStorage.setItem(STORAGE_KEY, id);
  } catch {
    /* storage unavailable -- selection just won't be remembered */
  }
  markActiveAccount();
  updateActiveAccountLabel();
  // Each mailbox has its own conversation on the server; just clear what's
  // shown locally (New chat is what resets the server-side session).
  clearLocalChatUI();
}

async function loadSession() {
  const meRes = await OMB.fetch(BACKEND_URL + "/api/auth/me", { cache: "no-store", credentials: "include" });
  if (meRes.status === 401) {
    location.href = "/login/";
    return;
  }

  const accRes = await OMB.fetch(BACKEND_URL + "/api/accounts", { cache: "no-store", credentials: "include" });
  accounts = (await accRes.json()).accounts || [];
  if (!accounts.length) {
    location.href = "/accounts/";
    return;
  }

  const saved = savedAccountId();
  const savedIsValid =
    (saved === ALL_INBOXES && accounts.length > 1) || accounts.some((a) => String(a.id) === saved);
  selectedAccountId = savedIsValid ? saved : String(accounts[0].id);
  renderAccountList();
  updateActiveAccountLabel();
}

loadSession().catch(() => {
  accountListEl.innerHTML = '<p class="text-xs text-red-400 px-2 py-1.5">Could not load accounts</p>';
});

// --- connection status -----------------------------------------------------

async function checkHealth() {
  try {
    const res = await OMB.fetch(HEALTH_ENDPOINT, { cache: "no-store", credentials: "include" });
    if (!res.ok) throw new Error("bad status");
    statusDot.className = "h-2 w-2 rounded-full bg-emerald-500 shrink-0";
    statusDot.title = "Agent connected";
  } catch {
    statusDot.className = "h-2 w-2 rounded-full bg-red-500 shrink-0";
    statusDot.title = "Agent unreachable";
  }
}
checkHealth();
setInterval(checkHealth, 20000);

// --- sidebar (an overlay drawer, closed by default at every breakpoint) ----

function openSidebar() {
  sidebar.classList.remove("-translate-x-full");
  sidebarOverlay.classList.remove("hidden");
}
function closeSidebar() {
  sidebar.classList.add("-translate-x-full");
  sidebarOverlay.classList.add("hidden");
}
menuBtn.addEventListener("click", openSidebar);
closeSidebarBtn.addEventListener("click", closeSidebar);
sidebarOverlay.addEventListener("click", closeSidebar);

// --- suggestions -------------------------------------------------------

function makeChip(text, variant) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = text;
  if (variant === "sidebar") {
    btn.className =
      "suggestion-chip w-full text-left text-xs text-neutral-400 hover:text-orange-300 border border-transparent hover:border-orange-500/25 hover:bg-orange-500/5 rounded-lg px-2.5 py-2 leading-snug";
  } else {
    btn.className =
      "suggestion-chip text-left text-sm text-neutral-300 hover:text-orange-300 border border-orange-500/20 hover:border-orange-500/50 hover:bg-orange-500/5 rounded-xl px-3.5 py-3 leading-snug";
  }
  btn.addEventListener("click", () => {
    chatInput.value = text;
    chatInput.dispatchEvent(new Event("input"));
    chatInput.focus();
  });
  return btn;
}

SUGGESTIONS.forEach((s) => emptyStateSuggestions.appendChild(makeChip(s, "empty")));

// --- textarea auto-resize + enter-to-send -------------------------------

chatInput.addEventListener("input", () => {
  chatInput.style.height = "auto";
  chatInput.style.height = Math.min(chatInput.scrollHeight, 160) + "px";
});

chatInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    chatForm.requestSubmit();
  }
});

// --- minimal markdown rendering for AI replies -----------------------------

function escapeHtml(str) {
  return String(str == null ? "" : str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function renderMarkdownLite(raw) {
  let text = escapeHtml(raw);

  // fenced code blocks
  text = text.replace(/```([\s\S]*?)```/g, (_, code) => `<pre><code>${code.trim()}</code></pre>`);
  // inline code
  text = text.replace(/`([^`]+)`/g, "<code>$1</code>");
  // bold
  text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  // markdown links
  text = text.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  // bare urls
  text = text.replace(/(^|[\s(])(https?:\/\/[^\s<]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>');

  // paragraphs + bullet lists
  const blocks = text.split(/\n{2,}/).map((block) => {
    const lines = block.split("\n");
    const isList = lines.every((l) => /^\s*[-*]\s+/.test(l.trim()) || l.trim() === "");
    if (isList && lines.some((l) => l.trim() !== "")) {
      const items = lines
        .filter((l) => l.trim() !== "")
        .map((l) => `<li>${l.trim().replace(/^[-*]\s+/, "")}</li>`)
        .join("");
      return `<ul>${items}</ul>`;
    }
    if (block.trim().startsWith("<pre>")) return block;
    return `<p>${lines.join("<br>")}</p>`;
  });

  return blocks.join("");
}

// --- rendering -----------------------------------------------------------

function scrollToBottom() {
  chatWindow.scrollTop = chatWindow.scrollHeight;
}

function formatTime() {
  return new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function formatFileSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || "").split(",")[1] || "");
    reader.onerror = () => reject(reader.error || new Error("Failed to read file"));
    reader.readAsDataURL(file);
  });
}

function showMessages() {
  if (messageCount === 0) return;
  emptyState.classList.add("hidden");
  messageList.classList.remove("hidden");
}

function botAvatar() {
  const div = document.createElement("div");
  div.className =
    "h-8 w-8 shrink-0 rounded-lg bg-gradient-to-br from-orange-400 to-orange-600 flex items-center justify-center shadow shadow-orange-500/20";
  div.innerHTML =
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" class="h-4 w-4 text-black">' +
    '<path d="M3 6.5C3 5.67 3.67 5 4.5 5h15c.83 0 1.5.67 1.5 1.5v11c0 .83-.67 1.5-1.5 1.5h-15A1.5 1.5 0 0 1 3 17.5v-11Z" stroke="currentColor" stroke-width="1.6"/>' +
    '<path d="m4 6.5 8 6.5 8-6.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  return div;
}

function userAvatar() {
  const div = document.createElement("div");
  div.className =
    "h-8 w-8 shrink-0 rounded-lg bg-neutral-800 border border-orange-500/25 flex items-center justify-center text-[11px] font-semibold text-orange-300";
  const acc = selectedAccount();
  div.textContent = acc ? acc.email[0].toUpperCase() : "U";
  return div;
}

function copyButton(getText) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.title = "Copy";
  btn.className = "copy-btn text-neutral-500 hover:text-orange-400 p-1 shrink-0";
  btn.innerHTML =
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" class="h-3.5 w-3.5"><rect x="9" y="9" width="11" height="11" rx="2" stroke="currentColor" stroke-width="1.6"/><path d="M5 15V5a2 2 0 0 1 2-2h10" stroke="currentColor" stroke-width="1.6"/></svg>';
  btn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(getText());
      btn.innerHTML =
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" class="h-3.5 w-3.5"><path d="M5 12.5 10 17l9-10" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';
      setTimeout(() => {
        btn.innerHTML =
          '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" class="h-3.5 w-3.5"><rect x="9" y="9" width="11" height="11" rx="2" stroke="currentColor" stroke-width="1.6"/><path d="M5 15V5a2 2 0 0 1 2-2h10" stroke="currentColor" stroke-width="1.6"/></svg>';
      }, 1200);
    } catch {
      /* clipboard unavailable â ignore */
    }
  });
  return btn;
}

/** Appends a chat bubble. Returns the message's column div, so callers can
 * attach extra content below it (e.g. the "View N emails" chip). */
function appendMessage(role, text) {
  messageCount++;
  showMessages();

  const row = document.createElement("div");
  row.className =
    "msg-row msg-enter flex gap-3 " + (role === "user" ? "justify-end" : "justify-start");

  const col = document.createElement("div");
  col.className = "flex flex-col max-w-[78%] " + (role === "user" ? "items-end" : "items-start");

  const bubble = document.createElement("div");
  if (role === "user") {
    bubble.className = "bg-orange-500 text-black rounded-2xl rounded-br-sm px-4 py-2.5 text-sm whitespace-pre-wrap break-words";
    bubble.textContent = text;
  } else {
    bubble.className = "msg-body bg-neutral-900 border border-orange-500/20 text-neutral-100 rounded-2xl rounded-bl-sm px-4 py-2.5 text-sm break-words";
    bubble.innerHTML = renderMarkdownLite(text);
  }

  const meta = document.createElement("div");
  meta.className = "flex items-center gap-2 mt-1 px-1";
  const time = document.createElement("span");
  time.className = "text-[10px] text-neutral-600";
  time.textContent = formatTime();
  meta.appendChild(time);
  if (role === "ai") meta.appendChild(copyButton(() => text));

  col.appendChild(bubble);
  col.appendChild(meta);

  if (role === "user") {
    row.appendChild(col);
    row.appendChild(userAvatar());
  } else {
    row.appendChild(botAvatar());
    row.appendChild(col);
  }

  messageList.appendChild(row);
  scrollToBottom();
  return col;
}

function appendError(text) {
  messageCount++;
  showMessages();

  const row = document.createElement("div");
  row.className = "msg-enter flex gap-3 justify-start";

  const bubble = document.createElement("div");
  bubble.className =
    "max-w-[78%] bg-neutral-900 border border-red-500/40 text-red-400 rounded-2xl rounded-bl-sm px-4 py-2.5 text-sm whitespace-pre-wrap break-words";
  bubble.textContent = text;

  row.appendChild(botAvatar());
  row.appendChild(bubble);
  messageList.appendChild(row);
  scrollToBottom();
}

let typingRow = null;
function showTyping() {
  messageCount++; // reserve space so emptyState hides while we wait
  showMessages();

  typingRow = document.createElement("div");
  typingRow.className = "msg-enter flex gap-3 justify-start";

  const bubble = document.createElement("div");
  bubble.className = "bg-neutral-900 border border-orange-500/20 rounded-2xl rounded-bl-sm px-4 py-3 flex items-center gap-1";
  bubble.innerHTML =
    '<span class="typing-dot h-1.5 w-1.5 rounded-full bg-orange-400 inline-block"></span>' +
    '<span class="typing-dot h-1.5 w-1.5 rounded-full bg-orange-400 inline-block"></span>' +
    '<span class="typing-dot h-1.5 w-1.5 rounded-full bg-orange-400 inline-block"></span>';

  typingRow.appendChild(botAvatar());
  typingRow.appendChild(bubble);
  messageList.appendChild(typingRow);
  scrollToBottom();
}
function hideTyping() {
  if (typingRow) {
    typingRow.remove();
    typingRow = null;
    messageCount--;
  }
}

// ---------------------------------------------------------------------------
// Email panel â Claude.ai artifact-panel style: a 50/50 split on desktop (and
// a full-screen overlay on small screens), either listing get_email_imap's
// results as cards, or showing one opened email (an iframe over
// GET /api/email/original's sanitized HTML).
// ---------------------------------------------------------------------------

const emailPanelActions = el("emailPanelActions");

// Emails deleted this session, so a re-opened "View N emails" list skips them.
const deletedEmails = new Set();
let panelEmails = [];        // [{ entry, accountId }] currently listed in the panel
let openedEmail = null;      // { entry, accountId } shown in the iframe, if any
let scopedEmail = null;      // { entry, accountId } the next message is about

function emailKey(entry, accountId) {
  return `${accountId}|${entry.folder || "INBOX"}|${entry.id}`;
}

function closeEmailPanel() {
  mainRow.classList.remove("panel-open");
  openedEmail = null;
}

function updatePanelTitle() {
  const n = panelEmails.length;
  emailPanelTitle.textContent = n ? `${n} email${n === 1 ? "" : "s"}` : "No emails left";
}

function backToEmailList() {
  emailPanel.classList.remove("showing-frame");
  emailPanelBackBtn.classList.add("hidden");
  emailPanelActions.classList.add("hidden");
  emailPanelActions.classList.remove("flex");
  openedEmail = null;
  updatePanelTitle();
}

emailPanelCloseBtn.addEventListener("click", closeEmailPanel);
emailPanelBackBtn.addEventListener("click", backToEmailList);

// --- thread scoping: "Ask" pins one email to the next messages --------------

function setScope(entry, accountId) {
  scopedEmail = { entry, accountId };
  scopeChipText.textContent = `${entry.subject || "(No subject)"} — ${entry.from || ""}`;
  scopeChip.classList.remove("hidden");
  scopeChip.classList.add("flex");
  chatInput.focus();
}

function clearScope() {
  scopedEmail = null;
  scopeChip.classList.add("hidden");
  scopeChip.classList.remove("flex");
}

el("scopeChipClear").addEventListener("click", clearScope);

// --- per-email actions ---------------------------------------------------

function agentBusyMessage() {
  if (awaitingApproval) return "Respond to the approval request in the chat first.";
  if (isSending) return "Wait for the current reply to finish.";
  return null;
}

function emailRef(entry, accountId) {
  return {
    account_id: Number(accountIdForEntry(entry, accountId)),
    folder: entry.folder || "INBOX",
    message_id: String(entry.id != null ? entry.id : ""),
  };
}

function startEmailAction(action, entry, accountId) {
  const busy = agentBusyMessage();
  if (busy) {
    appendError(busy);
    return;
  }
  // Anything typed in the composer becomes instructions for the reply/draft.
  const instructions = chatInput.value.trim();
  chatInput.value = "";
  chatInput.style.height = "auto";
  const verb = action === "reply" ? "Reply to" : "Draft a reply to";
  const display = `${verb} “${entry.subject || "(No subject)"}”` + (instructions ? `\n${instructions}` : "");
  if (window.matchMedia("(max-width: 767px)").matches) closeEmailPanel();
  sendToAgent({ display, query: instructions, email: emailRef(entry, accountId), action });
}

async function deleteEmail(entry, accountId, btn) {
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Deleting…";
  try {
    const res = await OMB.fetch(DELETE_ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify(emailRef(entry, accountId)),
    });
    if (res.status === 401) {
      location.href = "/login/";
      return;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);

    const key = emailKey(entry, accountId);
    deletedEmails.add(key);
    panelEmails = panelEmails.filter((p) => emailKey(p.entry, p.accountId) !== key);
    emailPanelList.querySelector(`[data-email-key="${CSS.escape(key)}"]`)?.remove();
    if (openedEmail && emailKey(openedEmail.entry, openedEmail.accountId) === key) backToEmailList();
    if (scopedEmail && emailKey(scopedEmail.entry, scopedEmail.accountId) === key) clearScope();
    updatePanelTitle();

    const where = data.moved_to && data.moved_to !== "deleted" ? ` (moved to ${data.moved_to})` : "";
    appendNote(`🗑 Deleted “${entry.subject || "(No subject)"}”${where}`);
  } catch (err) {
    btn.disabled = false;
    btn.textContent = original;
    appendError(`Could not delete “${entry.subject || "(No subject)"}”: ${err.message}`);
  }
}

function actionButton(label, cls, onClick) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "email-action " + cls;
  b.textContent = label;
  b.addEventListener("click", (e) => {
    e.stopPropagation();
    onClick(b);
  });
  return b;
}

function emailActions(entry, accountId, { includeOpen }) {
  const frag = document.createDocumentFragment();
  if (includeOpen) {
    frag.appendChild(actionButton("Open", "", () => openEmailInPanel(entry, accountId)));
  }
  frag.appendChild(actionButton("Ask", "", () => setScope(entry, accountId)));
  frag.appendChild(actionButton("Reply", "primary", () => startEmailAction("reply", entry, accountId)));
  frag.appendChild(actionButton("Draft", "", () => startEmailAction("draft", entry, accountId)));
  frag.appendChild(actionButton("Delete", "danger", (b) => deleteEmail(entry, accountId, b)));
  return frag;
}

function labelChips(entry) {
  const labels = Array.isArray(entry.labels) ? entry.labels : [];
  if (!labels.length) return null;
  const wrap = document.createElement("div");
  wrap.className = "flex flex-wrap gap-1";
  labels.forEach((name) => {
    const chip = document.createElement("span");
    chip.className = "label-chip";
    chip.textContent = name;
    wrap.appendChild(chip);
  });
  return wrap;
}

function openEmailInPanel(entry, accountId) {
  const ref = emailRef(entry, accountId);
  const params = new URLSearchParams({
    account_id: String(ref.account_id),
    folder: ref.folder,
    message_id: ref.message_id,
  });

  openedEmail = { entry, accountId };
  emailPanelTitle.textContent = entry.subject || "(No subject)";
  emailPanelBackBtn.classList.remove("hidden");
  emailPanel.classList.add("showing-frame");
  emailPanelActions.innerHTML = "";
  const chips = labelChips(entry);
  if (chips) {
    chips.classList.add("flex-1", "min-w-0");
    emailPanelActions.appendChild(chips);
  } else {
    const spacer = document.createElement("div");
    spacer.className = "flex-1";
    emailPanelActions.appendChild(spacer);
  }
  emailPanelActions.appendChild(emailActions(entry, accountId, { includeOpen: false }));
  emailPanelActions.classList.remove("hidden");
  emailPanelActions.classList.add("flex");
  emailPanelFrame.srcdoc = '<div style="padding:2rem;font:14px sans-serif;color:#999">Loading…</div>';

  OMB.fetch(BACKEND_URL + `/api/email/original?${params.toString()}`, { credentials: "include" })
    .then((res) => {
      if (res.status === 401) {
        location.href = "/login/";
        return null;
      }
      if (!res.ok) throw new Error(`Request failed (${res.status})`);
      return res.text();
    })
    .then((html) => {
      if (html != null) emailPanelFrame.srcdoc = html;
    })
    .catch((err) => {
      emailPanelFrame.srcdoc =
        '<div style="padding:2rem;font:14px sans-serif;color:#b91c1c">Could not load this email: ' +
        escapeHtml(err.message) + "</div>";
    });
}

function buildEmailCard(entry, accountId) {
  const card = document.createElement("div");
  card.dataset.emailKey = emailKey(entry, accountId);
  card.className =
    "email-card rounded-xl border border-orange-500/10 bg-neutral-900/70 px-3.5 py-3 flex flex-col gap-1.5 cursor-pointer";
  card.addEventListener("click", () => openEmailInPanel(entry, accountId));

  const unread = !!entry.unread;
  const topRow = document.createElement("div");
  topRow.className = "flex items-start justify-between gap-3";
  topRow.innerHTML = `
    <div class="min-w-0 flex items-start gap-2">
      ${unread ? '<span class="mt-1.5 h-2 w-2 shrink-0 rounded-full bg-orange-400" title="Unread"></span>' : ""}
      <div class="min-w-0">
        <div class="text-sm ${unread ? "font-semibold text-neutral-50" : "font-medium text-neutral-200"} truncate">${escapeHtml(entry.subject || "(No subject)")}</div>
        <div class="text-xs text-neutral-500 truncate">${escapeHtml(entry.from || "-")}${entry.account ? ` · ${escapeHtml(entry.account)}` : ""}</div>
      </div>
    </div>
    <div class="text-[11px] text-neutral-500 shrink-0 whitespace-nowrap">${escapeHtml(shortDate(entry.date))}</div>
  `;
  card.appendChild(topRow);

  const chips = labelChips(entry);
  if (chips) card.appendChild(chips);

  const preview = entry.summary || entry.body;
  if (preview) {
    const summary = document.createElement("div");
    summary.className = "text-[13px] text-neutral-400 leading-5 line-clamp-2";
    summary.textContent = String(preview).replace(/\s+/g, " ").trim();
    card.appendChild(summary);
  }

  const actions = document.createElement("div");
  actions.className = "flex flex-wrap gap-1.5 pt-1";
  actions.appendChild(emailActions(entry, accountId, { includeOpen: false }));
  card.appendChild(actions);

  return card;
}

function shortDate(raw) {
  if (!raw) return "";
  const d = new Date(raw);
  if (isNaN(d)) return String(raw);
  const now = new Date();
  if (d.toDateString() === now.toDateString()) {
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }
  const sameYear = d.getFullYear() === now.getFullYear();
  return d.toLocaleDateString([], sameYear ? { month: "short", day: "numeric" } : { year: "numeric", month: "short", day: "numeric" });
}

function openEmailPanel(emails, accountId) {
  if (!emails || !emails.length) return;
  panelEmails = emails
    .map((entry) => ({ entry, accountId }))
    .filter((p) => !deletedEmails.has(emailKey(p.entry, p.accountId)));
  emailPanelList.innerHTML = "";
  panelEmails.forEach((p) => emailPanelList.appendChild(buildEmailCard(p.entry, p.accountId)));
  backToEmailList();
  mainRow.classList.add("panel-open");
}

function appendEmailChip(col, emails, accountId) {
  const chip = document.createElement("button");
  chip.type = "button";
  chip.className =
    "mt-1.5 self-start text-xs font-medium text-orange-400 hover:text-orange-300 inline-flex items-center gap-1 transition-colors";
  chip.textContent = `📧 View ${emails.length} email${emails.length === 1 ? "" : "s"}`;
  chip.addEventListener("click", () => openEmailPanel(emails, accountId));
  col.appendChild(chip);
}

function appendNote(text) {
  messageCount++;
  showMessages();
  const row = document.createElement("div");
  row.className = "msg-enter flex justify-center";
  const note = document.createElement("div");
  note.className = "text-[12px] text-neutral-400 bg-neutral-900 border border-neutral-800 rounded-full px-3 py-1";
  note.textContent = text;
  row.appendChild(note);
  messageList.appendChild(row);
  scrollToBottom();
}

// ---------------------------------------------------------------------------
// Human-in-the-loop approval cards â inline in the chat, unchanged in spirit
// from the reference implementation: approve / edit (inline form, with a
// file-attach control for send_email/draft_email) / reject.
// ---------------------------------------------------------------------------

function formatArgs(args) {
  return Object.entries(args).filter(([, v]) => v !== null && v !== undefined && v !== "");
}

function decisionBadge(decision) {
  const badge = document.createElement("div");
  if (decision.type === "approve") {
    badge.className = "text-xs font-medium text-emerald-400 flex items-center gap-1";
    badge.textContent = "â Approved";
  } else if (decision.type === "edit") {
    badge.className = "text-xs font-medium text-amber-400 flex items-center gap-1";
    badge.textContent = "â Approved with edits";
  } else {
    badge.className = "text-xs font-medium text-rose-400 flex items-center gap-1";
    badge.textContent = "â Rejected";
  }
  return badge;
}

function buildActionCard(action, onDecided) {
  const card = document.createElement("div");
  card.className = "approval-card";

  const title = document.createElement("div");
  title.className = "flex items-center gap-2";
  title.innerHTML =
    `<span class="approval-badge">Approval needed</span>` +
    `<span class="text-sm font-medium text-neutral-200">${escapeHtml(TOOL_LABELS[action.name] || action.name)}</span>`;
  card.appendChild(title);

  const descBox = document.createElement("div");
  descBox.className = "text-[13px] leading-5 text-neutral-400 whitespace-pre-wrap border-l-2 border-orange-500/15 pl-3";
  descBox.textContent = action.description || "";
  card.appendChild(descBox);

  const controls = document.createElement("div");
  controls.className = "flex flex-wrap gap-2 pt-1";
  card.appendChild(controls);

  const allowed = new Set(action.allowed_decisions || []);

  // --- Attachment upload (send_email / draft_email only) ---
  let attachmentsState = [];

  if (ATTACHABLE_TOOLS.has(action.name)) {
    const attachSection = document.createElement("div");
    attachSection.className = "flex flex-col gap-2";

    const attachList = document.createElement("div");
    attachList.className = "flex flex-wrap gap-1.5";
    attachSection.appendChild(attachList);

    function renderAttachList() {
      attachList.innerHTML = "";
      attachmentsState.forEach((att, idx) => {
        const chip = document.createElement("span");
        chip.className = "attachment-chip";
        chip.innerHTML =
          `<span>ð ${escapeHtml(att.filename)}</span>` +
          `<span class="text-neutral-500">${formatFileSize(att.size)}</span>`;

        const removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.className = "text-neutral-500 hover:text-rose-400 leading-none px-0.5";
        removeBtn.textContent = "â";
        removeBtn.addEventListener("click", () => {
          attachmentsState.splice(idx, 1);
          renderAttachList();
        });
        chip.appendChild(removeBtn);
        attachList.appendChild(chip);
      });
    }

    const fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.multiple = true;
    fileInput.className = "hidden";
    const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024; // 10 MB
    let attachErrTimer = null;

    function showAttachError(msg) {
      let errEl = attachSection.querySelector(".attach-error");
      if (!errEl) {
        errEl = document.createElement("p");
        errEl.className = "attach-error text-[11px] text-rose-400 mt-1";
        attachSection.insertBefore(errEl, attachList);
      }
      errEl.textContent = msg;
      clearTimeout(attachErrTimer);
      attachErrTimer = setTimeout(() => errEl.remove(), 4000);
    }

    fileInput.addEventListener("change", async () => {
      const files = Array.from(fileInput.files || []);
      const oversized = files.filter(f => f.size > MAX_ATTACHMENT_BYTES);
      if (oversized.length) {
        showAttachError(
          `File${oversized.length > 1 ? "s" : ""} too large (max 10 MB): ` +
          oversized.map(f => f.name).join(", ")
        );
        fileInput.value = "";
        return;
      }
      for (const file of files) {
        try {
          const content_base64 = await readFileAsBase64(file);
          attachmentsState.push({
            filename: file.name,
            content_type: file.type || "application/octet-stream",
            content_base64,
            size: file.size,
          });
        } catch (_) {
          // skip files that fail to read
        }
      }
      fileInput.value = "";
      renderAttachList();
    });

    const attachBtn = document.createElement("button");
    attachBtn.type = "button";
    attachBtn.className =
      "self-start text-xs font-medium px-3 py-1.5 rounded-lg border border-dashed border-orange-500/25 hover:bg-orange-500/5 text-neutral-300 transition-colors";
    attachBtn.textContent = "ð Add attachment";
    attachBtn.addEventListener("click", () => fileInput.click());

    attachSection.appendChild(attachBtn);
    attachSection.appendChild(fileInput);
    card.insertBefore(attachSection, controls);
  }

  function attachmentsPayload() {
    return attachmentsState.map(({ filename, content_type, content_base64 }) => ({
      filename,
      content_type,
      content_base64,
    }));
  }

  function finish(decision) {
    controls.innerHTML = "";
    editForm.classList.add("hidden");
    card.appendChild(decisionBadge(decision));
    onDecided(decision);
  }

  if (allowed.has("approve")) {
    const approveBtn = document.createElement("button");
    approveBtn.type = "button";
    approveBtn.className =
      "text-xs font-medium px-3 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white transition-colors";
    approveBtn.textContent = "Approve";
    approveBtn.addEventListener("click", () => {
      if (attachmentsState.length) {
        finish({
          type: "edit",
          edited_action: {
            name: action.name,
            args: { ...action.args, attachments: attachmentsPayload() },
          },
        });
      } else {
        finish({ type: "approve" });
      }
    });
    controls.appendChild(approveBtn);
  }

  // --- Edit form (built up-front, toggled visible) ---
  const editForm = document.createElement("div");
  editForm.className = "hidden flex-col gap-2 pt-1";
  const fieldInputs = {};

  if (allowed.has("edit")) {
    for (const [key, value] of formatArgs(action.args)) {
      const label = document.createElement("label");
      label.className = "flex flex-col gap-1 text-xs text-neutral-400";
      label.textContent = ARG_LABELS[key] || key;

      let input;
      if (key === "content" || String(value).length > 60) {
        input = document.createElement("textarea");
        input.rows = 4;
      } else {
        input = document.createElement("input");
        input.type = "text";
      }
      input.value = value;
      input.className =
        "bg-neutral-950 border border-orange-500/15 rounded-lg px-2.5 py-1.5 text-[13px] text-neutral-100 outline-none focus:border-orange-400/50";
      label.appendChild(input);
      editForm.appendChild(label);
      fieldInputs[key] = input;
    }

    const editActions = document.createElement("div");
    editActions.className = "flex gap-2 pt-1";

    const confirmEditBtn = document.createElement("button");
    confirmEditBtn.type = "button";
    confirmEditBtn.className =
      "text-xs font-medium px-3 py-1.5 rounded-lg bg-amber-600 hover:bg-amber-500 text-white transition-colors";
    confirmEditBtn.textContent = "Confirm edit";
    confirmEditBtn.addEventListener("click", () => {
      const editedArgs = { ...action.args };
      for (const [key, input] of Object.entries(fieldInputs)) {
        editedArgs[key] = input.value;
      }
      if (attachmentsState.length) {
        editedArgs.attachments = attachmentsPayload();
      }
      finish({
        type: "edit",
        edited_action: { name: action.name, args: editedArgs },
      });
    });

    const cancelEditBtn = document.createElement("button");
    cancelEditBtn.type = "button";
    cancelEditBtn.className =
      "text-xs font-medium px-3 py-1.5 rounded-lg border border-orange-500/15 hover:bg-orange-500/5 text-neutral-300 transition-colors";
    cancelEditBtn.textContent = "Cancel";
    cancelEditBtn.addEventListener("click", () => {
      editForm.classList.add("hidden");
      editForm.classList.remove("flex");
      controls.classList.remove("hidden");
    });

    editActions.appendChild(confirmEditBtn);
    editActions.appendChild(cancelEditBtn);
    editForm.appendChild(editActions);
    card.appendChild(editForm);

    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className =
      "text-xs font-medium px-3 py-1.5 rounded-lg border border-orange-500/15 hover:bg-orange-500/5 text-neutral-300 transition-colors";
    editBtn.textContent = "Edit";
    editBtn.addEventListener("click", () => {
      controls.classList.add("hidden");
      editForm.classList.remove("hidden");
      editForm.classList.add("flex");
    });
    controls.appendChild(editBtn);
  }

  if (allowed.has("reject")) {
    const rejectBtn = document.createElement("button");
    rejectBtn.type = "button";
    rejectBtn.className =
      "text-xs font-medium px-3 py-1.5 rounded-lg bg-rose-700 hover:bg-rose-600 text-white transition-colors";
    rejectBtn.textContent = "Reject";
    rejectBtn.addEventListener("click", () => finish({ type: "reject" }));
    controls.appendChild(rejectBtn);
  }

  return card;
}

function updateSendState() {
  const hasText = chatInput.value.trim().length > 0;
  sendBtn.disabled = !hasText || isSending || awaitingApproval;
  chatInput.disabled = awaitingApproval;
  chatInput.placeholder = awaitingApproval
    ? "Respond to the approval request above before continuing..."
    : "Message OpenMailBot...";
}

function appendInterruptCards(actions, accountId) {
  messageCount++;
  showMessages();

  const row = document.createElement("div");
  row.className = "flex gap-3 msg-enter justify-start";

  const col = document.createElement("div");
  col.className = "flex flex-col gap-3 max-w-[85%] w-full";

  row.appendChild(botAvatar());
  row.appendChild(col);
  messageList.appendChild(row);
  scrollToBottom();

  awaitingApproval = true;
  updateSendState();

  const decisions = new Array(actions.length).fill(null);
  let submitted = false;

  actions.forEach((action, i) => {
    const card = buildActionCard(action, (decision) => {
      decisions[i] = decision;
      scrollToBottom();
      if (!submitted && decisions.every((d) => d !== null)) {
        submitted = true;
        submitDecisions(decisions, accountId);
      }
    });
    col.appendChild(card);
  });
}

async function submitDecisions(decisions, accountId) {
  showTyping();

  try {
    const res = await OMB.fetch(RESUME_ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify({ account_id: accountId, decisions }),
    });

    if (res.status === 401) {
      hideTyping();
      location.href = "/login/";
      return;
    }

    const data = await res.json().catch(() => ({}));
    hideTyping();

    if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);

    awaitingApproval = false;
    updateSendState();
    handleAgentResponse(data, accountId);
  } catch (err) {
    hideTyping();
    awaitingApproval = false;
    updateSendState();
    appendError("Error resuming after approval: " + err.message);
  }
}

function handleAgentResponse(data, accountId) {
  if (data.type === "interrupt" && data.interrupt && data.interrupt.actions) {
    appendInterruptCards(data.interrupt.actions, accountId);
    return;
  }

  const col = appendMessage("ai", data.response || "(empty response)");
  if (data.emails && data.emails.length) {
    appendEmailChip(col, data.emails, accountId);
    openEmailPanel(data.emails, accountId);
  }
}

// --- voice input (mic -> transcribe API -> chat input) ---------------------

let mediaRecorder = null;
let audioChunks = [];
let mediaStream = null;
let isRecording = false;

function setVoiceStatus(text, cls = "") {
  if (!text) {
    voiceStatus.classList.add("hidden");
    voiceStatus.textContent = "";
    voiceStatus.className = "max-w-3xl mx-auto text-[11px] mt-2 px-1 hidden";
    return;
  }
  voiceStatus.classList.remove("hidden");
  voiceStatus.textContent = text;
  voiceStatus.className = "max-w-3xl mx-auto text-[11px] mt-2 px-1 " + cls;
}

function pickRecorderMimeType() {
  const candidates = ["audio/webm", "audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4"];
  return candidates.find((type) => window.MediaRecorder && MediaRecorder.isTypeSupported(type)) || "";
}

async function startRecording() {
  if (isRecording) return;

  // getUserMedia/MediaRecorder only exist in a secure context (https:// or http://localhost).
  if (!window.isSecureContext) {
    setVoiceStatus("â Voice input needs HTTPS (or http://localhost). Open the app via https:// or localhost.", "err");
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
    setVoiceStatus("â Voice input isn't supported in this browser.", "err");
    return;
  }

  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch {
    setVoiceStatus("â Mic blocked or not found. Allow microphone permission (needs https or localhost).", "err");
    return;
  }

  const mimeType = pickRecorderMimeType();
  mediaRecorder = mimeType ? new MediaRecorder(mediaStream, { mimeType }) : new MediaRecorder(mediaStream);
  audioChunks = [];

  mediaRecorder.ondataavailable = (e) => {
    if (e.data && e.data.size > 0) audioChunks.push(e.data);
  };
  mediaRecorder.onstop = async () => {
    mediaStream.getTracks().forEach((t) => t.stop());
    mediaStream = null;
    const blob = new Blob(audioChunks, { type: mediaRecorder.mimeType || "audio/webm" });
    audioChunks = [];
    await sendAudioForTranscription(blob);
  };

  mediaRecorder.start();
  isRecording = true;
  micBtn.classList.add("recording");
  setVoiceStatus("ð´ Listening... click the mic again to stop", "rec");
}

function stopRecording() {
  if (!isRecording || !mediaRecorder) return;
  isRecording = false;
  micBtn.classList.remove("recording");
  setVoiceStatus("â³ Transcribing...", "busy");
  mediaRecorder.stop();
}

async function sendAudioForTranscription(blob) {
  micBtn.disabled = true;

  const fd = new FormData();
  fd.append("file", blob, "speech.webm");
  fd.append("language", TRANSCRIBE_LANGUAGE);
  fd.append("mode", TRANSCRIBE_MODE);

  try {
    const res = await OMB.fetch(TRANSCRIBE_ENDPOINT, { method: "POST", credentials: "include", body: fd });
    const data = await res.json().catch(() => ({}));

    if (!res.ok) throw new Error(data.detail || res.statusText);

    const text = (data.text || "").trim();
    if (!text) {
      setVoiceStatus("â ï¸ No speech detected. Try again, speak closer to the mic.", "err");
      return;
    }

    chatInput.value = (chatInput.value + " " + text).trim();
    chatInput.dispatchEvent(new Event("input"));
    setVoiceStatus("â Transcribed â edit the text or press Send.", "ok");
    chatInput.focus();
  } catch (err) {
    const unreachable = err instanceof TypeError;
    setVoiceStatus(
      unreachable
        ? `â Cannot reach the transcription API at ${TRANSCRIBE_ENDPOINT}. Is the server running?`
        : "â Transcription failed: " + err.message,
      "err"
    );
  } finally {
    micBtn.disabled = false;
  }
}

micBtn.addEventListener("click", () => {
  if (!isRecording) startRecording();
  else stopRecording();
});

// --- clear / new chat --------------------------------------------------

function clearLocalChatUI() {
  awaitingApproval = false;
  clearScope();
  messageList.innerHTML = "";
  messageCount = 0;
  emptyState.classList.remove("hidden");
  messageList.classList.add("hidden");
  closeEmailPanel();
  chatInput.value = "";
  chatInput.style.height = "auto";
  updateSendState();
}

async function resetConversation() {
  const account = selectedAccount();
  if (account) {
    try {
      await OMB.fetch(RESET_ENDPOINT, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ account_id: account.id }),
      });
    } catch {
      /* best-effort -- still clear the local UI below */
    }
  }
  clearLocalChatUI();
  chatInput.focus();
}
clearBtn.addEventListener("click", resetConversation);

// --- submit handling ---------------------------------------------------

/** One agent turn. `email` + `action` scope it to one email (reply / draft / ask). */
async function sendToAgent({ display, query, email = null, action = null }) {
  const account = selectedAccount();
  if (!account) {
    appendError("Pick an account in the sidebar before chatting.");
    openSidebar();
    return;
  }

  appendMessage("user", display);
  isSending = true;
  updateSendState();
  showTyping();

  const body = {
    account_id: account.id,
    query: query || "",
    client_timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    client_time: new Date().toString(),
  };
  if (email) {
    body.email = email;
    body.action = action || "ask";
  }

  try {
    const res = await OMB.fetch(CHAT_ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    hideTyping();

    if (res.status === 401) {
      location.href = "/login/";
      return;
    }
    if (!res.ok) {
      appendError(data.detail || `Request failed (${res.status})`);
    } else {
      handleAgentResponse(data, account.id);
    }
  } catch (err) {
    hideTyping();
    appendError("Could not reach OpenMailBot: " + err.message);
  } finally {
    isSending = false;
    updateSendState();
    chatInput.focus();
  }
}

chatForm.addEventListener("submit", (e) => {
  e.preventDefault();
  if (awaitingApproval || isSending) return;
  const query = chatInput.value.trim();
  if (!query) return;

  chatInput.value = "";
  chatInput.style.height = "auto";

  if (scopedEmail) {
    const { entry, accountId } = scopedEmail;
    sendToAgent({ display: query, query, email: emailRef(entry, accountId), action: "ask" });
  } else {
    sendToAgent({ display: query, query });
  }
});
