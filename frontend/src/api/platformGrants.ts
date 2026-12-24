// Users › Operator access: the org's live platform grants, each of which lets one operator
// of the deployment read or write one namespace until it ends. A grant is written and ended
// with grants.create and grants.revoke (`api/grants.ts`).
import { post } from "../api";
import type { RequestOpts } from "../api";

/** A platform grant's subject prefix (`server/core/principals.py::PLATFORM`). */
export const PLATFORM_PREFIX = "platform:";
/** The longest a platform grant lasts (`server/core/grant_sql.py::PLATFORM_GRANT_DAYS`). */
export const PLATFORM_GRANT_DAYS = 30;
/** The roles a platform grant takes (`server/core/grant_sql.py::PLATFORM_GRANT_ROLES`). */
export const PLATFORM_GRANT_ROLES = ["viewer", "writer"] as const;
export type PlatformGrantRole = (typeof PLATFORM_GRANT_ROLES)[number];

const DAY_MS = 86_400_000;
const HOUR_MS = 3_600_000;

/**
 * The expiry of a grant that ends after `days`. The server refuses one past its own clock
 * plus PLATFORM_GRANT_DAYS, so the longest ends an hour short of that: a browser clock
 * somewhat ahead of the server's still passes.
 */
export function platformGrantExpiry(days: number, now = Date.now()): string {
  return new Date(now + Math.min(days * DAY_MS, PLATFORM_GRANT_DAYS * DAY_MS - HOUR_MS)).toISOString();
}

/** `server/identity/api/models_platform_grants.py::PlatformGrantEntry`. */
export interface PlatformGrant {
  namespace: string;
  /** `platform:<subject>`. */
  subject: string;
  role: PlatformGrantRole;
  granted_by: string;
  granted_at: string;
  expires_at: string | null;
  reason: string;
}

export interface PlatformGrants {
  org: string;
  grants: PlatformGrant[];
  /** More live grants exist than were answered. */
  truncated: boolean;
}

/** POST /v1/org.platform_grants: the org's live platform grants, soonest expiry first. */
export async function listPlatformGrants(org: string, opts: RequestOpts = {}): Promise<PlatformGrants> {
  return post("/v1/org.platform_grants", { org, limit: 500 }, opts.signal);
}
