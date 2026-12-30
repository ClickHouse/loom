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
// These four are the server's (tests/unit/test_connection_refusal_twin.py).
const COOKIE = "loom_connection_refusal";
const PAGE = "/settings/connected-accounts";
// The server's bound on the description, in characters; a longer value is not one it set.
const MAX_DESCRIPTION_CHARS = 200;
const OTHER = "other";

// A short next step for the common codes; another code has none.
const HINTS = new Map<string, string>([
  ["access_denied", "You, an admin or the provider may have declined the request."],
  [
    "unauthorized_client",
    "A workspace admin may need to allow this app, or an operator may need to check its OAuth application.",
  ],
  [
    "invalid_scope",
    "The provider did not accept the access Loom asks for. A workspace admin may need to allow it, or an operator may need to check the OAuth application.",
  ],
  ["server_error", "Try again later."],
  ["temporarily_unavailable", "Try again later."],
]);
// Codes of a provider that failed to finish the sign-in rather than refused it.
const FAILED = new Set(["server_error", "temporarily_unavailable"]);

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

const PREFIX = `${COOKIE}=`;

function cookieValue(): string | undefined {
  return document.cookie
    .split("; ")
    .find((c) => c.startsWith(PREFIX))
    ?.slice(PREFIX.length);
}

/** The refusal the connect callback left for the page, read without clearing it, so a
 *  render that runs twice reads the same; the list that shows it clears it once mounted
 *  (`clearConnectionRefusal`). */
export function readConnectionRefusal(): ConnectionRefusal | null {
  const raw = cookieValue();
  return raw === undefined ? null : parse(raw);
}

/** Clear the callback's cookie: a reload, a later visit and another person's list read no
 *  refusal. */
export function clearConnectionRefusal(): void {
  if (cookieValue() === undefined) return;
  const secure = window.location.protocol === "https:" ? "; Secure" : "";
  document.cookie = `${COOKIE}=; Max-Age=0; Path=${PAGE}; SameSite=Lax${secure}`;
}

/** What the provider's row says: "<Provider> refused the connection: <reason>", or
 *  "<Provider> could not finish the sign-in: <reason>" for a provider that failed, with the
 *  registry code beside the provider's description, and the hint for the code. */
export function refusalWords(label: string, refusal: ConnectionRefusal): { line: string; hint: string } {
  const code = refusal.error === OTHER ? "" : refusal.error;
  const reason = refusal.description ? (code ? `${refusal.description} (${code})` : refusal.description) : code;
  const headline = FAILED.has(code) ? `${label} could not finish the sign-in` : `${label} refused the connection`;
  return {
    line: reason ? `${headline}: ${reason}` : `${headline}.`,
    hint: HINTS.get(code) ?? "",
  };
}
