// Loaded first in the background page, the popup and the options page.
//
// Once this add-on has been paired with an OpenMailBot server (pairing.js), the
// server expects the device key on every request. Rather than touch each of the
// add-on's fetch() calls, this wraps fetch(): a request to a paired server gets
// "Authorization: Bearer <key>"; every other request is passed through untouched,
// so the key is never sent anywhere else.

(function () {
  const KEYS_STORAGE = "device_keys";       // { "<server base url>": "<device key>" }
  const PROBLEM_STORAGE = "device_key_problem";

  const nativeFetch = globalThis.fetch.bind(globalThis);
  let keys = {};

  const ready = browser.storage.local
    .get(KEYS_STORAGE)
    .then((r) => { keys = r[KEYS_STORAGE] || {}; })
    .catch(() => {});

  browser.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && changes[KEYS_STORAGE]) keys = changes[KEYS_STORAGE].newValue || {};
  });

  function normalizeBase(url) {
    return String(url || "").trim().replace(/\/+$/, "");
  }

  // The paired server this URL belongs to, or null. "http://host:5051" must not
  // match "http://host:50510/...", hence the "/" after the base.
  function baseFor(url) {
    for (const base of Object.keys(keys)) {
      if (url === base || url.startsWith(base + "/") || url.startsWith(base + "?")) return base;
    }
    return null;
  }

  globalThis.fetch = async function (input, init) {
    await ready;
    const url = typeof input === "string" ? input : (input && input.url) || "";
    const base = baseFor(url);
    if (!base) return nativeFetch(input, init);

    const headers = new Headers((init && init.headers) || (typeof input !== "string" && input.headers) || {});
    if (!headers.has("Authorization")) headers.set("Authorization", "Bearer " + keys[base]);
    const res = await nativeFetch(input, { ...(init || {}), headers });

    // The server no longer knows this key (revoked, or its key database was
    // reset). Record it so the user is told to connect again; keep the key so
    // requests are not silently sent unauthenticated instead.
    if (res.status === 401) {
      browser.storage.local.set({ [PROBLEM_STORAGE]: { base, at: Date.now() } }).catch(() => {});
    }
    return res;
  };

  globalThis.OMBDeviceKeys = {
    normalizeBase,
    async has(base) {
      await ready;
      return !!keys[normalizeBase(base)];
    },
    async set(base, key) {
      await ready;
      keys = { ...keys, [normalizeBase(base)]: key };
      await browser.storage.local.set({ [KEYS_STORAGE]: keys });
      await browser.storage.local.remove(PROBLEM_STORAGE);
    },
    // DELETE /api/devices/current with this device's key, bypassing the wrapper
    // above so a 401 here is not recorded as "needs reconnecting". Resolves to
    // the HTTP status; rejects if the server cannot be reached.
    async revokeCurrent(base, timeoutMs = 8000) {
      await ready;
      const b = normalizeBase(base);
      if (!keys[b]) throw new Error("not paired");
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const res = await nativeFetch(`${b}/api/devices/current`, {
          method: "DELETE",
          headers: { Authorization: "Bearer " + keys[b] },
          signal: controller.signal,
        });
        return res.status;
      } finally {
        clearTimeout(timer);
      }
    },
    async remove(base) {
      await ready;
      const next = { ...keys };
      delete next[normalizeBase(base)];
      keys = next;
      await browser.storage.local.set({ [KEYS_STORAGE]: keys });
    },
  };
})();
