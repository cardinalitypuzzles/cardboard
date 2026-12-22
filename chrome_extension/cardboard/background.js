import {
  SESSION_KEYS,
  extractErrorMessage,
  formatErrorBody,
  generateCodeVerifier,
  getStoredConnections,
  isDevOrigin,
  manifestAllowsLocalhost,
  normalizeServerOrigin,
  removeConnection,
  saveConnection,
  setActiveOrigin,
  sha256Hex,
  toOriginMatchPattern,
  updateConnectionMetadata,
} from "./shared.js";

const POLL_INTERVAL_MS = 2500;
const AUTH_POLL_ALARM = "extension-auth-poll";
const CLEAR_BADGE_ALARM = "extension-clear-badge";

let pollTimerId = null;
let exchangeInFlight = null;
let startAuthInFlight = null;
let authGeneration = 0;
let cancelGeneration = 0;
let latestStartSeq = 0;
let connectionLock = Promise.resolve();
let authStateLock = Promise.resolve();

function withConnectionLock(fn) {
  const next = connectionLock.then(fn, fn);
  connectionLock = next.catch(() => {});
  return next;
}

function withAuthStateLock(fn) {
  const next = authStateLock.then(fn, fn);
  authStateLock = next.catch(() => {});
  return next;
}

function clearPollTimer() {
  if (pollTimerId !== null) {
    clearTimeout(pollTimerId);
    pollTimerId = null;
  }
}

function stopPolling() {
  clearPollTimer();
  if (chrome.alarms) {
    chrome.alarms.clear(AUTH_POLL_ALARM);
  }
}

function ensurePollAlarm() {
  if (chrome.alarms) {
    // Fallback wake-up if Chrome suspends the MV3 service worker mid-login.
    chrome.alarms.create(AUTH_POLL_ALARM, { periodInMinutes: 0.5 });
  }
}

async function getPendingAuth() {
  const data = await chrome.storage.session.get([SESSION_KEYS.PENDING_AUTH]);
  return data[SESSION_KEYS.PENDING_AUTH] || null;
}

async function clearPendingAuthUnlocked(
  errorMessage = null,
  { isCancel = false } = {}
) {
  authGeneration += 1;
  if (isCancel) {
    cancelGeneration += 1;
    startAuthInFlight = null;
  }
  exchangeInFlight = null;
  stopPolling();
  await chrome.storage.session.remove([SESSION_KEYS.PENDING_AUTH]);
  if (errorMessage) {
    await chrome.storage.session.set({
      [SESSION_KEYS.LAST_AUTH_ERROR]: errorMessage,
    });
  } else {
    await chrome.storage.session.remove([SESSION_KEYS.LAST_AUTH_ERROR]);
  }
}

function clearPendingAuth(errorMessage = null, options = {}) {
  return withAuthStateLock(() =>
    clearPendingAuthUnlocked(errorMessage, options)
  );
}

function parseRetryAfterMs(response) {
  const header = response.headers.get("Retry-After");
  if (header) {
    const seconds = Number(header);
    if (Number.isFinite(seconds) && seconds > 0) {
      return Math.min(Math.max(seconds * 1000, POLL_INTERVAL_MS), 60000);
    }
  }
  return 5000;
}

async function doExchangePendingAuth() {
  const gen = authGeneration;
  const pending = await getPendingAuth();
  if (!pending) {
    stopPolling();
    return { status: "idle" };
  }

  const isCurrent = async () =>
    gen === authGeneration &&
    (await getPendingAuth())?.sessionId === pending.sessionId;

  if (Date.now() >= pending.expiresAt) {
    await withAuthStateLock(async () => {
      if (await isCurrent()) {
        await clearPendingAuthUnlocked(
          "Authorization timed out. Please try again."
        );
      }
    });
    return { status: "expired" };
  }

  let response;
  try {
    response = await fetch(`${pending.origin}/api/v1/auth/extension/exchange`, {
      method: "POST",
      mode: "cors",
      credentials: "omit",
      redirect: "error",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        session_id: pending.sessionId,
        code_verifier: pending.codeVerifier,
      }),
    });
  } catch {
    return (await isCurrent())
      ? { status: "pending", retryAfterMs: POLL_INTERVAL_MS }
      : { status: "stale" };
  }

  if (!(await isCurrent())) {
    return { status: "stale" };
  }

  if (response.status === 202) {
    return { status: "pending", retryAfterMs: POLL_INTERVAL_MS };
  }

  if (response.status === 429 || response.status >= 500) {
    return { status: "pending", retryAfterMs: parseRetryAfterMs(response) };
  }

  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }

  if (!(await isCurrent())) {
    return { status: "stale" };
  }

  if (
    response.ok &&
    data &&
    data.status === "approved" &&
    typeof data.token === "string"
  ) {
    return withAuthStateLock(async () => {
      if (!(await isCurrent())) {
        return { status: "stale" };
      }
      await withConnectionLock(() =>
        saveConnection(pending.origin, {
          token: data.token,
          expiresAt: data.expires_at || null,
          user: data.user || null,
        })
      );
      await clearPendingAuthUnlocked();
      chrome.action.setBadgeText({ text: "OK" });
      chrome.action.setBadgeBackgroundColor({ color: "#198754" });
      if (chrome.alarms) {
        chrome.alarms.create(CLEAR_BADGE_ALARM, { delayInMinutes: 0.5 });
      }
      return { status: "approved", origin: pending.origin };
    });
  }

  const errorMessage = formatErrorBody(data, response.status);
  return withAuthStateLock(async () => {
    if (!(await isCurrent())) {
      return { status: "stale" };
    }
    await clearPendingAuthUnlocked(errorMessage);
    return { status: "error", error: errorMessage };
  });
}

function exchangePendingAuth() {
  if (exchangeInFlight) {
    return exchangeInFlight;
  }
  const gen = authGeneration;
  const promise = doExchangePendingAuth().finally(() => {
    if (gen === authGeneration && exchangeInFlight === promise) {
      exchangeInFlight = null;
    }
  });
  exchangeInFlight = promise;
  return promise;
}

function scheduleNextPoll(delayMs = POLL_INTERVAL_MS) {
  clearPollTimer();
  pollTimerId = setTimeout(async () => {
    pollTimerId = null;
    const result = await exchangePendingAuth();
    if (result.status === "pending") {
      scheduleNextPoll(result.retryAfterMs || POLL_INTERVAL_MS);
    }
  }, delayMs);
}

if (chrome.alarms) {
  chrome.alarms.onAlarm.addListener(async (alarm) => {
    if (alarm.name === CLEAR_BADGE_ALARM) {
      chrome.action.setBadgeText({ text: "" });
      return;
    }
    if (alarm.name !== AUTH_POLL_ALARM) {
      return;
    }
    const result = await exchangePendingAuth();
    if (result.status === "pending") {
      scheduleNextPoll(result.retryAfterMs || POLL_INTERVAL_MS);
    }
  });
}

async function startAuthFlow(rawOrigin, { openActiveTab = false } = {}) {
  const startSeq = ++latestStartSeq;
  const cancelCountAtStart = cancelGeneration;
  const origin = normalizeServerOrigin(rawOrigin);
  if (isDevOrigin(origin) && !manifestAllowsLocalhost()) {
    throw new Error(
      "Localhost servers are disabled in the production build. Use the dev build for localhost testing."
    );
  }

  const codeVerifier = generateCodeVerifier();
  const verifierHash = await sha256Hex(codeVerifier);
  const manifest = chrome.runtime.getManifest();

  const response = await fetch(`${origin}/api/v1/auth/extension/start`, {
    method: "POST",
    mode: "cors",
    credentials: "omit",
    redirect: "error",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      verifier_hash: verifierHash,
      client_name: manifest.name || "Cardboard",
    }),
  });

  if (!response.ok) {
    throw new Error(await extractErrorMessage(response));
  }

  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error("Server returned a non-JSON authorization response.");
  }

  if (
    typeof data.session_id !== "string" ||
    typeof data.user_code !== "string" ||
    typeof data.authorize_url !== "string"
  ) {
    throw new Error("Server returned an unexpected authorization response.");
  }

  // Ensure the server-provided authorize URL points strictly to the same origin
  // and expected authorization path without embedded credentials.
  let parsedAuthUrl;
  try {
    parsedAuthUrl = new URL(data.authorize_url);
  } catch {
    throw new Error("Server returned an invalid authorization URL.");
  }
  if (
    parsedAuthUrl.origin !== origin ||
    parsedAuthUrl.username ||
    parsedAuthUrl.password ||
    !parsedAuthUrl.pathname.startsWith("/accounts/extension-auth/")
  ) {
    throw new Error("Authorization URL validation failed.");
  }

  const expiresInSeconds =
    typeof data.expires_in === "number" && data.expires_in > 0
      ? data.expires_in
      : 300;
  const pending = {
    origin,
    sessionId: data.session_id,
    codeVerifier,
    userCode: data.user_code,
    authorizeUrl: parsedAuthUrl.href,
    tabId: null,
    expiresAt: Date.now() + expiresInSeconds * 1000,
  };

  const gen = await withAuthStateLock(async () => {
    if (
      startSeq !== latestStartSeq ||
      cancelGeneration !== cancelCountAtStart
    ) {
      throw new Error("Authorization request was superseded.");
    }
    const nextGen = ++authGeneration;
    exchangeInFlight = null;
    stopPolling();
    await chrome.storage.session.remove([
      SESSION_KEYS.LAST_AUTH_ERROR,
      SESSION_KEYS.PENDING_PERMISSION_ORIGIN,
    ]);
    await chrome.storage.session.set({ [SESSION_KEYS.PENDING_AUTH]: pending });
    // Start polling and register the wake-up alarm before opening any tab.
    ensurePollAlarm();
    scheduleNextPoll();
    return nextGen;
  });

  if (gen !== authGeneration) {
    throw new Error("Authorization request was superseded.");
  }

  const tab = await chrome.tabs.create({
    url: parsedAuthUrl.href,
    active: openActiveTab,
  });
  if (tab && typeof tab.id === "number") {
    await withAuthStateLock(async () => {
      if (
        gen === authGeneration &&
        (await getPendingAuth())?.sessionId === pending.sessionId
      ) {
        pending.tabId = tab.id;
        await chrome.storage.session.set({
          [SESSION_KEYS.PENDING_AUTH]: pending,
        });
      }
    });
  }

  return {
    origin,
    userCode: pending.userCode,
    authorizeUrl: pending.authorizeUrl,
    tabId: pending.tabId,
    expiresAt: pending.expiresAt,
  };
}

function handleStartAuth(rawOrigin, options = {}) {
  const origin = normalizeServerOrigin(rawOrigin);
  if (startAuthInFlight && startAuthInFlight.origin === origin) {
    return startAuthInFlight.promise;
  }
  const promise = startAuthFlow(origin, options).finally(() => {
    if (startAuthInFlight?.promise === promise) {
      startAuthInFlight = null;
    }
  });
  startAuthInFlight = { origin, promise };
  return promise;
}

async function handleFocusAuthTab() {
  const gen = authGeneration;
  const pending = await getPendingAuth();
  if (!pending) {
    return { focused: false };
  }
  if (typeof pending.tabId === "number") {
    try {
      await chrome.tabs.update(pending.tabId, { active: true });
      return { focused: true };
    } catch {
      // Tab was closed; open a fresh one below.
    }
  }
  const tab = await chrome.tabs.create({
    url: pending.authorizeUrl,
    active: true,
  });
  if (tab && typeof tab.id === "number") {
    await withAuthStateLock(async () => {
      if (
        gen === authGeneration &&
        (await getPendingAuth())?.sessionId === pending.sessionId
      ) {
        pending.tabId = tab.id;
        await chrome.storage.session.set({
          [SESSION_KEYS.PENDING_AUTH]: pending,
        });
      }
    });
  }
  return { focused: true };
}

async function maybeRemoveOptionalHostPermission(origin) {
  const pattern = toOriginMatchPattern(origin);
  const manifest = chrome.runtime.getManifest();
  const staticPatterns = new Set(manifest.host_permissions || []);
  if (staticPatterns.has(pattern)) {
    return;
  }

  const { connections } = await getStoredConnections();
  const stillNeeded = Object.keys(connections).some((otherOrigin) => {
    try {
      return toOriginMatchPattern(otherOrigin) === pattern;
    } catch {
      return false;
    }
  });
  if (stillNeeded) {
    return;
  }

  try {
    await chrome.permissions.remove({ origins: [pattern] });
  } catch {
    // Ignore permission removal failures.
  }
}

async function handleDisconnect(rawOrigin, expectedToken) {
  const origin = normalizeServerOrigin(rawOrigin);
  const { connections } = await getStoredConnections();
  const tokenToRevoke =
    expectedToken !== undefined ? expectedToken : connections[origin]?.token;

  if (tokenToRevoke) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 3000);
    try {
      await fetch(`${origin}/api/v1/auth/extension/revoke`, {
        method: "POST",
        mode: "cors",
        credentials: "omit",
        redirect: "error",
        signal: controller.signal,
        headers: {
          Authorization: `Bearer ${tokenToRevoke}`,
        },
      });
    } catch {
      // Best-effort server revocation; always clear matching local token.
    } finally {
      clearTimeout(timeoutId);
    }
  }

  await withConnectionLock(async () => {
    const removed = await removeConnection(
      origin,
      tokenToRevoke !== undefined ? { expectedToken: tokenToRevoke } : {}
    );
    if (removed) {
      await maybeRemoveOptionalHostPermission(origin);
    }
  });
  return { disconnected: true };
}

// Resume auth automatically if chrome.permissions.request() closed the popup.
if (chrome.permissions && chrome.permissions.onAdded) {
  chrome.permissions.onAdded.addListener(async (permissions) => {
    const addedOrigins = permissions?.origins || [];
    if (addedOrigins.length === 0) {
      return;
    }
    const data = await chrome.storage.session.get([
      SESSION_KEYS.PENDING_PERMISSION_ORIGIN,
    ]);
    const pendingOrigin = data[SESSION_KEYS.PENDING_PERMISSION_ORIGIN];
    if (!pendingOrigin) {
      return;
    }
    let pattern;
    try {
      pattern = toOriginMatchPattern(pendingOrigin);
    } catch {
      await chrome.storage.session.remove([
        SESSION_KEYS.PENDING_PERMISSION_ORIGIN,
      ]);
      return;
    }
    if (!addedOrigins.includes(pattern)) {
      return;
    }
    if (chrome.runtime.getContexts) {
      const popups = await chrome.runtime.getContexts({
        contextTypes: ["POPUP"],
      });
      if (popups.length > 0) {
        return;
      }
    }
    await chrome.storage.session.remove([
      SESSION_KEYS.PENDING_PERMISSION_ORIGIN,
    ]);
    try {
      await handleStartAuth(pendingOrigin, { openActiveTab: true });
    } catch (err) {
      await chrome.storage.session.set({
        [SESSION_KEYS.LAST_AUTH_ERROR]:
          err instanceof Error ? err.message : String(err),
      });
    }
  });
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  // Accept messages strictly from our own extension pages.
  if (sender.id !== chrome.runtime.id) {
    sendResponse({ ok: false, error: "Unauthorized sender." });
    return false;
  }

  (async () => {
    try {
      if (message?.type === "START_AUTH") {
        const result = await handleStartAuth(message.origin, {
          openActiveTab: false,
        });
        sendResponse({ ok: true, data: result });
      } else if (message?.type === "FOCUS_AUTH_TAB") {
        const result = await handleFocusAuthTab();
        sendResponse({ ok: true, data: result });
      } else if (message?.type === "POLL_AUTH") {
        const result = await exchangePendingAuth();
        if (result.status === "pending") {
          ensurePollAlarm();
          scheduleNextPoll(result.retryAfterMs || POLL_INTERVAL_MS);
        }
        sendResponse({ ok: true, data: result });
      } else if (message?.type === "CANCEL_AUTH") {
        await clearPendingAuth(null, { isCancel: true });
        sendResponse({ ok: true });
      } else if (message?.type === "DISCONNECT") {
        const result = await handleDisconnect(message.origin, message.token);
        sendResponse({ ok: true, data: result });
      } else if (message?.type === "INVALIDATE_CONNECTION") {
        const removed = await withConnectionLock(async () => {
          const didRemove = await removeConnection(message.origin, {
            expectedToken: message.token,
          });
          if (didRemove) {
            await maybeRemoveOptionalHostPermission(message.origin);
          }
          return didRemove;
        });
        sendResponse({ ok: true, data: { removed } });
      } else if (message?.type === "UPDATE_CONNECTION_METADATA") {
        const updated = await withConnectionLock(() =>
          updateConnectionMetadata(message.origin, message.patch, {
            expectedToken: message.token,
          })
        );
        sendResponse({ ok: true, data: { updated } });
      } else if (message?.type === "SET_ACTIVE_ORIGIN") {
        await withConnectionLock(() => setActiveOrigin(message.origin));
        sendResponse({ ok: true });
      } else {
        sendResponse({ ok: false, error: "Unknown message type." });
      }
    } catch (err) {
      sendResponse({
        ok: false,
        error: err instanceof Error ? err.message : String(err),
      });
    }
  })();

  return true;
});
