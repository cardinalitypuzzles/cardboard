import {
  DEFAULT_DEV_ORIGIN,
  DEFAULT_PROD_ORIGIN,
  SESSION_KEYS,
  STORAGE_KEYS,
  extractErrorMessage,
  getStoredConnections,
  isDevOrigin,
  isGoogleSheetsUrl,
  isSafeHttpUrl,
  isValidId,
  manifestAllowsLocalhost,
  normalizeServerOrigin,
  toOriginMatchPattern,
} from "./shared.js";

const META_TAG_COLOR = "#212529";
const BACKSOLVED_TAG_COLOR = "#198754";

const els = {
  devBadge: document.getElementById("dev_badge"),
  accountBar: document.getElementById("account_bar"),
  accountInfo: document.getElementById("account_info"),
  switchServerButton: document.getElementById("switch_server_button"),
  manageTokensLink: document.getElementById("manage_tokens_link"),
  disconnectButton: document.getElementById("disconnect_button"),
  statusBanner: document.getElementById("status_banner"),
  connectView: document.getElementById("connect_view"),
  savedConnectionsSection: document.getElementById("saved_connections_section"),
  savedConnectionsList: document.getElementById("saved_connections_list"),
  connectForm: document.getElementById("connect_form"),
  serverPreset: document.getElementById("server_preset"),
  localhostPresetOption: document.getElementById("localhost_preset_option"),
  customServerGroup: document.getElementById("custom_server_group"),
  customServerUrl: document.getElementById("custom_server_url"),
  connectButton: document.getElementById("connect_button"),
  cancelSwitchButton: document.getElementById("cancel_switch_button"),
  pendingAuthBox: document.getElementById("pending_auth_box"),
  pendingUserCode: document.getElementById("pending_user_code"),
  openAuthTabButton: document.getElementById("open_auth_tab_button"),
  cancelAuthButton: document.getElementById("cancel_auth_button"),
  mainView: document.getElementById("main_view"),
  huntSelect: document.getElementById("hunt_select"),
  openHuntLink: document.getElementById("open_hunt_link"),
  crossSiteLinks: document.getElementById("cross_site_links"),
  puzzleMessage: document.getElementById("puzzle_message"),
  googleSheetsLink: document.getElementById("google_sheets_link"),
  puzzleLink: document.getElementById("puzzle_link"),
  puzzleForm: document.getElementById("puzzle_form"),
  puzzleFields: document.getElementById("puzzle_fields"),
  puzzleButton: document.getElementById("puzzle_button"),
};

let currentOrigin = null;
let currentToken = null;
let currentHunts = [];
let currentHuntId = null;
let currentSheetsEnabled = true;
let currentTab = null;
let sheetPollTimerId = null;
let viewSeq = 0;
let huntSeq = 0;
let pollSeq = 0;

function stopSheetPolling() {
  pollSeq += 1;
  if (sheetPollTimerId !== null) {
    clearTimeout(sheetPollTimerId);
    sheetPollTimerId = null;
  }
}

function renderAccountInfo(origin, user) {
  const hostLabel = new URL(origin).host;
  const userLabel = user?.name || user?.username || "";
  els.accountInfo.textContent = userLabel
    ? `${userLabel} @ ${hostLabel}`
    : hostLabel;
  els.accountInfo.title = user?.email ? `${user.email} (${origin})` : origin;
}

function showBanner(message, type = "info") {
  if (!message) {
    els.statusBanner.hidden = true;
    els.statusBanner.textContent = "";
    els.statusBanner.className = "status-banner";
    return;
  }
  els.statusBanner.textContent = message;
  els.statusBanner.className = `status-banner ${type}`;
  els.statusBanner.hidden = false;
}

function setSafeHref(anchorEl, url) {
  if (isSafeHttpUrl(url)) {
    anchorEl.href = url;
    return true;
  }
  anchorEl.removeAttribute("href");
  return false;
}

function sendBackgroundMessage(message) {
  return new Promise((resolve, reject) => {
    chrome.runtime.sendMessage(message, (response) => {
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
        return;
      }
      if (!response?.ok) {
        reject(new Error(response?.error || "Extension request failed."));
        return;
      }
      resolve(response.data);
    });
  });
}

class AuthExpiredError extends Error {
  constructor(message, origin) {
    super(message);
    this.name = "AuthExpiredError";
    this.origin = origin;
  }
}

async function apiFetch(
  path,
  options = {},
  { origin = currentOrigin, token = currentToken } = {}
) {
  if (!origin || !token) {
    throw new AuthExpiredError("Not connected to Cardboard.", origin);
  }

  const headers = {
    Authorization: `Bearer ${token}`,
    ...(options.headers || {}),
  };
  if (options.body !== undefined && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }

  const response = await fetch(`${origin}${path}`, {
    ...options,
    mode: "cors",
    credentials: "omit",
    redirect: "error",
    headers,
  });

  if (response.status === 401) {
    await sendBackgroundMessage({
      type: "INVALIDATE_CONNECTION",
      origin,
      token,
    }).catch(() => {});
    throw new AuthExpiredError(
      "Your extension token expired or was revoked. Please reconnect.",
      origin
    );
  }

  if (!response.ok) {
    throw new Error(await extractErrorMessage(response));
  }

  if (response.status === 204) {
    return null;
  }
  return response.json();
}

function normalizeUrlForMatch(rawUrl, { preserveHash = false } = {}) {
  try {
    const u = new URL(rawUrl);
    const keepHash =
      preserveHash || u.hash.startsWith("#/") || u.hash.startsWith("#!");
    if (!keepHash) {
      u.hash = "";
    }
    const pathname = u.pathname.replace(/\/+$/, "") || "/";
    return `${u.origin}${pathname}${u.search}${u.hash}`;
  } catch {
    return rawUrl;
  }
}

function escapeRegex(str) {
  return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function matchesSheetTitle(tabTitle, puzzleName) {
  const exactSuffix = `${puzzleName} - Google Sheets`;
  if (tabTitle === exactSuffix) {
    return true;
  }
  const pattern = new RegExp(
    `^\\[(?:SOLVED|BACKSOLVED): [^\\]]+\\] ${escapeRegex(
      puzzleName
    )} - Google Sheets$`
  );
  return pattern.test(tabTitle);
}

function findMatchingPuzzle(puzzles, tab) {
  if (!tab || !isSafeHttpUrl(tab.url)) {
    return { puzzle: null, fromSheet: false };
  }

  for (const puzzle of puzzles) {
    if (puzzle.url === tab.url) {
      return { puzzle, fromSheet: false };
    }
  }

  for (const puzzle of puzzles) {
    let puzzleHasHash = false;
    try {
      puzzleHasHash = Boolean(new URL(puzzle.url).hash);
    } catch {
      puzzleHasHash = false;
    }
    if (
      normalizeUrlForMatch(puzzle.url, { preserveHash: puzzleHasHash }) ===
      normalizeUrlForMatch(tab.url, { preserveHash: puzzleHasHash })
    ) {
      return { puzzle, fromSheet: false };
    }
  }

  if (isGoogleSheetsUrl(tab.url) && typeof tab.title === "string") {
    // Prefer longest puzzle name first to avoid substring collisions.
    const sorted = [...puzzles].sort((a, b) => b.name.length - a.name.length);
    for (const puzzle of sorted) {
      if (matchesSheetTitle(tab.title, puzzle.name)) {
        return { puzzle, fromSheet: true };
      }
    }
  }

  return { puzzle: null, fromSheet: false };
}

function populateMetaDropdown(selectEl, metas) {
  for (const meta of metas) {
    const option = document.createElement("option");
    option.text = meta;
    option.value = meta;
    selectEl.add(option);
  }
}

function setTextInputValue(el, str) {
  const maxlength = Number(el.getAttribute("maxlength"));
  el.value = maxlength > 0 ? str.substring(0, maxlength) : str;
}

function sanitizeAnswer(answer) {
  return answer.replace(/\s+/g, "").toUpperCase();
}

function resetPuzzleForm() {
  stopSheetPolling();
  els.puzzleFields.replaceChildren();
  els.puzzleForm.onsubmit = null;
  els.puzzleForm.hidden = true;
  els.crossSiteLinks.hidden = true;
  els.googleSheetsLink.hidden = true;
  els.puzzleLink.hidden = true;
  els.puzzleMessage.textContent = "";
}

function renderExistingPuzzle(
  puzzle,
  metas,
  { fromSheet, origin, token, huntId }
) {
  const template = document.getElementById("existing_puzzle_template");
  const fragment = template.content.cloneNode(true);

  els.crossSiteLinks.hidden = false;
  if (fromSheet) {
    if (setSafeHref(els.puzzleLink, puzzle.url)) {
      els.puzzleMessage.textContent = "Puzzle already exists:";
      els.puzzleLink.hidden = false;
    } else {
      els.puzzleMessage.textContent = "Puzzle already exists.";
    }
  } else if (puzzle.has_sheet && isValidId(puzzle.id)) {
    if (setSafeHref(els.googleSheetsLink, `${origin}/puzzles/s/${puzzle.id}`)) {
      els.puzzleMessage.textContent = "Puzzle already exists:";
      els.googleSheetsLink.hidden = false;
    } else {
      els.puzzleMessage.textContent = "Puzzle already exists.";
    }
  } else {
    els.puzzleMessage.textContent = currentSheetsEnabled
      ? "Puzzle already exists, but the sheet is still being created. Reopen shortly."
      : "Puzzle already exists.";
  }

  const statusDropdown = fragment.querySelector(".puzzle_status");
  if (
    typeof puzzle.status === "string" &&
    puzzle.status &&
    !Array.from(statusDropdown.options).some((o) => o.value === puzzle.status)
  ) {
    const statusOpt = document.createElement("option");
    statusOpt.text = puzzle.status;
    statusOpt.value = puzzle.status;
    statusDropdown.add(statusOpt);
  }
  statusDropdown.value = puzzle.status;

  const metaDropdown = fragment.querySelector(".puzzle_meta");
  const assignableMetas = metas.filter((m) => m !== puzzle.name);
  populateMetaDropdown(metaDropdown, assignableMetas);

  const nonSelfMetaTags = (puzzle.tags || []).filter(
    (tag) => tag.is_meta && tag.name !== puzzle.name
  );
  const initialMetaTag =
    nonSelfMetaTags.length === 1 ? nonSelfMetaTags[0] : null;
  if (nonSelfMetaTags.length > 0) {
    metaDropdown.value = nonSelfMetaTags[0].name;
  }

  let backsolvedTagId = null;
  for (const tag of puzzle.tags || []) {
    if (
      typeof tag.name === "string" &&
      tag.name.toLowerCase() === "backsolved"
    ) {
      fragment.querySelector("#is_backsolved").checked = true;
      backsolvedTagId = tag.id;
    }
  }

  const existingAnswers = new Set();
  for (const guess of puzzle.guesses || []) {
    if (guess.text !== undefined && guess.text !== null) {
      fragment.querySelector(".puzzle_answer").value = guess.text;
      existingAnswers.add(sanitizeAnswer(String(guess.text)));
    }
  }
  if (typeof puzzle.notes === "string") {
    fragment.querySelector(".puzzle_notes").value = puzzle.notes;
  }

  els.puzzleFields.replaceChildren(fragment);
  els.puzzleButton.textContent = "Save Changes";
  els.puzzleButton.disabled = false;
  els.puzzleForm.hidden = false;

  els.puzzleForm.onsubmit = async (e) => {
    e.preventDefault();
    showBanner(null);
    if (!isValidId(puzzle.id) || !isValidId(huntId)) {
      showBanner("Invalid puzzle or hunt ID.", "error");
      return;
    }

    let expectedHuntSeq = huntSeq;
    const activeViewSeq = viewSeq;
    const isStale = () =>
      expectedHuntSeq !== huntSeq || activeViewSeq !== viewSeq;
    els.puzzleButton.disabled = true;
    els.puzzleButton.textContent = "Saving...";

    const reqCtx = { origin, token };
    const operations = [];

    const newNotes = document.getElementById("puzzle_notes").value;
    if (newNotes !== (puzzle.notes || "")) {
      operations.push(() =>
        apiFetch(
          `/api/v1/puzzles/${puzzle.id}/notes`,
          {
            method: "POST",
            body: JSON.stringify({ text: newNotes }),
          },
          reqCtx
        )
      );
    }

    const selectedMeta = document.getElementById("puzzle_meta").value;
    const alreadyHasSelectedMeta = nonSelfMetaTags.some(
      (tag) => tag.name === selectedMeta
    );
    // Add the replacement meta before deleting the old one so a rejected
    // replacement (e.g. cycle) leaves the existing assignment intact.
    if (selectedMeta !== "" && !alreadyHasSelectedMeta) {
      operations.push(() =>
        apiFetch(
          `/api/v1/puzzles/${puzzle.id}/tags`,
          {
            method: "POST",
            body: JSON.stringify({
              name: selectedMeta,
              color: META_TAG_COLOR,
            }),
          },
          reqCtx
        )
      );
    }
    if (
      initialMetaTag &&
      isValidId(initialMetaTag.id) &&
      selectedMeta !== initialMetaTag.name
    ) {
      operations.push(() =>
        apiFetch(
          `/api/v1/puzzles/${puzzle.id}/tags/${initialMetaTag.id}`,
          { method: "DELETE" },
          reqCtx
        )
      );
    }

    const rawAnswer = document.getElementById("puzzle_answer").value.trim();
    const normalizedAnswer = sanitizeAnswer(rawAnswer);
    const submittingNewAnswer =
      normalizedAnswer !== "" && !existingAnswers.has(normalizedAnswer);
    if (submittingNewAnswer) {
      operations.push(() =>
        apiFetch(
          `/api/v1/puzzles/${puzzle.id}/answers`,
          {
            method: "POST",
            body: JSON.stringify({ text: rawAnswer }),
          },
          reqCtx
        )
      );
    }

    const isBacksolved = document.getElementById("is_backsolved").checked;
    if (isBacksolved && backsolvedTagId === null) {
      operations.push(() =>
        apiFetch(
          `/api/v1/puzzles/${puzzle.id}/tags`,
          {
            method: "POST",
            body: JSON.stringify({
              name: "Backsolved",
              color: BACKSOLVED_TAG_COLOR,
            }),
          },
          reqCtx
        )
      );
    } else if (!isBacksolved && isValidId(backsolvedTagId)) {
      operations.push(() =>
        apiFetch(
          `/api/v1/puzzles/${puzzle.id}/tags/${backsolvedTagId}`,
          { method: "DELETE" },
          reqCtx
        )
      );
    }

    // Skip PATCH status if a new answer is being submitted (POST /answers updates status).
    const newStatus = document.getElementById("puzzle_status").value;
    if (!submittingNewAnswer && newStatus && puzzle.status !== newStatus) {
      operations.push(() =>
        apiFetch(
          `/api/v1/hunts/${huntId}/puzzles/${puzzle.id}`,
          {
            method: "PATCH",
            body: JSON.stringify({ status: newStatus }),
          },
          reqCtx
        )
      );
    }

    if (operations.length === 0) {
      showBanner("No changes to save.", "info");
      els.puzzleButton.disabled = false;
      els.puzzleButton.textContent = "Save Changes";
      return;
    }

    let anySucceeded = false;
    let refreshing = false;
    let refreshed = false;
    try {
      // Execute sequentially so full-row Django saves do not clobber each other.
      // Let all queued writes finish even if the user switches views mid-save.
      for (const runOp of operations) {
        await runOp();
        anySucceeded = true;
      }
      if (isStale()) {
        return;
      }
      refreshing = true;
      const refreshPromise = loadHuntPuzzles(huntId);
      expectedHuntSeq = huntSeq;
      await refreshPromise;
      refreshed = true;
      if (!isStale()) {
        showBanner("Puzzle updated.", "success");
      }
    } catch (err) {
      if (isStale()) {
        return;
      }
      if (!refreshing && anySucceeded && !(err instanceof AuthExpiredError)) {
        refreshing = true;
        try {
          const refreshPromise = loadHuntPuzzles(huntId);
          expectedHuntSeq = huntSeq;
          await refreshPromise;
          refreshed = true;
        } catch {
          // Preserve original error banner below.
        }
      }
      if (isStale()) {
        return;
      }
      await handleError(err);
    } finally {
      if (!refreshed && !isStale()) {
        els.puzzleButton.disabled = false;
        els.puzzleButton.textContent = "Save Changes";
      }
    }
  };
}

function renderNewPuzzle(metas, tab, { origin, token, huntId, hunt }) {
  const template = document.getElementById("new_puzzle_template");
  const fragment = template.content.cloneNode(true);

  fragment.querySelector(".puzzle_url").value = tab.url;
  if (typeof tab.title === "string") {
    setTextInputValue(fragment.querySelector(".puzzle_name"), tab.title);
  }
  const createChannelsInput = fragment.querySelector("#create_channels");
  createChannelsInput.checked =
    hunt && typeof hunt.create_channel_by_default === "boolean"
      ? hunt.create_channel_by_default
      : true;

  populateMetaDropdown(fragment.querySelector(".puzzle_meta"), metas);

  els.puzzleFields.replaceChildren(fragment);
  els.puzzleButton.textContent = "Add Puzzle";
  els.puzzleButton.disabled = false;
  els.puzzleForm.hidden = false;

  els.puzzleForm.onsubmit = async (e) => {
    e.preventDefault();
    showBanner(null);

    const puzzleUrl = document.getElementById("puzzle_url").value.trim();
    const puzzleName = document.getElementById("puzzle_name").value.trim();
    if (!isSafeHttpUrl(puzzleUrl)) {
      showBanner("Puzzle URL must start with http:// or https://.", "error");
      return;
    }

    const activeHuntSeq = huntSeq;
    const activeViewSeq = viewSeq;
    const isStale = () =>
      activeHuntSeq !== huntSeq || activeViewSeq !== viewSeq;
    els.puzzleButton.disabled = true;
    els.puzzleButton.textContent = "Adding...";

    try {
      const created = await apiFetch(
        `/api/v1/hunts/${huntId}/puzzles`,
        {
          method: "POST",
          body: JSON.stringify({
            create_channels: document.getElementById("create_channels").checked,
            is_meta: document.getElementById("is_meta").checked,
            name: puzzleName,
            url: puzzleUrl,
            assigned_meta: document.getElementById("puzzle_meta").value,
          }),
        },
        { origin, token }
      );
      if (isStale()) {
        return;
      }

      renderExistingPuzzle(created, metas, {
        fromSheet: false,
        origin,
        token,
        huntId,
      });
      showBanner("Puzzle added to Cardboard.", "success");

      if (currentSheetsEnabled && !created.has_sheet && isValidId(created.id)) {
        els.crossSiteLinks.hidden = false;
        els.puzzleMessage.textContent =
          "Puzzle created, waiting for Google Sheet...";
        pollForCreatedSheet(created.id, { origin, token, huntId }, 2000, 15);
      }
    } catch (err) {
      if (isStale()) {
        return;
      }
      els.puzzleButton.disabled = false;
      els.puzzleButton.textContent = "Add Puzzle";
      await handleError(err);
    }
  };
}

function pollForCreatedSheet(
  puzzleId,
  { origin, token, huntId },
  intervalMs,
  maxCalls
) {
  stopSheetPolling();
  const activePollSeq = pollSeq;
  let callCount = 0;

  async function pollOnce() {
    callCount += 1;
    try {
      const puzzle = await apiFetch(
        `/api/v1/hunts/${huntId}/puzzles/${puzzleId}`,
        { method: "GET" },
        { origin, token }
      );
      if (activePollSeq !== pollSeq) {
        return;
      }
      if (puzzle && puzzle.has_sheet && isValidId(puzzle.id)) {
        stopSheetPolling();
        els.crossSiteLinks.hidden = false;
        els.puzzleMessage.textContent = "Puzzle created:";
        if (
          setSafeHref(els.googleSheetsLink, `${origin}/puzzles/s/${puzzle.id}`)
        ) {
          els.googleSheetsLink.hidden = false;
        }
        return;
      }
    } catch (err) {
      if (activePollSeq !== pollSeq) {
        return;
      }
      stopSheetPolling();
      if (err instanceof AuthExpiredError) {
        await handleError(err);
      } else {
        els.puzzleMessage.textContent =
          "Puzzle created (check Cardboard for sheet status).";
      }
      return;
    }

    if (activePollSeq !== pollSeq) {
      return;
    }
    if (callCount >= maxCalls) {
      stopSheetPolling();
      els.puzzleMessage.textContent =
        "Puzzle created (sheet is still being generated).";
      return;
    }
    sheetPollTimerId = setTimeout(pollOnce, intervalMs);
  }

  sheetPollTimerId = setTimeout(pollOnce, intervalMs);
}

async function loadHuntPuzzles(huntId) {
  const activeHuntSeq = ++huntSeq;
  const origin = currentOrigin;
  const token = currentToken;

  resetPuzzleForm();
  if (!isValidId(huntId)) {
    return;
  }

  const hunt = currentHunts.find((h) => String(h.id) === String(huntId));
  if (
    hunt &&
    setSafeHref(
      els.openHuntLink,
      `${origin}/hunts/${encodeURIComponent(hunt.slug)}/`
    )
  ) {
    els.openHuntLink.hidden = false;
  } else {
    els.openHuntLink.hidden = true;
  }

  if (!currentTab || !isSafeHttpUrl(currentTab.url)) {
    showBanner(
      "Open a puzzle webpage (http/https) to add or edit it in Cardboard.",
      "info"
    );
    return;
  }

  const puzzles = await apiFetch(
    `/api/v1/hunts/${huntId}/puzzles`,
    { method: "GET" },
    { origin, token }
  );
  if (activeHuntSeq !== huntSeq || origin !== currentOrigin) {
    return;
  }
  if (!Array.isArray(puzzles)) {
    throw new Error("Unexpected response from Cardboard puzzles API.");
  }

  const metas = puzzles.filter((p) => p.is_meta).map((p) => p.name);
  const { puzzle, fromSheet } = findMatchingPuzzle(puzzles, currentTab);

  if (puzzle) {
    renderExistingPuzzle(puzzle, metas, { fromSheet, origin, token, huntId });
  } else {
    renderNewPuzzle(metas, currentTab, { origin, token, huntId, hunt });
  }
}

async function showConnectView({ allowBack = false } = {}) {
  const activeViewSeq = ++viewSeq;
  stopSheetPolling();
  els.mainView.hidden = true;
  els.accountBar.hidden = true;
  els.devBadge.hidden = true;
  els.connectView.hidden = false;
  els.cancelSwitchButton.hidden = !allowBack;

  const allowsLocalhost = manifestAllowsLocalhost();
  if (!allowsLocalhost && els.localhostPresetOption) {
    if (els.serverPreset.value === DEFAULT_DEV_ORIGIN) {
      els.serverPreset.value = DEFAULT_PROD_ORIGIN;
    }
    els.localhostPresetOption.disabled = true;
    els.localhostPresetOption.remove();
  }

  const { connections } = await getStoredConnections();
  if (activeViewSeq !== viewSeq) {
    return;
  }
  const origins = Object.keys(connections);
  els.savedConnectionsList.replaceChildren();
  if (origins.length > 0) {
    els.savedConnectionsSection.hidden = false;
    for (const origin of origins) {
      const conn = connections[origin];
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "saved-connection-btn";
      const label = document.createElement("span");
      label.textContent = new URL(origin).host;
      const meta = document.createElement("span");
      meta.textContent = conn.user?.email || conn.user?.username || "Connected";
      btn.append(label, meta);
      btn.addEventListener("click", async () => {
        showBanner(null);
        await sendBackgroundMessage({ type: "SET_ACTIVE_ORIGIN", origin });
        await showMainView();
      });
      els.savedConnectionsList.append(btn);
    }
  } else {
    els.savedConnectionsSection.hidden = true;
  }

  const sessionData = await chrome.storage.session.get([
    SESSION_KEYS.PENDING_AUTH,
    SESSION_KEYS.LAST_AUTH_ERROR,
  ]);
  if (activeViewSeq !== viewSeq) {
    return;
  }
  const pending = sessionData[SESSION_KEYS.PENDING_AUTH];
  if (pending && Date.now() < pending.expiresAt) {
    els.pendingAuthBox.hidden = false;
    els.pendingUserCode.textContent = pending.userCode;
    // Ask background worker to poll immediately in case user already approved.
    sendBackgroundMessage({ type: "POLL_AUTH" }).catch(() => {});
  } else {
    els.pendingAuthBox.hidden = true;
    if (pending) {
      // Clear expired pending session and fallback alarm promptly.
      sendBackgroundMessage({ type: "POLL_AUTH" }).catch(() => {});
    }
    if (sessionData[SESSION_KEYS.LAST_AUTH_ERROR]) {
      showBanner(sessionData[SESSION_KEYS.LAST_AUTH_ERROR], "error");
      await chrome.storage.session.remove([SESSION_KEYS.LAST_AUTH_ERROR]);
    }
  }
}

async function showMainView() {
  const activeViewSeq = ++viewSeq;
  resetPuzzleForm();
  els.huntSelect.replaceChildren();
  els.openHuntLink.hidden = true;

  const { activeOrigin, connections } = await getStoredConnections();
  if (activeViewSeq !== viewSeq) {
    return;
  }
  if (!activeOrigin || !connections[activeOrigin]) {
    currentOrigin = null;
    currentToken = null;
    await showConnectView({ allowBack: false });
    return;
  }

  const origin = activeOrigin;
  const conn = connections[origin];
  const token = conn.token;
  currentOrigin = origin;
  currentToken = token;

  els.connectView.hidden = true;
  els.mainView.hidden = false;
  els.accountBar.hidden = false;
  els.devBadge.hidden = !isDevOrigin(origin);

  renderAccountInfo(origin, conn.user);
  setSafeHref(els.manageTokensLink, `${origin}/accounts/extension-tokens/`);

  try {
    const data = await apiFetch(
      "/api/v1/hunts",
      { method: "GET" },
      { origin, token }
    );
    if (activeViewSeq !== viewSeq) {
      return;
    }

    const metadata = data.metadata || {};
    currentHunts = Array.isArray(data.hunts) ? data.hunts : [];
    currentSheetsEnabled =
      typeof metadata.sheets_enabled === "boolean"
        ? metadata.sheets_enabled
        : true;

    if (metadata.user) {
      await sendBackgroundMessage({
        type: "UPDATE_CONNECTION_METADATA",
        origin,
        token,
        patch: { user: metadata.user },
      }).catch(() => {});
      renderAccountInfo(origin, metadata.user);
    }

    els.huntSelect.replaceChildren();
    if (currentHunts.length === 0) {
      resetPuzzleForm();
      els.openHuntLink.hidden = true;
      showBanner("You do not have access to any hunts on this server.", "info");
      return;
    }

    for (const hunt of currentHunts) {
      const option = document.createElement("option");
      option.value = String(hunt.id);
      option.textContent = hunt.active ? hunt.name : `${hunt.name} (archived)`;
      els.huntSelect.add(option);
    }

    const accessibleIds = new Set(currentHunts.map((h) => String(h.id)));
    const preferredIds = [
      conn.huntId,
      metadata.last_accessed_hunt_id,
      currentHunts[0].id,
    ];
    const chosenId = preferredIds.find(
      (id) => isValidId(id) && accessibleIds.has(String(id))
    );
    currentHuntId = Number(chosenId);
    els.huntSelect.value = String(currentHuntId);
    await sendBackgroundMessage({
      type: "UPDATE_CONNECTION_METADATA",
      origin,
      token,
      patch: { huntId: currentHuntId },
    }).catch(() => {});

    await loadHuntPuzzles(currentHuntId);
  } catch (err) {
    if (activeViewSeq !== viewSeq) {
      return;
    }
    await handleError(err);
  }
}

async function handleError(err) {
  if (err instanceof AuthExpiredError) {
    showBanner(err.message, "error");
    await showConnectView({ allowBack: false });
    return;
  }
  showBanner(
    err instanceof Error ? err.message : "An unexpected error occurred.",
    "error"
  );
}

function getSelectedServerUrl() {
  if (els.serverPreset.value === "custom") {
    return els.customServerUrl.value;
  }
  return els.serverPreset.value;
}

els.serverPreset.addEventListener("change", () => {
  const isCustom = els.serverPreset.value === "custom";
  els.customServerGroup.hidden = !isCustom;
  els.customServerUrl.disabled = !isCustom;
});

els.connectForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  showBanner(null);

  let origin;
  try {
    origin = normalizeServerOrigin(getSelectedServerUrl());
  } catch (err) {
    showBanner(err.message, "error");
    return;
  }

  if (isDevOrigin(origin) && !manifestAllowsLocalhost()) {
    showBanner(
      "Localhost servers are disabled in the production build. Use the dev build for localhost testing.",
      "error"
    );
    return;
  }

  els.connectButton.disabled = true;
  els.connectButton.textContent = "Connecting...";

  try {
    // Store intended origin without awaiting before permissions.request() so we
    // keep the user gesture and let background.js resume if the prompt closes
    // this popup.
    chrome.storage.session.set({
      [SESSION_KEYS.PENDING_PERMISSION_ORIGIN]: origin,
    });
    const granted = await chrome.permissions.request({
      origins: [toOriginMatchPattern(origin)],
    });
    if (!granted) {
      showBanner(`Permission to access ${origin} was not granted.`, "error");
      return;
    }

    const pending = await sendBackgroundMessage({
      type: "START_AUTH",
      origin,
    });
    els.pendingAuthBox.hidden = false;
    els.pendingUserCode.textContent = pending.userCode;
  } catch (err) {
    showBanner(
      err instanceof Error ? err.message : "Failed to start authorization.",
      "error"
    );
  } finally {
    await chrome.storage.session.remove([
      SESSION_KEYS.PENDING_PERMISSION_ORIGIN,
    ]);
    els.connectButton.disabled = false;
    els.connectButton.textContent = "Connect to Cardboard";
  }
});

els.openAuthTabButton.addEventListener("click", async () => {
  const code = els.pendingUserCode.textContent?.trim();
  if (code && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(code);
    } catch {
      // Clipboard write may fail if unfocused; still focus the approval tab.
    }
  }
  try {
    await sendBackgroundMessage({ type: "FOCUS_AUTH_TAB" });
  } catch (err) {
    showBanner(
      err instanceof Error ? err.message : "Could not open approval tab.",
      "error"
    );
  }
});

els.cancelAuthButton.addEventListener("click", async () => {
  await sendBackgroundMessage({ type: "CANCEL_AUTH" }).catch(() => {});
  els.pendingAuthBox.hidden = true;
  showBanner(null);
});

els.cancelSwitchButton.addEventListener("click", async () => {
  showBanner(null);
  await showMainView();
});

els.switchServerButton.addEventListener("click", async () => {
  showBanner(null);
  await showConnectView({ allowBack: true });
});

els.disconnectButton.addEventListener("click", async () => {
  if (!currentOrigin || els.disconnectButton.disabled) {
    return;
  }
  els.disconnectButton.disabled = true;
  showBanner(null);
  try {
    await sendBackgroundMessage({
      type: "DISCONNECT",
      origin: currentOrigin,
      token: currentToken,
    });
    currentOrigin = null;
    currentToken = null;
    showBanner("Disconnected from Cardboard.", "info");
    await showMainView();
  } catch (err) {
    await handleError(err);
  } finally {
    els.disconnectButton.disabled = false;
  }
});

els.huntSelect.addEventListener("change", async () => {
  showBanner(null);
  const nextHuntId = Number(els.huntSelect.value);
  if (!isValidId(nextHuntId)) {
    return;
  }
  currentHuntId = nextHuntId;
  await sendBackgroundMessage({
    type: "UPDATE_CONNECTION_METADATA",
    origin: currentOrigin,
    token: currentToken,
    patch: { huntId: currentHuntId },
  }).catch(() => {});
  try {
    await loadHuntPuzzles(currentHuntId);
  } catch (err) {
    await handleError(err);
  }
});

chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName === "local" && changes[STORAGE_KEYS.CONNECTIONS]) {
    const oldConns = changes[STORAGE_KEYS.CONNECTIONS].oldValue || {};
    const newConns = changes[STORAGE_KEYS.CONNECTIONS].newValue || {};
    const addedOrUpdated = Object.keys(newConns).some(
      (origin) =>
        !oldConns[origin] || oldConns[origin].token !== newConns[origin].token
    );
    if (addedOrUpdated && !els.connectView.hidden) {
      showBanner(null);
      showMainView();
    }
  }
  if (areaName === "session" && changes[SESSION_KEYS.LAST_AUTH_ERROR]) {
    const msg = changes[SESSION_KEYS.LAST_AUTH_ERROR].newValue;
    if (msg && !els.connectView.hidden) {
      els.pendingAuthBox.hidden = true;
      showBanner(msg, "error");
      chrome.storage.session.remove([SESSION_KEYS.LAST_AUTH_ERROR]);
    }
  }
});

async function init() {
  chrome.action.setBadgeText({ text: "" });
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  currentTab = tabs[0] || null;

  const sessionData = await chrome.storage.session.get([
    SESSION_KEYS.PENDING_AUTH,
  ]);
  const pending = sessionData[SESSION_KEYS.PENDING_AUTH];
  if (pending && Date.now() < pending.expiresAt) {
    const { activeOrigin } = await getStoredConnections();
    await showConnectView({ allowBack: Boolean(activeOrigin) });
    return;
  }

  await showMainView();
}

init();
