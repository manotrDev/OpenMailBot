// OpenMailBot login — POST /api/auth/login or /api/auth/register (agent_backend/main.py).
// On success the server sets a session cookie (and, for a user's own server,
// returns a token that backend.js keeps); we then go to the chat, or to
// /accounts/ if this user hasn't connected a mailbox yet.

const el = (id) => document.getElementById(id);

const form = el("authForm");
const usernameInput = el("username");
const passwordInput = el("password");
const confirmInput = el("confirm");
const confirmWrap = el("confirmWrap");
const submitBtn = el("submitBtn");
const formError = el("formError");
const subtitle = el("subtitle");
const tabs = document.querySelectorAll(".mode-tab");

let mode = "login";

function setMode(next) {
  mode = next;
  tabs.forEach((t) => {
    const active = t.dataset.mode === mode;
    t.className =
      "mode-tab rounded-lg py-2 font-medium transition-colors " +
      (active ? "bg-orange-500 text-black" : "text-neutral-400 hover:text-orange-300");
  });
  const isRegister = mode === "register";
  confirmWrap.classList.toggle("hidden", !isRegister);
  passwordInput.autocomplete = isRegister ? "new-password" : "current-password";
  submitBtn.textContent = isRegister ? "Create account" : "Sign in";
  subtitle.textContent = isRegister ? "Create your OpenMailBot account" : "Sign in to your inbox assistant";
  showError("");
}

function showError(msg) {
  formError.textContent = msg;
  formError.classList.toggle("hidden", !msg);
}

async function goToApp() {
  try {
    const res = await OMB.fetch("/api/accounts", { cache: "no-store" });
    const data = await res.json();
    location.href = data.accounts && data.accounts.length ? "/" : "/accounts/";
  } catch {
    location.href = "/";
  }
}

tabs.forEach((t) => t.addEventListener("click", () => setMode(t.dataset.mode)));

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const username = usernameInput.value.trim();
  const password = passwordInput.value;

  if (!username || !password) return showError("Enter your username and password.");
  if (mode === "register" && password !== confirmInput.value) return showError("Passwords don't match.");

  submitBtn.disabled = true;
  showError("");

  try {
    const res = await OMB.fetch(mode === "register" ? "/api/auth/register" : "/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
    OMB.signedIn(data);
    location.href = "/";
  } catch (err) {
    showError(err instanceof TypeError ? `Could not reach ${OMB.host}.` : err.message);
    submitBtn.disabled = false;
  }
});

setMode("login");

// Already signed in? Skip the form.
OMB.fetch("/api/auth/me", { cache: "no-store" })
  .then((res) => {
    if (res.ok) goToApp();
  })
  .catch(() => {
    if (OMB.isOwnServer) showError(`Could not reach ${OMB.host}. Is your server running?`);
  });

// --- which server ------------------------------------------------------------

const serverSummary = el("serverSummary");
const serverForm = el("serverForm");
const serverUrlInput = el("serverUrl");
const serverError = el("serverError");
const serverConnectBtn = el("serverConnect");

function showServerError(msg) {
  serverError.textContent = msg;
  serverError.classList.toggle("hidden", !msg);
}

function renderServerSummary() {
  serverSummary.innerHTML = "";
  const label = document.createElement("span");
  label.textContent = OMB.isOwnServer ? `Your server: ${OMB.host}` : `Server: ${OMB.host}`;
  label.className = "truncate";
  serverSummary.appendChild(label);

  const addLink = (text, onClick) => {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = text;
    b.className = "shrink-0 text-orange-300 hover:text-orange-200 font-medium";
    b.addEventListener("click", onClick);
    serverSummary.appendChild(b);
  };
  addLink(OMB.isOwnServer ? "Change" : "Use my own server", () => {
    serverForm.classList.remove("hidden");
    serverUrlInput.value = OMB.isOwnServer ? OMB.url : "";
    serverUrlInput.focus();
  });
  if (OMB.isOwnServer) {
    addLink("Use default", () => {
      OMB.useDefaultServer();
      location.reload();
    });
  }
}

serverForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  showServerError("");
  serverConnectBtn.disabled = true;
  serverConnectBtn.textContent = "Checking…";
  try {
    await OMB.useOwnServer(serverUrlInput.value);
    location.reload(); // every script picks the new server up on load
  } catch (err) {
    showServerError(err.message);
    serverConnectBtn.disabled = false;
    serverConnectBtn.textContent = "Connect";
  }
});

el("serverCancel").addEventListener("click", () => {
  serverForm.classList.add("hidden");
  showServerError("");
});

renderServerSummary();
