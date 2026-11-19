// Which OpenMailBot server this browser talks to. Loaded before every page script.
//
// Default: the server this UI ships with (window.BACKEND_URL if the host page
// injects one, otherwise this same origin), signed in with its session cookie.
//
// Own server: someone who self-hosts OpenMailBot can point this UI at their
// server from the sign-in page. Every request then goes straight from this
// browser to that server, signed with a token that server issued. Nothing is
// relayed through the site hosting this UI, and the choice is remembered in
// this browser only.

(function () {
  const SERVER_KEY = "openmailbot_server";
  const ACCOUNT_KEY = "openmailbot_account_id"; // app.js: last selected mailbox
  const PROBE_TIMEOUT_MS = 8000;

  const defaultUrl = String(window.BACKEND_URL || "").replace(/\/+$/, "");

  let saved = null;
  try {
    saved = JSON.parse(localStorage.getItem(SERVER_KEY) || "null");
  } catch {
    saved = null;
  }
  const own = saved && typeof saved.url === "string" && saved.url ? saved : null;
  const base = own ? own.url : defaultUrl;

  // app.js builds its endpoints from this.
  window.BACKEND_URL = base;

  function hostOf(url) {
    try {
      return new URL(url, location.href).host;
    } catch {
      return url;
    }
  }

  // "mail.example.com" -> "https://mail.example.com". Throws an Error whose
  // message can be shown to the user.
  function normalizeUrl(input) {
    let raw = String(input || "").trim();
    if (!raw) throw new Error("Enter your server's address.");
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(raw)) raw = "https://" + raw;

    let u;
    try {
      u = new URL(raw);
    } catch {
      throw new Error("That doesn't look like a web address.");
    }
    if (u.protocol !== "https:" && u.protocol !== "http:") {
      throw new Error("The address must start with https://");
    }
    const isLocal = ["localhost", "127.0.0.1", "[::1]"].includes(u.hostname);
    // A page served over https may not call a plain-http server (the browser
    // blocks it), except one running on this same computer.
    if (u.protocol === "http:" && location.protocol === "https:" && !isLocal) {
      throw new Error("Your server must be reachable over https:// to be used from this site.");
    }
    return u.origin + u.pathname.replace(/\/+$/, "");
  }

  // Confirms the address is an OpenMailBot server this UI can sign in to.
  async function probe(url) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), PROBE_TIMEOUT_MS);
    let res;
    try {
      res = await fetch(url + "/health", { cache: "no-store", credentials: "omit", signal: ctrl.signal });
    } catch {
      throw new Error(
        `Could not reach ${hostOf(url)}. Check the address, that the server is running, ` +
          `and that its FRONTEND_URL setting is ${location.origin}.`
      );
    } finally {
      clearTimeout(timer);
    }
    const data = await res.json().catch(() => null);
    if (!res.ok || !data || data.service !== "openmailbot-agent-backend") {
      throw new Error(`${hostOf(url)} answered, but it is not an OpenMailBot server.`);
    }
    if (!data.token_auth) {
      throw new Error(`The OpenMailBot server at ${hostOf(url)} is too old for this. Update it and try again.`);
    }
  }

  function store(value) {
    if (value) localStorage.setItem(SERVER_KEY, JSON.stringify(value));
    else localStorage.removeItem(SERVER_KEY);
    // Mailbox ids belong to one server; don't carry a selection across.
    localStorage.removeItem(ACCOUNT_KEY);
  }

  window.OMB = {
    url: base,
    isOwnServer: !!own,
    host: own ? hostOf(own.url) : defaultUrl ? hostOf(defaultUrl) : location.host,

    // fetch() against the chosen server. Accepts a path ("/api/accounts") or a
    // full URL already built from BACKEND_URL.
    fetch(input, options = {}) {
      const url = typeof input === "string" && input.startsWith("/") ? base + input : input;
      const headers = new Headers(options.headers || {});
      if (own && own.token) headers.set("Authorization", "Bearer " + own.token);
      // Cookies are for the default server only; an own server gets the token.
      return fetch(url, { ...options, headers, credentials: own ? "omit" : "include" });
    },

    // Called with the body of a successful /api/auth/login or /register.
    signedIn(data) {
      if (own && data && data.token) store({ url: own.url, token: data.token });
    },

    async signOut() {
      await this.fetch("/api/auth/logout", { method: "POST" }).catch(() => {});
      if (own) store({ url: own.url });
    },

    // Where a full-page navigation to the server (Google / Zoho connect) should
    // go. A navigation cannot carry the token, so trade it for a one-time ticket.
    async navigationUrl(path) {
      if (!own) return base + path;
      const res = await this.fetch("/api/auth/ticket", { method: "POST" });
      if (!res.ok) throw new Error("Not logged in");
      const { ticket } = await res.json();
      return base + path + (path.includes("?") ? "&" : "?") + "ticket=" + encodeURIComponent(ticket);
    },

    // Point this browser at the user's own server. Throws an Error with a
    // user-facing message if the address is unusable. Reload afterwards.
    async useOwnServer(input) {
      const url = normalizeUrl(input);
      await probe(url);
      store({ url });
    },

    // Back to the server this UI ships with. Reload afterwards.
    useDefaultServer() {
      store(null);
    },
  };

  // Any element marked data-omb-server shows which own server is in use, so it
  // is always visible where mail is going. Hidden on the default server.
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-omb-server]").forEach((node) => {
      if (!own) return;
      node.textContent = "Your server: " + window.OMB.host;
      node.title = own.url;
      node.classList.remove("hidden");
    });
  });
})();
