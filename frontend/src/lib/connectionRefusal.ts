import { CONNECTION_KINDS, type ConnectionKind } from "../api/connections";

/** A provider's refusal of a person's consent, as the connect callback hands it to the
 *  Connected accounts page: the OAuth `error` code from the registry (`other` for a code
 *  outside it) and the provider's description, bounded plain text ("" when none was kept). */
export interface ConnectionRefusal {
  kind: ConnectionKind;
  error: string;
  description: string;
}

// The callback's cookie on this page's path (server/knowledge/app/connection_routes.py).
const COOKIE = "loom_connection_refusal";
const PAGE = "/settings/connected-accounts";
// The server's bound on the description, in characters; a longer value is not one it set.
const MAX_DESCRIPTION_CHARS = 200;
const OTHER = "other";

// A short next step for the common codes; another code has none.
const HINTS = new Map<string, string>([
  ["access_denied", "You or an admin declined the request."],
  [
    "unauthorized_client",
    "A workspace admin may need to allow this app, or an operator may need to check its OAuth application.",
  ],
  [
    "invalid_scope",
    "The provider does not allow the access Loom asks for. A workspace admin may need to allow it, or an operator may need to check the OAuth application.",
  ],
  ["server_error", "The provider had a problem. Try again later."],
  ["temporarily_unavailable", "The provider had a problem. Try again later."],
]);

let held: ConnectionRefusal | null = null;

function parse(raw: string): ConnectionRefusal | null {
  let value: unknown;
  try {
    value = JSON.parse(decodeURIComponent(raw));
  } catch {
    return null;
  }
  if (!value || typeof value !== "object") return null;
  const { kind, error, description } = value as Record<string, unknown>;
  const known = CONNECTION_KINDS.find((k) => k === kind);
  if (!known || typeof error !== "string" || !/^[a-z_]{1,64}$/.test(error)) return null;
  if (typeof description !== "string" || [...description].length > MAX_DESCRIPTION_CHARS) return null;
  return { kind: known, error, description };
}

/** The refusal the connect callback left for this page load. Its cookie is cleared on the
 *  first read, so a reload shows nothing; the refusal is held until `dropConnectionRefusal`,
 *  so a render that runs twice reads the same. */
export function takeConnectionRefusal(): ConnectionRefusal | null {
  const prefix = `${COOKIE}=`;
  const found = document.cookie.split("; ").find((c) => c.startsWith(prefix));
  if (found !== undefined) {
    const secure = window.location.protocol === "https:" ? "; Secure" : "";
    document.cookie = `${COOKIE}=; Max-Age=0; Path=${PAGE}; SameSite=Lax${secure}`;
    held = parse(found.slice(prefix.length));
  }
  return held;
}

/** Forget the held refusal: the page that showed it is gone, so a later visit in the same
 *  page load shows nothing. */
export function dropConnectionRefusal(): void {
  held = null;
}

/** What the provider's row says: "<Provider> refused the connection: <reason>", with the
 *  registry code beside the provider's description, and the hint for the code. */
export function refusalWords(label: string, refusal: ConnectionRefusal): { line: string; hint: string } {
  const code = refusal.error === OTHER ? "" : refusal.error;
  const reason = refusal.description ? (code ? `${refusal.description} (${code})` : refusal.description) : code;
  return {
    line: reason ? `${label} refused the connection: ${reason}` : `${label} refused the connection.`,
    hint: HINTS.get(code) ?? "",
  };
}
