/**
 * omb_fetch.gs — the one way this add-on talks to an OpenMailBot server.
 *
 * Every request to the OpenMailBot server goes through ombFetch(), which adds
 *   Authorization: Bearer <Google identity token>
 * so the server can tell which Google account is calling and hold the request
 * to that one mailbox (see backend/google_identity.py on the server).
 *
 * The token comes from ScriptApp.getIdentityToken(), which needs the "openid"
 * scope in appsscript.json (plus userinfo.email for the email claim). It is a
 * Google-signed OpenID Connect JWT whose "aud" is this script's OAuth client
 * id. It expires, so it is fetched fresh for every request and never stored.
 *
 * Rules:
 * - Call ombFetch() only for OpenMailBot server URLs. Anything else (the S3
 *   config file, Google APIs, other hosts) uses UrlFetchApp.fetch() directly,
 *   so it never sees the token.
 * - As a second guard, the token is only attached to https:// URLs whose host
 *   is not a Google or AWS host. Over plain http it would travel in the clear.
 * - If no token is available (scope not granted, or Apps Script returns null),
 *   the request goes out without it; a server that enforces sign-in answers 401.
 * - The token is never logged.
 */

var OMB_NO_IDENTITY_HOSTS_ = /(^|\.)(google\.com|googleapis\.com|googleusercontent\.com|gstatic\.com|amazonaws\.com)$/i;

/** Host part of an https:// URL, lowercased; null for anything else. */
function _ombHttpsHost_(url) {
  var m = /^https:\/\/(?:[^\/?#@]*@)?(\[[^\]]+\]|[^\/?#:]+)/i.exec(String(url || ""));
  return m ? m[1].toLowerCase() : null;
}

/** The identity token to send to this URL, or null. */
function _ombIdentityTokenFor_(url) {
  var host = _ombHttpsHost_(url);
  if (!host || OMB_NO_IDENTITY_HOSTS_.test(host)) return null;
  try {
    return ScriptApp.getIdentityToken() || null;
  } catch (e) {
    Logger.log("[ombFetch] No Google identity token available: " + e.message);
    return null;
  }
}

/**
 * UrlFetchApp.fetch() for OpenMailBot server URLs, with the identity token
 * added. Same arguments and return value as UrlFetchApp.fetch(url, params).
 */
function ombFetch(url, options) {
  var opts = {};
  var src = options || {};
  for (var k in src) {
    if (Object.prototype.hasOwnProperty.call(src, k)) opts[k] = src[k];
  }
  var headers = {};
  var srcHeaders = src.headers || {};
  for (var h in srcHeaders) {
    if (Object.prototype.hasOwnProperty.call(srcHeaders, h)) headers[h] = srcHeaders[h];
  }

  var hasAuth = Object.keys(headers).some(function (name) { return name.toLowerCase() === "authorization"; });
  if (!hasAuth) {
    var token = _ombIdentityTokenFor_(url);
    if (token) headers["Authorization"] = "Bearer " + token;
  }
  opts.headers = headers;
  return UrlFetchApp.fetch(url, opts);
}

/**
 * Run once from the Apps Script editor to read this deployment's OAuth client
 * id (the token's "aud"), which the server operator puts in
 * GOOGLE_ADDON_CLIENT_IDS. Logs only the audience, never the token.
 */
function showOpenMailBotClientId() {
  var token = ScriptApp.getIdentityToken();
  if (!token) {
    Logger.log("No identity token. Check that appsscript.json lists the openid scope and re-authorize.");
    return null;
  }
  var part = token.split(".")[1];
  part += "====".slice(0, (4 - part.length % 4) % 4);
  var payload = JSON.parse(Utilities.newBlob(Utilities.base64DecodeWebSafe(part)).getDataAsString());
  Logger.log("GOOGLE_ADDON_CLIENT_IDS=" + payload.aud);
  Logger.log("email in token: " + payload.email + " (verified: " + payload.email_verified + ")");
  return payload.aud;
}
