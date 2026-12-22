export const DEFAULT_PROD_ORIGIN = "https://cardboard.rocks";
export const DEFAULT_DEV_ORIGIN = "http://localhost:8000";

export const STORAGE_KEYS = {
  ACTIVE_ORIGIN: "activeOrigin",
  CONNECTIONS: "connections",
};

export const SESSION_KEYS = {
  PENDING_AUTH: "pendingAuth",
  PENDING_PERMISSION_ORIGIN: "pendingPermissionOrigin",
  LAST_AUTH_ERROR: "lastAuthError",
};

const IPV4_LOOPBACK_RE = /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/;
const IPV6_MAPPED_LOOPBACK_RE = /^\[::ffff:(7f[0-9a-f]{2}|127\.)/i;

/**
 * Returns true for any hostname that resolves to a local/loopback interface.
 */
export function isLoopbackHost(hostname) {
  if (typeof hostname !== "string" || !hostname) {
    return false;
  }
  const normalized = hostname.toLowerCase().replace(/\.+$/, "");
  return (
    normalized === "localhost" ||
    normalized.endsWith(".localhost") ||
    IPV4_LOOPBACK_RE.test(normalized) ||
    normalized === "0.0.0.0" ||
    normalized === "[::1]" ||
    normalized === "[::]" ||
    IPV6_MAPPED_LOOPBACK_RE.test(normalized)
  );
}

/**
 * Validate and normalize a Cardboard server URL to its canonical origin.
 * Allows HTTPS for remote hosts, and HTTP strictly for localhost / 127.0.0.1.
 */
export function normalizeServerOrigin(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) {
    throw new Error("Please enter a Cardboard server URL.");
  }

  let parsed;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    throw new Error(
      "Invalid URL. Include https:// (or http://localhost:8000)."
    );
  }

  if (parsed.username || parsed.password) {
    throw new Error("Server URL must not contain embedded credentials.");
  }

  const host = parsed.hostname.toLowerCase();
  if (
    !host ||
    host.startsWith(".") ||
    host.endsWith(".") ||
    host.includes("..")
  ) {
    throw new Error(
      "Invalid URL. Include https:// (or http://localhost:8000)."
    );
  }
  const isSupportedDevHost = host === "localhost" || host === "127.0.0.1";

  if (parsed.protocol === "http:") {
    if (isSupportedDevHost) {
      return parsed.origin;
    }
    throw new Error(
      "HTTPS is required for remote servers. HTTP is only allowed for localhost or 127.0.0.1."
    );
  }

  if (parsed.protocol === "https:") {
    if (isLoopbackHost(host) && !isSupportedDevHost) {
      throw new Error("Use localhost or 127.0.0.1 for local dev servers.");
    }
    return parsed.origin;
  }

  throw new Error(
    "HTTPS is required for remote servers. HTTP is only allowed for localhost or 127.0.0.1."
  );
}

/**
 * Convert an origin into a Chrome host match pattern (which forbids ports).
 */
export function toOriginMatchPattern(origin) {
  const parsed = new URL(origin);
  return `${parsed.protocol}//${parsed.hostname}/*`;
}

export function manifestAllowsLocalhost() {
  const manifest = chrome.runtime.getManifest();
  const patterns = [
    ...(manifest.host_permissions || []),
    ...(manifest.optional_host_permissions || []),
  ];
  return patterns.some((p) => p.startsWith("http://localhost"));
}

export function isSafeHttpUrl(rawUrl) {
  if (typeof rawUrl !== "string") {
    return false;
  }
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === "https:" || parsed.protocol === "http:";
  } catch {
    return false;
  }
}

export function isValidId(id) {
  if (typeof id === "number") {
    return Number.isInteger(id) && id > 0;
  }
  if (typeof id === "string") {
    return /^\d+$/.test(id) && Number(id) > 0;
  }
  return false;
}

export function isGoogleSheetsUrl(rawUrl) {
  if (typeof rawUrl !== "string") {
    return false;
  }
  try {
    const parsed = new URL(rawUrl);
    return (
      parsed.protocol === "https:" &&
      parsed.hostname === "docs.google.com" &&
      parsed.pathname.startsWith("/spreadsheets/")
    );
  } catch {
    return false;
  }
}

export function isDevOrigin(origin) {
  try {
    return isLoopbackHost(new URL(origin).hostname);
  } catch {
    return false;
  }
}

export function generateCodeVerifier() {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  let binary = "";
  for (const b of bytes) {
    binary += String.fromCharCode(b);
  }
  return btoa(binary)
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

export async function sha256Hex(input) {
  const encoded = new TextEncoder().encode(input);
  const digest = await crypto.subtle.digest("SHA-256", encoded);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

export async function getStoredConnections() {
  const data = await chrome.storage.local.get([
    STORAGE_KEYS.ACTIVE_ORIGIN,
    STORAGE_KEYS.CONNECTIONS,
  ]);
  const rawConnections =
    data[STORAGE_KEYS.CONNECTIONS] &&
    typeof data[STORAGE_KEYS.CONNECTIONS] === "object"
      ? data[STORAGE_KEYS.CONNECTIONS]
      : {};

  // Drop any corrupted entries whose keys are not valid origins.
  const connections = {};
  for (const [origin, conn] of Object.entries(rawConnections)) {
    try {
      const normalized = normalizeServerOrigin(origin);
      if (conn && typeof conn.token === "string" && conn.token.length > 0) {
        connections[normalized] = conn;
      }
    } catch {
      // Ignore invalid stored origin.
    }
  }

  let activeOrigin = null;
  if (typeof data[STORAGE_KEYS.ACTIVE_ORIGIN] === "string") {
    try {
      const normalized = normalizeServerOrigin(
        data[STORAGE_KEYS.ACTIVE_ORIGIN]
      );
      if (connections[normalized]) {
        activeOrigin = normalized;
      }
    } catch {
      activeOrigin = null;
    }
  }

  if (!activeOrigin) {
    const origins = Object.keys(connections);
    activeOrigin = origins.length > 0 ? origins[0] : null;
  }

  return { activeOrigin, connections };
}

export async function saveConnection(origin, connectionData) {
  const normalized = normalizeServerOrigin(origin);
  const { connections } = await getStoredConnections();
  const existing = connections[normalized] || {};
  connections[normalized] = {
    ...existing,
    ...connectionData,
  };
  await chrome.storage.local.set({
    [STORAGE_KEYS.ACTIVE_ORIGIN]: normalized,
    [STORAGE_KEYS.CONNECTIONS]: connections,
  });
}

/**
 * Update cached metadata (e.g. user/huntId) for an existing connection without
 * changing ACTIVE_ORIGIN or recreating a removed connection.
 */
export async function updateConnectionMetadata(
  origin,
  patch,
  { expectedToken } = {}
) {
  const normalized = normalizeServerOrigin(origin);
  const { connections } = await getStoredConnections();
  if (!connections[normalized]) {
    return false;
  }
  if (
    expectedToken !== undefined &&
    connections[normalized].token !== expectedToken
  ) {
    return false;
  }
  connections[normalized] = {
    ...connections[normalized],
    ...patch,
  };
  await chrome.storage.local.set({
    [STORAGE_KEYS.CONNECTIONS]: connections,
  });
  return true;
}

export async function removeConnection(origin, { expectedToken } = {}) {
  const normalized = normalizeServerOrigin(origin);
  const { activeOrigin, connections } = await getStoredConnections();
  if (!connections[normalized]) {
    return false;
  }
  if (
    expectedToken !== undefined &&
    connections[normalized].token !== expectedToken
  ) {
    return false;
  }
  delete connections[normalized];
  const remaining = Object.keys(connections);
  const nextActive =
    activeOrigin === normalized
      ? remaining.length > 0
        ? remaining[0]
        : null
      : activeOrigin;
  await chrome.storage.local.set({
    [STORAGE_KEYS.ACTIVE_ORIGIN]: nextActive,
    [STORAGE_KEYS.CONNECTIONS]: connections,
  });
  return true;
}

export async function setActiveOrigin(origin) {
  const normalized = normalizeServerOrigin(origin);
  const { connections } = await getStoredConnections();
  if (!connections[normalized]) {
    throw new Error("No saved connection for that server.");
  }
  await chrome.storage.local.set({
    [STORAGE_KEYS.ACTIVE_ORIGIN]: normalized,
  });
}

export function formatErrorBody(json, status) {
  if (json && typeof json === "object") {
    if (typeof json.detail === "string") {
      return json.detail;
    }
    if (
      Array.isArray(json.non_field_errors) &&
      json.non_field_errors.length > 0
    ) {
      return String(json.non_field_errors[0]);
    }
    const parts = [];
    for (const [key, value] of Object.entries(json)) {
      if (Array.isArray(value)) {
        parts.push(`${key}: ${value.join(", ")}`);
      } else if (typeof value === "string") {
        parts.push(`${key}: ${value}`);
      }
    }
    if (parts.length > 0) {
      return parts.join("; ");
    }
  }
  return `Request failed (${status})`;
}

export async function extractErrorMessage(response) {
  try {
    const json = await response.json();
    return formatErrorBody(json, response.status);
  } catch {
    return `Request failed (${response.status})`;
  }
}
