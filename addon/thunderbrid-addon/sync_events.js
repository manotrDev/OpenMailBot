// Tells the server about mail the user deleted and mail the user sent.
//
//   POST /api/emails/deleted   { user_id, thread_id, message_ids, whole_thread:false }
//   POST /api/drafts/sent      { user_id, source:"thunderbird", sent:[{thread_id, message_id, in_reply_to?, sent_at, body?}] }
//
// Loaded after background.js and uses its globals: getBackendUrl, getAccountEmail,
// getAccountEmailFromMessage, _collectAllFolders, _getCanonicalThreadId, extractPlainText.
// Every request goes through the wrapped fetch() from auth_fetch.js, so the device
// key is attached exactly as for label/log requests, to the same server.
//
// Nothing is reported unless the monitor is enabled, this device has not been
// disconnected, and the mailbox is one the monitor processes (configured account).
// Reports go through a persistent queue (browser.storage.local) so a failed or
// interrupted request is retried on the monitor's cycle and at startup.
//
// Message bodies and subjects are never logged; only ids and counts.

(function () {
  "use strict";

  const CFG = {
    gapMs: 400,                       // min gap between two requests (<= 2.5 requests/second)
    flushDebounceMs: 2000,            // a burst of events becomes one flush
    maxRequestsPerFlush: 100,         // the rest waits for the next flush
    deletedIdsPerRequest: 500,        // contract maximum
    sentItemsPerRequest: 50,          // contract maximum
    queueMaxAgeMs: 7 * 24 * 3600 * 1000,   // dropped after 7 days
    queueMaxDeletedIds: 20000,        // across all queued deletion reports
    queueMaxSent: 100,                // queued sent reports (they carry bodies)
    sentBodyMaxChars: 50000,          // body is cut to this length
    msgMapMax: 10000,                 // Thunderbird message id -> {user, thread}
    msgMapMaxAgeMs: 90 * 24 * 3600 * 1000,
    reportedMax: 5000,                // remembered reported sent message ids
    sentOverlapMs: 10 * 60 * 1000,    // catch-up re-scans this far back (dedup makes it safe)
    sentMaxPerCycle: 500,
    backoffBaseMs: 30000,
    backoffMaxMs: 3600 * 1000,
    accountsCacheMs: 30000,
    startupDelayMs: 15000,
    persistDebounceMs: 500,
  };

  const K_QUEUE = "sync_report_queue";     // { deleted: [...], sent: [...] }
  const K_MAP = "sync_msg_map";            // [[key, user, thread, messageId, ts], ...]
  const K_REPORTED = "sync_sent_reported"; // [message id / "h:" + header id, ...]
  const K_SENT_STATE = "sync_sent_state";  // { user: { since, first } }
  const MONITOR_ENABLED = "monitor_enabled";

  const log = (...a) => console.log("[OpenMailBot][Sync]", ...a);
  const warn = (...a) => console.warn("[OpenMailBot][Sync]", ...a);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // ── state, loaded once, persisted with a short debounce ────────────────────
  let queue = { deleted: [], sent: [] };
  let msgMap = new Map();     // key -> { u, t, m, ts }, insertion order = recency
  let reported = [];          // ring buffer
  let reportedSet = new Set();
  let sentState = {};
  let loaded = null;
  let persistTimer = null;
  const inflight = new Set();

  function load() {
    if (!loaded) {
      loaded = browser.storage.local
        .get([K_QUEUE, K_MAP, K_REPORTED, K_SENT_STATE])
        .then((r) => {
          const q = r[K_QUEUE] || {};
          queue = { deleted: Array.isArray(q.deleted) ? q.deleted : [], sent: Array.isArray(q.sent) ? q.sent : [] };
          // remember() can run before this finishes: keep what it already added
          const fresh = msgMap;
          msgMap = new Map((r[K_MAP] || []).map(([k, u, t, m, ts]) => [k, { u, t, m, ts }]));
          for (const [k, v] of fresh) { msgMap.delete(k); msgMap.set(k, v); }
          reported = Array.isArray(r[K_REPORTED]) ? r[K_REPORTED] : [];
          reportedSet = new Set(reported);
          sentState = r[K_SENT_STATE] || {};
        })
        .catch((e) => warn("load failed:", e.message));
    }
    return loaded;
  }

  async function persistNow() {
    clearTimeout(persistTimer);
    persistTimer = null;
    try {
      await browser.storage.local.set({
        [K_QUEUE]: queue,
        [K_MAP]: Array.from(msgMap, ([k, v]) => [k, v.u, v.t, v.m, v.ts]),
        [K_REPORTED]: reported,
        [K_SENT_STATE]: sentState,
      });
    } catch (e) {
      warn("persist failed:", e.message);
    }
  }
  function persistSoon() {
    if (!persistTimer) persistTimer = setTimeout(persistNow, CFG.persistDebounceMs);
  }

  // ── message map: Thunderbird id -> what the server was told ───────────────
  // A deleted message can no longer be read, so the user_id / thread_id / message_id
  // that were sent when it was logged or labelled are remembered here.
  function remember(userId, threadId, messageIds) {
    if (!userId || !threadId) return;
    const ts = Date.now();
    for (const id of messageIds || []) {
      const key = String(id || "");
      if (!key) continue;
      msgMap.delete(key);   // re-insert so the map stays ordered by recency
      msgMap.set(key, { u: userId, t: threadId, m: key, ts });
    }
    while (msgMap.size > CFG.msgMapMax) msgMap.delete(msgMap.keys().next().value);
    persistSoon();
  }

  function pruneMap() {
    const cutoff = Date.now() - CFG.msgMapMaxAgeMs;
    for (const [k, v] of msgMap) if (v.ts < cutoff) msgMap.delete(k); else break;   // ordered by recency
  }

  // ── which mail is processed ────────────────────────────────────────────────
  async function gate() {
    const r = await browser.storage.local.get([MONITOR_ENABLED, "device_disconnected"]);
    if (r[MONITOR_ENABLED] === false) return { ok: false, reason: "monitor disabled" };
    const url = await getBackendUrl();
    if (!url) return { ok: false, reason: "no backend url" };
    const d = r.device_disconnected;
    if (d && OMBDeviceKeys.normalizeBase(d.base) === OMBDeviceKeys.normalizeBase(url)) {
      return { ok: false, reason: "disconnected" };
    }
    return { ok: true, url };
  }

  let acctCache = { at: 0, list: [] };
  // Same rule as monitorNewEmails(): real mail accounts that completed onboarding.
  async function processedAccounts() {
    if (Date.now() - acctCache.at < CFG.accountsCacheMs) return acctCache.list;
    const out = [];
    try {
      const configured = ((await browser.storage.local.get("configured_accounts")).configured_accounts) || [];
      if (configured.length) {
        for (const acc of await browser.accounts.list()) {
          if (acc.type === "none") continue;
          const email = await getAccountEmail(acc.id).catch(() => null);
          if (email && configured.includes(email)) out.push({ acc, email });
        }
      }
    } catch (e) {
      warn("could not list processed accounts:", e.message);
      return acctCache.list;
    }
    acctCache = { at: Date.now(), list: out };
    return out;
  }
  const processedEmails = async () => new Set((await processedAccounts()).map((a) => a.email));

  // ── queue ──────────────────────────────────────────────────────────────────
  function enqueueDeleted(user, thread, messageIds) {
    let e = queue.deleted.find((x) => x.u === user && x.t === thread && !inflight.has(x));
    if (!e) {
      e = { u: user, t: thread, ids: [], at: 0, n: 0, next: 0 };
      queue.deleted.push(e);
    }
    const have = new Set(e.ids);
    for (const id of messageIds) if (!have.has(id)) e.ids.push(id);
    e.at = Date.now();
    e.next = 0;
    // total bound: drop the oldest entries first
    let total = queue.deleted.reduce((s, x) => s + x.ids.length, 0);
    while (total > CFG.queueMaxDeletedIds && queue.deleted.length > 1) {
      const dropped = queue.deleted.shift();
      total -= dropped.ids.length;
      warn(`deletion queue full: dropped ${dropped.ids.length} id(s) of thread ${dropped.t}`);
    }
    persistSoon();
  }

  function enqueueSent(user, item) {
    queue.sent.push({ u: user, item, at: Date.now(), n: 0, next: 0 });
    while (queue.sent.length > CFG.queueMaxSent) {
      const d = queue.sent.shift();
      warn(`sent queue full: dropped report for message ${d.item.message_id}`);
    }
    persistSoon();
  }

  function markReported(keys) {
    for (const k of keys) {
      if (reportedSet.has(k)) continue;
      reportedSet.add(k);
      reported.push(k);
    }
    if (reported.length > CFG.reportedMax) {
      reported = reported.slice(-CFG.reportedMax);
      reportedSet = new Set(reported);
    }
  }

  let flushTimer = null;
  function scheduleFlush(ms) {
    if (flushTimer) return;
    flushTimer = setTimeout(() => {
      flushTimer = null;
      flush().catch((e) => warn("flush failed:", e.message));
    }, ms === undefined ? CFG.flushDebounceMs : ms);
  }

  function retryAfterMs(res) {
    try {
      const h = res.headers && res.headers.get && res.headers.get("Retry-After");
      if (!h) return 0;
      const secs = Number(h);
      const ms = Number.isFinite(secs) ? secs * 1000 : Date.parse(h) - Date.now();
      return Number.isFinite(ms) && ms > 0 ? Math.min(ms, CFG.backoffMaxMs) : 0;
    } catch { return 0; }
  }
  const backoff = (n) => Math.min(CFG.backoffBaseMs * Math.pow(2, n), CFG.backoffMaxMs);

  // POST json -> { kind: "ok" | "retry" | "drop" | "auth", data?, status?, wait? }
  async function post(url, path, body) {
    let res;
    try {
      res = await fetch(url + path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (e) {
      return { kind: "retry", status: 0 };
    }
    if (res.status === 401) return { kind: "auth", status: 401 };
    if (res.status === 429 || res.status === 503) return { kind: "retry", status: res.status, wait: retryAfterMs(res) };
    if (res.status >= 500) return { kind: "retry", status: res.status };
    if (res.status >= 400) return { kind: "drop", status: res.status };
    let data = null;
    try { data = await res.json(); } catch { /* handled below */ }
    if (!data || data.success !== true) return { kind: "retry", status: res.status, data };
    return { kind: "ok", status: res.status, data };
  }

  let flushing = false, flushAgain = false;
  async function flush() {
    if (flushing) { flushAgain = true; return { skipped: "busy" }; }
    flushing = true;
    const stats = { requests: 0, ok: 0, retry: 0, dropped: 0 };
    try {
      await load();
      const now0 = Date.now();
      const before = queue.deleted.length + queue.sent.length;
      queue.deleted = queue.deleted.filter((e) => now0 - e.at < CFG.queueMaxAgeMs || inflight.has(e));
      queue.sent = queue.sent.filter((e) => now0 - e.at < CFG.queueMaxAgeMs);
      if (queue.deleted.length + queue.sent.length !== before) warn("dropped aged-out reports");
      pruneMap();

      if (!queue.deleted.length && !queue.sent.length) return stats;
      const g = await gate();
      if (!g.ok) { log("not sending:", g.reason); return stats; }
      const mine = await processedEmails();
      let stop = false;

      const throttle = async () => { if (stats.requests > 0 && CFG.gapMs) await sleep(CFG.gapMs); stats.requests++; };
      const overBudget = () => stats.requests >= CFG.maxRequestsPerFlush;

      // deletions: one entry per (user, thread); chunks of 500 ids
      for (const e of queue.deleted.slice()) {
        if (stop) break;
        if (e.next > Date.now() || !mine.has(e.u)) continue;
        inflight.add(e);
        try {
          while (e.ids.length && !stop) {
            if (overBudget()) { scheduleFlush(CFG.flushDebounceMs); stop = true; break; }
            const chunk = e.ids.slice(0, CFG.deletedIdsPerRequest);
            await throttle();
            const r = await post(g.url, "/api/emails/deleted",
              { user_id: e.u, thread_id: e.t, message_ids: chunk, whole_thread: false });
            if (r.kind === "ok") {
              e.ids.splice(0, chunk.length);
              e.n = 0;
              stats.ok++;
            } else if (r.kind === "drop") {
              warn(`deleted report rejected (HTTP ${r.status}), dropped ${chunk.length} id(s) of thread ${e.t}`);
              e.ids.splice(0, chunk.length);
              stats.dropped++;
            } else if (r.kind === "auth") {
              warn("deleted report: HTTP 401, keeping queued until reconnected");
              stop = true;
            } else {
              e.n++;
              e.next = Date.now() + (r.wait || backoff(e.n - 1));
              stats.retry++;
              log(`deleted report will retry (status ${r.status}), thread ${e.t}, ${e.ids.length} id(s)`);
              break;
            }
          }
        } finally {
          inflight.delete(e);
        }
        if (!e.ids.length) queue.deleted = queue.deleted.filter((x) => x !== e);
        await persistNow();
      }

      // sent mail: per user, chunks of 50
      for (const user of new Set(queue.sent.map((x) => x.u))) {
        if (stop) break;
        if (!mine.has(user)) continue;
        for (;;) {
          const due = queue.sent.filter((x) => x.u === user && x.next <= Date.now()).slice(0, CFG.sentItemsPerRequest);
          if (!due.length) break;
          if (overBudget()) { scheduleFlush(CFG.flushDebounceMs); stop = true; break; }
          await throttle();
          const r = await post(g.url, "/api/drafts/sent",
            { user_id: user, source: "thunderbird", sent: due.map((x) => x.item) });
          const done = () => { queue.sent = queue.sent.filter((x) => !due.includes(x)); };
          if (r.kind === "ok") {
            done(); stats.ok++;
            const results = Array.isArray(r.data.results) ? r.data.results : [];
            const counts = {};
            for (const x of results) counts[x.outcome] = (counts[x.outcome] || 0) + 1;
            log(`sent report accepted: ${due.length} message(s)`, JSON.stringify(counts));
            // The popup keeps no pending auto-draft state: the background page opens
            // an auto-draft in a compose window once and the server then forgets it,
            // so there is nothing local to clear for "sent" / "sent_edited".
          } else if (r.kind === "drop") {
            warn(`sent report rejected (HTTP ${r.status}), dropped ${due.length} message(s)`);
            done(); stats.dropped++;
          } else if (r.kind === "auth") {
            warn("sent report: HTTP 401, keeping queued until reconnected");
            stop = true; break;
          } else {
            for (const x of due) { x.n++; x.next = Date.now() + (r.wait || backoff(x.n - 1)); }
            stats.retry++;
            log(`sent report will retry (status ${r.status}), ${due.length} message(s)`);
            break;
          }
          await persistNow();
        }
      }
      await persistNow();
    } finally {
      flushing = false;
      if (flushAgain) { flushAgain = false; scheduleFlush(); }
    }
    return stats;
  }

  // ── deleted mail ───────────────────────────────────────────────────────────
  const isTrashLike = (folder) =>
    !!folder && (folder.type === "trash" || folder.type === "junk" ||
      (Array.isArray(folder.specialUse) && (folder.specialUse.includes("trash") || folder.specialUse.includes("junk"))));

  async function reportDeleted(messages) {
    await load();
    const g = await gate();
    if (!g.ok) return 0;
    const mine = await processedEmails();
    const groups = new Map();
    let unknown = 0;
    for (const m of messages) {
      const key = String(m.id);
      const rec = msgMap.get(key);
      if (!rec) { unknown++; continue; }
      msgMap.delete(key);
      if (!mine.has(rec.u)) continue;
      const gk = rec.u + "\u0000" + rec.t;
      if (!groups.has(gk)) groups.set(gk, { u: rec.u, t: rec.t, ids: [] });
      groups.get(gk).ids.push(rec.m);
    }
    for (const gr of groups.values()) enqueueDeleted(gr.u, gr.t, gr.ids);
    const n = Array.from(groups.values()).reduce((s, x) => s + x.ids.length, 0);
    log(`deleted: ${n} message(s) in ${groups.size} thread(s) queued, ${unknown} unknown to the server`);
    persistSoon();
    if (n) scheduleFlush();
    return n;
  }

  async function onDeleted(messages) {
    const list = (messages && messages.messages) || messages || [];
    return reportDeleted(list);
  }

  async function onMoved(original, moved) {
    await load();
    const o = (original && original.messages) || original || [];
    const m = (moved && moved.messages) || moved || [];
    const deleted = [];
    for (let i = 0; i < o.length; i++) {
      const dest = m[i];
      if (!dest) continue;
      if (isTrashLike(dest.folder)) {
        if (!msgMap.has(String(o[i].id))) {
          // Not remembered (sent to the server before this add-on version): the
          // moved copy is still readable, so derive the thread id from it. The
          // message_id is the original id, which is what was sent before.
          try {
            const user = await getAccountEmailFromMessage(dest.id);
            const full = await browser.messages.getFull(dest.id);
            if (user) msgMap.set(String(o[i].id), { u: user, t: _getCanonicalThreadId(dest, full), m: String(o[i].id), ts: Date.now() });
          } catch (e) { warn(`move to trash: could not read message ${dest.id}: ${e.message}`); }
        }
        deleted.push(o[i]);
      } else {
        // Moved between ordinary folders: not a deletion. The message gets a new
        // Thunderbird id, so keep its record under that id for a later delete.
        const rec = msgMap.get(String(o[i].id));
        if (rec) {
          msgMap.delete(String(o[i].id));
          msgMap.set(String(dest.id), { ...rec, ts: Date.now() });
          persistSoon();
        }
      }
    }
    if (deleted.length) return reportDeleted(deleted);
    return 0;
  }

  // ── sent mail ──────────────────────────────────────────────────────────────
  const headerOf = (full, name) => {
    const h = full && full.headers ? full.headers : {};
    const v = h[name] || h[name.toLowerCase()];
    return Array.isArray(v) ? v[0] : v;
  };

  async function buildSentItem(msg) {
    const full = await browser.messages.getFull(msg.id);
    const irt = String(headerOf(full, "in-reply-to") || "").match(/<([^>]+)>/);
    const item = {
      thread_id: _getCanonicalThreadId(msg, full),
      message_id: String(msg.id),
      sent_at: new Date(msg.date || Date.now()).toISOString().replace(/\.\d{3}Z$/, "Z"),
    };
    if (irt) item.in_reply_to = irt[1];
    // The add-on has no quote-stripping, so this is the full plain text of the
    // sent message (including any quoted original), cut to sentBodyMaxChars.
    const body = extractPlainText(full) || "";
    if (body) item.body = body.length > CFG.sentBodyMaxChars ? body.slice(0, CFG.sentBodyMaxChars) : body;
    return item;
  }

  const reportedKeys = (msg) => [String(msg.id)].concat(msg.headerMessageId ? ["h:" + msg.headerMessageId] : []);

  // Queue one sent message unless it was already reported. Returns true if queued.
  async function queueSent(msg, user) {
    if (reportedKeys(msg).some((k) => reportedSet.has(k))) return false;
    const item = await buildSentItem(msg);
    markReported(reportedKeys(msg));
    enqueueSent(user, item);
    return true;
  }

  async function onAfterSend(tab, sendInfo) {
    try {
      if (!sendInfo || sendInfo.error || sendInfo.mode === "sendLater") return;
      const msgs = (sendInfo.messages && sendInfo.messages.messages) || sendInfo.messages || [];
      if (!msgs.length) return;   // no saved copy: the Sent-folder catch-up finds it
      await load();
      const g = await gate();
      if (!g.ok) return;
      const mine = await processedEmails();
      let queued = 0;
      for (const msg of msgs) {
        const user = await getAccountEmailFromMessage(msg.id).catch(() => null);
        if (!user || !mine.has(user)) continue;
        let ok = false;
        for (let attempt = 0; attempt < 3 && !ok; attempt++) {
          try { if (await queueSent(msg, user)) queued++; ok = true; }
          catch (e) { if (attempt < 2) await sleep(1000); else warn(`send event: could not read message ${msg.id}: ${e.message}`); }
        }
      }
      log(`send event: ${queued} message(s) queued`);
      if (queued) { persistSoon(); scheduleFlush(); }
    } catch (e) {
      warn("send event failed:", e.message);
    }
  }

  const isSentFolder = (f) =>
    f.type === "sent" || (Array.isArray(f.specialUse) && f.specialUse.includes("sent"));

  async function catchUpSent() {
    await load();
    const g = await gate();
    const accounts = await processedAccounts();
    const nowIso = new Date().toISOString();
    if (!g.ok) {
      // Mail sent while reporting is off is never reported afterwards.
      for (const { email } of accounts) sentState[email] = { since: nowIso, first: (sentState[email] || {}).first || nowIso };
      persistSoon();
      return 0;
    }
    let queued = 0;
    for (const { acc, email } of accounts) {
      const st = sentState[email];
      if (!st) { sentState[email] = { since: nowIso, first: nowIso }; continue; }   // first run: start from now
      const scanStart = new Date();
      const from = Math.max(Date.parse(st.since) - CFG.sentOverlapMs, Date.parse(st.first));
      let clean = true;
      let n = 0;
      for (const folder of _collectAllFolders(acc.folders).filter(isSentFolder)) {
        try {
          let page = await browser.messages.list(folder);
          while (page && n < CFG.sentMaxPerCycle) {
            for (const msg of page.messages || []) {
              const d = msg.date ? new Date(msg.date).getTime() : 0;
              if (!d || d <= from) continue;
              try { if (await queueSent(msg, email)) { queued++; n++; } }
              catch (e) { clean = false; warn(`catch-up: could not read message ${msg.id}: ${e.message}`); }
            }
            page = page.id ? await browser.messages.continueList(page.id) : null;
          }
        } catch (e) {
          clean = false;
          warn(`catch-up: folder error for ${email}: ${e.message}`);
        }
      }
      if (clean) sentState[email] = { since: scanStart.toISOString(), first: st.first };
    }
    persistSoon();
    if (queued) log(`catch-up: ${queued} sent message(s) queued`);
    return queued;
  }

  // One monitor cycle (called from monitorNewEmails) and startup.
  async function cycle() {
    try { await catchUpSent(); } catch (e) { warn("catch-up failed:", e.message); }
    try { await flush(); } catch (e) { warn("flush failed:", e.message); }
  }

  // ── wiring ─────────────────────────────────────────────────────────────────
  if (browser.messages && browser.messages.onDeleted) {
    browser.messages.onDeleted.addListener((m) => { onDeleted(m).catch((e) => warn("onDeleted:", e.message)); });
  }
  if (browser.messages && browser.messages.onMoved) {
    browser.messages.onMoved.addListener((o, m) => { onMoved(o, m).catch((e) => warn("onMoved:", e.message)); });
  }
  if (browser.compose && browser.compose.onAfterSend) {
    browser.compose.onAfterSend.addListener(onAfterSend);
  }

  load();

  globalThis.OMBSync = { remember, cycle, flush, onDeleted, onMoved, onAfterSend, catchUpSent, config: CFG,
    _state: () => ({ queue, msgMap, reported, sentState }),
    _reset: () => { loaded = null; queue = { deleted: [], sent: [] }; msgMap = new Map(); reported = []; reportedSet = new Set(); sentState = {}; acctCache = { at: 0, list: [] }; } };

  if (!globalThis.OMB_SYNC_NO_AUTOSTART) setTimeout(() => cycle(), CFG.startupDelayMs);
})();
