// The caller's own client tokens behind the `api.ts` barrel: the Tokens page and Setup
// call them.
import { getJson, post } from "../api";
import type { TokenCreated, TokenEntry, TokenNamespace } from "../api";

export async function listTokens(): Promise<TokenEntry[]> {
  return (await getJson<{ rows: TokenEntry[] }>("/v1/me/service_accounts")).rows;
}

export async function createToken(opts: {
  /** Blank: the server names it `token-<day>-<hex>`. */
  name?: string;
  /** `*` and what is named beside it (a name before `*` is where it saves), or a list in
   *  read priority. */
  namespaces: TokenNamespace[];
  ttl_days: number | null;
  /** A list's save target, one of its memory namespaces it writes; not sent with `*`. */
  saves_to?: string;
  /** Signed server-issued provenance for a single-namespace coding-agent credential. */
  capture_origin?: "claude-code" | "codex";
  /** A "My coding agent" token, which acts as the signed-in person who makes it. Never sent
   *  with `capture_origin`: the personal route refuses a capture credential. */
  personal?: boolean;
  /** A "My coding agent" token's live reads of your connected accounts, as you; the server's
   *  default is on. Sent only with `personal`: no other token reads them. */
  live_accounts?: boolean;
  /** A restricted repository includes its bound tracker unless explicitly declined. */
  include_bound_trackers?: boolean;
}): Promise<TokenCreated> {
  const { personal, live_accounts, ...rest } = opts;
  const body = personal && live_accounts !== undefined ? { ...rest, live_accounts } : rest;
  const r = await post<Partial<TokenCreated> & Pick<TokenCreated, "token" | "name" | "namespaces">>(
    personal ? "/v1/me/personal_tokens.create" : "/v1/me/service_accounts.create",
    body,
  );
  // A replica of the previous build answers a list mint without the fields it added
  // (docs/architecture/rolling-upgrades.md, rule 35): the token is still shown.
  return {
    sa_subject: "",
    org: "",
    ns_roles: {},
    roles: [],
    created_at: "",
    expires_at: null,
    ...r,
    reads_everything: r.reads_everything ?? r.namespaces.includes("*"),
    saves_to: r.saves_to ?? null,
    mcp_url: r.mcp_url ?? `${window.location.origin}/mcp`,
    ...(personal ? { personal: true } : {}),
    // The previous build mints a personal token without the claim and echoes none: asked
    // off, that is what was asked; asked on, it stays absent and the dialog says so.
    ...(personal && live_accounts === false && r.live_accounts === undefined ? { live_accounts: false } : {}),
  };
}

export async function revokeToken(name: string): Promise<void> {
  await post("/v1/me/service_accounts.revoke", { name });
}
