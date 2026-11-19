/**
 * sync_events.gs — tells the OpenMailBot server about two things it cannot see
 * on its own:
 *
 *   1. Deleted mail.  A Gmail add-on gets no delete event, so the add-on keeps a
 *      bounded record of the threads it sent to the server and, every
 *      SYNC_EVENTS_CONFIG.INTERVAL_MINUTES, checks a slice of that record against
 *      Gmail.  A thread or message that is in Trash or Spam, or gone, is reported
 *      with POST /api/emails/deleted.
 *   2. Sent mail.  Mail the user sent since the last check is reported with
 *      POST /api/drafts/sent so the server can tell whether its reply draft was
 *      sent, edited or abandoned.
 *
 * Runs from the existing monitorEmails() time-driven trigger (no extra trigger):
 * monitorEmails() calls ombSyncEventsTick_(), which returns at once unless the
 * interval has passed.  Every request goes through ombFetch() (omb_fetch.gs).
 *
 * State lives in UserProperties (per user; ScriptProperties are shared by every
 * user of an add-on deployment and this record is one user's mail):
 *   omb_rec_n, omb_rec_0..omb_rec_{n-1}   the sent-thread record, in shards
 *   omb_rec_cursor                        rotation position into the record
 *   omb_sync_last_tick                    ms epoch of the last tick that ran
 *   omb_sent_last_check                   ms epoch, "sent mail checked up to here"
 *
 * Nothing here logs subjects or bodies; only ids and counts.
 */

var SYNC_EVENTS_CONFIG = {
  // How often the reconcile/report pass runs (the main sync runs more often).
  INTERVAL_MINUTES: 30,

  // ---- Record bounds (PropertiesService: 9 KB per value, 500 KB per store) ----
  // Whole record is capped at 150,000 bytes (30% of the 500 KB store, leaving the
  // rest for user_settings and other keys) and 1,200 entries.  Each shard is at
  // most 8,000 bytes (under the 9 KB value limit, with margin).  When either cap
  // is exceeded the OLDEST entries (by last-sent time) are dropped: they simply
  // stop being reconciled.
  MAX_RECORD_BYTES: 150000,
  MAX_RECORD_ENTRIES: 1200,
  MAX_SHARD_BYTES: 8000,
  MAX_IDS_PER_ENTRY: 40,      // newest 40 message ids per recorded thread
  MAX_ID_LENGTH: 300,

  // ---- Per-run budgets ----
  // Execution limit is 6 min; Gmail/Properties read-write quota is 20,000/day
  // (consumer) and trigger runtime is 90 min/day (consumer).  At 48 runs/day,
  // 25 entries x ~5 Gmail reads = ~6,000 reads/day for the delete check.
  DELETE_CHECK_PER_RUN: 25,
  DELETE_TIME_BUDGET_MS: 60000,
  SENT_SEARCH_PAGE: 50,
  SENT_SEARCH_MAX_PAGES: 4,   // at most 200 threads scanned per run
  SENT_MAX_ITEMS_PER_RUN: 150, // 3 calls of 50
  SENT_BATCH: 50,
  TOTAL_TIME_BUDGET_MS: 100000,

  // Sent-mail window is re-read from (last checked - overlap); the server is
  // idempotent per message_id.
  SENT_OVERLAP_MS: 10 * 60 * 1000,
  SENT_BODY_MAX_CHARS: 20000
};

var SYNC_EVENTS_KEYS = {
  REC_N: "omb_rec_n",
  REC_PREFIX: "omb_rec_",
  CURSOR: "omb_rec_cursor",
  LAST_TICK: "omb_sync_last_tick",
  SENT_LAST: "omb_sent_last_check"
};

// ============================================================================
// ENTRY POINT (called from monitorEmails)
// ============================================================================

function ombSyncEventsTick_() {
  try {
    var props = PropertiesService.getUserProperties();
    var now = Date.now();
    var lastTick = Number(props.getProperty(SYNC_EVENTS_KEYS.LAST_TICK)) || 0;
    if (lastTick && now - lastTick < SYNC_EVENTS_CONFIG.INTERVAL_MINUTES * 60000) return;
    props.setProperty(SYNC_EVENTS_KEYS.LAST_TICK, String(now));

    var base = _ombSyncBaseUrl_();
    if (!base) {
      Logger.log("[sync-events] no server URL configured; skipping");
      return;
    }
    var ctx = {
      start: now,
      base: base,
      userId: Session.getEffectiveUser().getEmail(),
      authFailed: false,
      stop: false,
      deadline: now + SYNC_EVENTS_CONFIG.TOTAL_TIME_BUDGET_MS
    };

    try {
      _ombReconcileDeleted_(ctx);
    } catch (e1) {
      Logger.log("[sync-events] delete reconcile failed: " + e1.message);
    }
    if (!ctx.stop) {
      try {
        _ombReportSent_(ctx);
      } catch (e2) {
        Logger.log("[sync-events] sent report failed: " + e2.message);
      }
    }
  } catch (e) {
    Logger.log("[sync-events] tick failed: " + e.message);
  }
}

// ============================================================================
// RECORD OF WHAT WAS SENT TO THE SERVER
// ============================================================================

/**
 * Remember that the add-on sent `sentThreadId` (the exact thread_id value put in
 * the request) with these message ids.  gmailThreadId is the Gmail hex id used to
 * look the thread up later.  Never throws.
 */
function ombRecordSentThread_(sentThreadId, gmailThreadId, messageIds) {
  try {
    var cfg = SYNC_EVENTS_CONFIG;
    sentThreadId = String(sentThreadId || "");
    gmailThreadId = String(gmailThreadId || "");
    if (!sentThreadId || !gmailThreadId || sentThreadId.length > cfg.MAX_ID_LENGTH) return;
    var ids = (messageIds || []).map(String).filter(function (id) {
      return id && id.length <= cfg.MAX_ID_LENGTH;
    });
    if (!ids.length) return;
    _ombRecMutate_(function (list) {
      var idx = -1;
      for (var i = 0; i < list.length; i++) {
        if (list[i].t === sentThreadId && list[i].g === gmailThreadId) { idx = i; break; }
      }
      var entry = idx >= 0 ? list.splice(idx, 1)[0] : { t: sentThreadId, g: gmailThreadId, m: [] };
      ids.forEach(function (id) {
        if (entry.m.indexOf(id) === -1) entry.m.push(id);
      });
      if (entry.m.length > cfg.MAX_IDS_PER_ENTRY) entry.m = entry.m.slice(-cfg.MAX_IDS_PER_ENTRY);
      entry.ts = Math.floor(Date.now() / 1000);
      list.push(entry);   // list stays ordered oldest -> newest
      return list;
    });
  } catch (e) {
    Logger.log("[sync-events] record failed: " + e.message);
  }
}

/** Record for a logEmailMessages()-style call: all messages of one thread. */
function ombRecordLoggedMessages_(sentThreadId, messages) {
  try {
    if (!messages || !messages.length) return;
    var gid = messages[0].getThread().getId();
    ombRecordSentThread_(sentThreadId, gid, messages.map(function (m) { return m.getId(); }));
  } catch (e) {
    Logger.log("[sync-events] record failed: " + e.message);
  }
}

function _ombUtf8Len_(s) {
  var n = 0;
  for (var i = 0; i < s.length; i++) {
    var c = s.charCodeAt(i);
    if (c < 0x80) n += 1;
    else if (c < 0x800) n += 2;
    else if (c >= 0xD800 && c <= 0xDBFF) { n += 4; i++; }
    else n += 3;
  }
  return n;
}

function _ombRecLoad_() {
  var props = PropertiesService.getUserProperties();
  var n = Number(props.getProperty(SYNC_EVENTS_KEYS.REC_N)) || 0;
  var list = [];
  for (var i = 0; i < n; i++) {
    var raw = props.getProperty(SYNC_EVENTS_KEYS.REC_PREFIX + i);
    if (!raw) continue;
    try {
      var part = JSON.parse(raw);
      if (Array.isArray(part)) list = list.concat(part);
    } catch (e) {
      Logger.log("[sync-events] dropped unreadable record shard " + i);
    }
  }
  return list;
}

/** Trim to the bounds, pack into shards, write, delete stale shard keys. */
function _ombRecSave_(list) {
  var cfg = SYNC_EVENTS_CONFIG;
  var props = PropertiesService.getUserProperties();
  var oldN = Number(props.getProperty(SYNC_EVENTS_KEYS.REC_N)) || 0;

  if (list.length > cfg.MAX_RECORD_ENTRIES) list = list.slice(list.length - cfg.MAX_RECORD_ENTRIES);

  // Walk newest -> oldest, keep while under the byte cap (oldest are dropped).
  var kept = [];
  var total = 0;
  for (var i = list.length - 1; i >= 0; i--) {
    var size = _ombUtf8Len_(JSON.stringify(list[i])) + 1;
    if (size > cfg.MAX_SHARD_BYTES - 2) continue;
    if (total + size > cfg.MAX_RECORD_BYTES) break;
    total += size;
    kept.unshift(list[i]);
  }

  var shards = [];
  var cur = [];
  var curBytes = 2;
  kept.forEach(function (e) {
    var size = _ombUtf8Len_(JSON.stringify(e)) + 1;
    if (cur.length && curBytes + size > cfg.MAX_SHARD_BYTES) {
      shards.push(cur);
      cur = [];
      curBytes = 2;
    }
    cur.push(e);
    curBytes += size;
  });
  if (cur.length) shards.push(cur);

  var out = {};
  shards.forEach(function (s, idx) { out[SYNC_EVENTS_KEYS.REC_PREFIX + idx] = JSON.stringify(s); });
  out[SYNC_EVENTS_KEYS.REC_N] = String(shards.length);
  props.setProperties(out, false);
  for (var k = shards.length; k < oldN; k++) props.deleteProperty(SYNC_EVENTS_KEYS.REC_PREFIX + k);
  return kept;
}

/** Load, apply fn(list) -> list, save.  Best-effort user lock around it. */
function _ombRecMutate_(fn) {
  var lock = null;
  try {
    lock = LockService.getUserLock();
    lock.waitLock(5000);
  } catch (e) {
    lock = null;   // lock unavailable: proceed; a lost update only means one thread is not tracked
  }
  try {
    return _ombRecSave_(fn(_ombRecLoad_()));
  } finally {
    if (lock) { try { lock.releaseLock(); } catch (e2) {} }
  }
}

// ============================================================================
// REQUEST HELPERS
// ============================================================================

function _ombSyncBaseUrl_() {
  var url = "";
  try {
    if (typeof _getAgentUrl === "function") url = _getAgentUrl() || "";
  } catch (e) {
    Logger.log("[sync-events] _getAgentUrl failed: " + e.message);
  }
  if (!url) url = PropertiesService.getScriptProperties().getProperty("FLASK_SERVER_URL") || "";
  return String(url).trim().replace(/\/+$/, "").replace(/\/api$/, "");
}

/**
 * POST JSON through ombFetch.  Returns { ok, code, data } and sets ctx.stop /
 * ctx.authFailed when the run should make no more calls.  ok is true only for
 * HTTP 200 with data.success === true.
 */
function _ombSyncPost_(ctx, path, payload) {
  var resp;
  try {
    resp = ombFetch(ctx.base + path, {
      method: "post",
      contentType: "application/json",
      payload: JSON.stringify(payload),
      muteHttpExceptions: true
    });
  } catch (e) {
    Logger.log("[sync-events] " + path + " request failed: " + e.message);
    ctx.stop = true;
    return { ok: false, code: 0, data: null };
  }
  var code = resp.getResponseCode();
  if (code === 401) {
    if (!ctx.authFailed) {
      Logger.log("[sync-events] server answered 401 (no/invalid identity token in this trigger?); state left untouched");
    }
    ctx.authFailed = true;
    ctx.stop = true;
    return { ok: false, code: 401, data: null };
  }
  var data = null;
  try { data = JSON.parse(resp.getContentText()); } catch (pe) { data = null; }
  if (code >= 500) ctx.stop = true;
  if (code !== 200) {
    Logger.log("[sync-events] " + path + " answered HTTP " + code);
  }
  return { ok: code === 200 && !!data && data.success === true, code: code, data: data };
}

// ============================================================================
// 1. DELETED MAIL
// ============================================================================

/**
 * What happened to a recorded thread?  Returns { kind, ids }:
 *   "whole"   thread gone, in Spam, or every message in Trash
 *   "partial" some recorded messages in Trash or gone (ids = those)
 *   "none"    nothing deleted (archived/relabelled threads land here)
 *   "unknown" Gmail errored; do nothing (deletion is destructive on the server)
 */
function _ombClassifyEntry_(e) {
  var thread;
  try {
    thread = GmailApp.getThreadById(e.g);
  } catch (err) {
    if (/not found|no thread|does not exist|no longer exists/i.test(String(err && err.message))) {
      return { kind: "whole", ids: [] };
    }
    Logger.log("[sync-events] lookup failed for " + e.g + ": " + err.message);
    return { kind: "unknown", ids: [] };
  }
  if (!thread) return { kind: "whole", ids: [] };
  try {
    if (thread.isInSpam()) return { kind: "whole", ids: [] };
    var msgs = thread.getMessages();
    if (!msgs || !msgs.length) return { kind: "whole", ids: [] };
    var live = {};
    var anyLive = false;
    for (var i = 0; i < msgs.length; i++) {
      if (!msgs[i].isInTrash()) {
        live[msgs[i].getId()] = true;
        anyLive = true;
      }
    }
    if (!anyLive) return { kind: "whole", ids: [] };
    var gone = e.m.filter(function (id) { return !live[id]; });
    return gone.length ? { kind: "partial", ids: gone } : { kind: "none", ids: [] };
  } catch (err2) {
    Logger.log("[sync-events] inspect failed for " + e.g + ": " + err2.message);
    return { kind: "unknown", ids: [] };
  }
}

function _ombEntryKey_(e) { return e.t + "|" + e.g; }

function _ombReconcileDeleted_(ctx) {
  var cfg = SYNC_EVENTS_CONFIG;
  var props = PropertiesService.getUserProperties();
  var rec = _ombRecLoad_();
  if (!rec.length) return;

  var cursor = Number(props.getProperty(SYNC_EVENTS_KEYS.CURSOR)) || 0;
  if (cursor >= rec.length || cursor < 0) cursor = 0;
  var want = Math.min(cfg.DELETE_CHECK_PER_RUN, rec.length);
  var stopAt = Math.min(ctx.deadline, ctx.start + cfg.DELETE_TIME_BUDGET_MS);

  var processed = 0;
  var removals = [];   // { key, whole, ids }
  var reported = 0;
  var retry = 0;
  for (var i = 0; i < want; i++) {
    if (ctx.stop || Date.now() > stopAt) break;
    var e = rec[(cursor + i) % rec.length];
    processed++;
    var verdict = _ombClassifyEntry_(e);
    if (verdict.kind === "none" || verdict.kind === "unknown") continue;

    var payload = { user_id: ctx.userId, thread_id: e.t };
    if (verdict.kind === "whole") {
      payload.whole_thread = true;
    } else {
      payload.message_ids = verdict.ids.slice(0, 500);
      payload.whole_thread = false;
    }
    var r = _ombSyncPost_(ctx, "/api/emails/deleted", payload);
    if (r.ok) {
      reported++;
      removals.push({ key: _ombEntryKey_(e), whole: verdict.kind === "whole", ids: verdict.ids });
    } else {
      retry++;
    }
  }

  // Where the next run continues: the first entry not yet processed.
  var nextKey = processed < rec.length ? _ombEntryKey_(rec[(cursor + processed) % rec.length]) : null;

  var after = rec;
  if (removals.length) {
    var byKey = {};
    removals.forEach(function (x) { byKey[x.key] = x; });
    after = _ombRecMutate_(function (list) {
      var out = [];
      list.forEach(function (entry) {
        var x = byKey[_ombEntryKey_(entry)];
        if (!x) { out.push(entry); return; }
        if (x.whole) return;
        entry.m = entry.m.filter(function (id) { return x.ids.indexOf(id) === -1; });
        if (entry.m.length) out.push(entry);
      });
      return out;
    });
  }

  var newCursor = 0;
  if (nextKey) {
    for (var j = 0; j < after.length; j++) {
      if (_ombEntryKey_(after[j]) === nextKey) { newCursor = j; break; }
    }
  }
  props.setProperty(SYNC_EVENTS_KEYS.CURSOR, String(newCursor));
  Logger.log("[sync-events] delete check: checked " + processed + " of " + rec.length +
             ", reported " + reported + ", to retry " + retry);
}

// ============================================================================
// 2. SENT MAIL
// ============================================================================

function _ombEmailOf_(from) {
  var s = String(from || "");
  var m = /<([^>]+)>/.exec(s);
  return (m ? m[1] : s).trim().toLowerCase();
}

function _ombSentAt_(date) {
  return Utilities.formatDate(date, "UTC", "yyyy-MM-dd'T'HH:mm:ss'Z'");
}

function _ombInReplyTo_(msg) {
  try {
    var h = String(msg.getHeader("In-Reply-To") || "").trim();
    if (!h) return "";
    var m = /<([^>]+)>/.exec(h);
    return (m ? m[1] : h).trim();
  } catch (e) {
    return "";
  }
}

function _ombReportSent_(ctx) {
  var cfg = SYNC_EVENTS_CONFIG;
  var props = PropertiesService.getUserProperties();
  var last = Number(props.getProperty(SYNC_EVENTS_KEYS.SENT_LAST)) || 0;
  if (!last) {
    // First run: start from now, do not replay the Sent folder.
    props.setProperty(SYNC_EVENTS_KEYS.SENT_LAST, String(ctx.start));
    Logger.log("[sync-events] sent mail: first run, starting from now");
    return;
  }

  var me = {};
  me[String(ctx.userId).toLowerCase()] = true;
  try {
    (GmailApp.getAliases() || []).forEach(function (a) { me[String(a).toLowerCase()] = true; });
  } catch (ae) { /* aliases unavailable; own address only */ }

  var from = last - cfg.SENT_OVERLAP_MS;
  // after: is documented with day granularity (yyyy/mm/dd) and the day boundary's
  // timezone is not documented, so step back one extra day and filter exactly below.
  var query = "in:sent after:" + Utilities.formatDate(new Date(from - 86400000), "UTC", "yyyy/MM/dd");

  var items = [];
  var seen = {};
  var truncated = false;
  var oldestThreadLast = Infinity;
  for (var page = 0; page < cfg.SENT_SEARCH_MAX_PAGES; page++) {
    if (Date.now() > ctx.deadline) { truncated = true; break; }
    var threads = GmailApp.search(query, page * cfg.SENT_SEARCH_PAGE, cfg.SENT_SEARCH_PAGE);
    for (var t = 0; t < threads.length; t++) {
      var thread = threads[t];
      var tLast = thread.getLastMessageDate().getTime();
      if (tLast < oldestThreadLast) oldestThreadLast = tLast;
      var msgs = thread.getMessages();
      var canonical = null;
      for (var k = 0; k < msgs.length; k++) {
        var m = msgs[k];
        var when = m.getDate().getTime();
        if (when < from) continue;
        if (m.isDraft() || m.isInTrash()) continue;
        if (!me[_ombEmailOf_(m.getFrom())]) continue;
        var id = m.getId();
        if (seen[id]) continue;
        if (typeof shouldFilterMessage === "function" && shouldFilterMessage(m)) continue;
        if (canonical === null) canonical = getCanonicalThreadId(thread);
        seen[id] = true;
        var item = {
          thread_id: canonical,
          // The monitor and label paths file the thread under Gmail's hex id.
          alt_thread_ids: [thread.getId()],
          message_id: id,
          sent_at: _ombSentAt_(m.getDate()),
          body: String(m.getPlainBody() || "").substring(0, cfg.SENT_BODY_MAX_CHARS)
        };
        var irt = _ombInReplyTo_(m);
        if (irt) item.in_reply_to = irt;
        items.push({ when: when, item: item });
      }
    }
    if (threads.length < cfg.SENT_SEARCH_PAGE) break;
    if (page === cfg.SENT_SEARCH_MAX_PAGES - 1) truncated = true;
  }

  items.sort(function (a, b) { return a.when - b.when; });
  var capped = items.length > cfg.SENT_MAX_ITEMS_PER_RUN;
  if (capped) items = items.slice(0, cfg.SENT_MAX_ITEMS_PER_RUN);

  var progress = last;   // only ever moves forward, only after a successful call
  var failed = false;
  var sentCount = 0, editedCount = 0, noDraftCount = 0;
  for (var b = 0; b < items.length; b += cfg.SENT_BATCH) {
    if (ctx.stop) { failed = true; break; }
    var batch = items.slice(b, b + cfg.SENT_BATCH);
    var r = _ombSyncPost_(ctx, "/api/drafts/sent", {
      user_id: ctx.userId,
      source: "gmail",
      sent: batch.map(function (x) { return x.item; })
    });
    if (!r.ok) { failed = true; break; }
    progress = Math.max(progress, batch[batch.length - 1].when);
    ((r.data && r.data.results) || []).forEach(function (res) {
      if (res.outcome === "sent") sentCount++;
      else if (res.outcome === "sent_edited") editedCount++;
      else noDraftCount++;
      // The add-on keeps no local "draft pending" note, so there is nothing to
      // clear for outcome sent / sent_edited.
    });
  }

  if (!failed && !capped) {
    if (truncated && oldestThreadLast !== Infinity && oldestThreadLast > last) {
      progress = Math.max(progress, Math.min(oldestThreadLast, ctx.start));
    } else {
      progress = Math.max(progress, ctx.start);
    }
  }
  if (progress > last) props.setProperty(SYNC_EVENTS_KEYS.SENT_LAST, String(progress));
  Logger.log("[sync-events] sent mail: found " + items.length + ", sent " + sentCount +
             ", sent_edited " + editedCount + ", no_draft " + noDraftCount +
             (failed ? ", FAILED (will retry)" : "") + (capped || truncated ? ", more remain" : ""));
}
