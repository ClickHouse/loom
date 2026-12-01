import { post, type RequestOpts, type WhoAmI } from "../api";
import { CLAIM_RANK, RANK } from "../lib/canCall";

export const CONNECTION_KINDS = ["gdrive", "notion", "linear"] as const;
export type ConnectionKind = (typeof CONNECTION_KINDS)[number];

/** Each provider a person connects their own account to, by name. */
export const PROVIDER_LABELS: Record<ConnectionKind, string> = {
  gdrive: "Google Drive",
  notion: "Notion",
  linear: "Linear",
};

/** The public connection.list entry; credentials never cross this boundary. */
export interface ConnectionEntry {
  kind: ConnectionKind;
  connected: boolean;
  connect_available?: boolean;
  account_email: string | null;
  scopes: string[];
  connect_url: string;
}

export function listConnections(org: string, opts: RequestOpts = {}): Promise<{ connections: ConnectionEntry[] }> {
  return post("/v1/connection.list", { org }, opts.signal);
}

export function disconnectConnection(
  org: string,
  kind: ConnectionKind,
  opts: RequestOpts = {},
): Promise<{ disconnected: boolean }> {
  return post("/v1/connection.disconnect", { org, kind }, opts.signal);
}

export function startConnection(kind: ConnectionKind, opts: RequestOpts = {}): Promise<{ authorization_url: string }> {
  return post(`/v1/connect/${kind}/start`, {}, opts.signal);
}

/** Own-only connection ops use the signed-in person's org, independent of namespace grants.
 *  The server checks canonical ownership and standing, and consent requires a primary session. */
export function canCallOwnConnections(whoami: WhoAmI | null): boolean {
  return !!(
    whoami?.authenticated &&
    whoami.subject &&
    whoami.org &&
    whoami.org !== "*" &&
    !whoami.is_service_account &&
    whoami.roles?.some((r) => CLAIM_RANK[r.toLowerCase()] >= RANK.viewer)
  );
}
