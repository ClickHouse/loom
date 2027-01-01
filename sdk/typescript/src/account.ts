/**
 * The signed-in person's own tokens, outside the op registry: what the
 * dashboard's Tokens list does, the token calls of the Python SDK's
 * `agent.account`.
 *
 *     const t = await loom.account.createToken();  // reads everything you belong to
 *     const ci = await loom.account.createToken(["support", { namespace: "docs", role: "viewer" }], { name: "ci" });
 *     const me = await loom.account.createToken(["app"], { toolset: "coding+context", personal: true });
 *     // ci.token is shown once; loom.account.revokeToken("ci") ends it
 */

import { notAppliedError } from "./not-applied.js";
import type { CallOptions, Transport } from "./transport.js";

/** The role a token is granted on a namespace. */
export type GrantRole = "viewer" | "writer" | "admin";

/** One namespace of a new token: a bare name, `*` (every namespace you belong to, now
 *  and later), or a name with its own role (only in a list without `*`). */
export type TokenNamespace = string | { namespace: string; role?: GrantRole };

export interface CreateTokenOptions {
  /** Its name in your token list; default `token-<day>-<hex>`. */
  name?: string;
  /** The role of each bare namespace of a list; default: the most your sign-in can give there. */
  role?: GrantRole;
  /** Days until it expires, 1..3650; 0 never expires; `null` is the server's default (90). Default 90. */
  ttlDays?: number | null;
  /** A list's save target: one of the list's memory namespaces the token may write; default
   *  the parent token's when it may write there, else the first.
   *  With `"*"`, name the namespace before `"*"` instead. */
  savesTo?: string;
  /** The MCP listing the answer's setups mount, such as `"context"`, `"core+context"` or
   *  `"coding+context"`; default: the coding toolset for a coding agent, the server's for any
   *  other client. A setup, never a grant. An answer that does not echo it throws
   *  `NotAppliedError` whose `answer` holds the token. */
  toolset?: string;
  /** A "My coding agent" token that acts as you, made from a sign-in session (a token from
   *  elsewhere is refused). With `"*"` it reads and writes where you do, and administers
   *  only the namespaces you hold an admin grant on, and only if you are an org admin; to
   *  let it administer a namespace, pass a list without `"*"` that names it with
   *  `role: "admin"`. */
  personal?: boolean;
  /** Whether a `personal` token searches your connected accounts live as you; default: on.
   *  Only a `personal` token takes it: on any other it throws a `TypeError` before anything
   *  is sent. On, an answer that does not echo it `true` throws `NotAppliedError` as for
   *  `toolset`. */
  liveAccounts?: boolean;
}

/** One MCP client's setup for a new token. */
export interface TokenClientSetup {
  config_key: string;
  config: Record<string, unknown>;
  /** The file's own text when it is not JSON (Codex's TOML); `""` otherwise. */
  config_toml: string;
  /** A one-line registration command; `""` when the client has none. */
  command: string;
  /** Variables to export before the client starts (Codex: `LOOM_API_KEY`); `{}` otherwise. */
  env: Record<string, string>;
  config_path: { darwin: string; linux: string; win32: string };
}

/** A token just made: `token` is in this answer once and never again. */
export interface TokenCreated {
  token: string;
  name: string;
  sa_subject: string;
  org: string;
  /** The claim as minted: `*` and the names beside it, or the list it reads, in read order. */
  namespaces: string[];
  /** The role per namespace of a list token; `{}` for a `*` token. */
  ns_roles: Record<string, GrantRole>;
  /** The one role of a token without `ns_roles`; `[]` for a list with a role each. */
  roles: GrantRole[];
  reads_everything: boolean;
  /** Where calls that name no namespace save; `""` none; `null` not readable now. */
  saves_to: string | null;
  created_at: string;
  /** `null`: never expires. */
  expires_at: string | null;
  /** The restricted namespaces the token was granted directly. */
  restricted_namespaces: string[];
  /** The listing the setups mount, as the server names the `toolset` asked for; `null` when
   *  none was asked. */
  toolset?: string | null;
  /** Whether the token searches your connected accounts live as you: only a `personal`
   *  token does; absent from a server a release behind, whose token never does. */
  live_accounts?: boolean;
  mcp_url: string;
  /** Each supported MCP client's setup, by client id. */
  clients: Record<string, TokenClientSetup>;
}

/** One row of your token list. */
export interface TokenRow {
  name: string;
  sa_subject: string;
  namespaces: string[];
  roles: GrantRole[];
  ttl_days: number;
  created_by: string;
  created_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
  /** `""` while live. */
  revoked_by: string;
  last_used_at: string | null;
  ns_roles: Record<string, GrantRole>;
  /** Where a list token saves, as minted; `""` for a `*` token, one with no default target,
   *  or one minted before tokens recorded it; absent from the previous build's answer. */
  saves_to?: string;
  /** Made by you, under any spelling of yours; absent from the previous build's answer. */
  yours?: boolean;
}

/** The answer to a revoke. */
export interface TokenRevoked {
  revoked: boolean;
  name: string;
  revoked_at: string;
  /** The token's own restricted-namespace grants revoked with it. */
  grants_revoked: number;
}

export class AccountClient {
  constructor(private readonly transport: Transport) {}

  /** The tokens you made, and other people's that name a namespace you administer, newest
   *  first; each row's `yours` marks your own. */
  async tokens(opts?: CallOptions): Promise<TokenRow[]> {
    return (await this.transport.get<{ rows: TokenRow[] }>("me/service_accounts", opts)).rows;
  }

  /**
   * A token for your tools, agents, scripts or CI, never wider than your own grants.
   * `namespaces`: `"*"` (the default) reads every namespace you belong to; name one
   * before `"*"` to save there and restricted ones after it to read them too. A list
   * without `"*"` reads exactly those, in read order. A live token holding the name is
   * a `PreconditionFailed` with code `TOKEN_NAME_TAKEN`.
   */
  async createToken(
    namespaces: "*" | TokenNamespace[] = "*",
    options: CreateTokenOptions = {},
    opts?: CallOptions,
  ): Promise<TokenCreated> {
    if (options.liveAccounts !== undefined && !options.personal) {
      throw new TypeError("createToken: liveAccounts applies to a personal token only");
    }
    const body: Record<string, unknown> = {
      namespaces,
      ttl_days: options.ttlDays === undefined ? 90 : options.ttlDays,
    };
    if (options.name !== undefined) body.name = options.name;
    if (options.role !== undefined) body.role = options.role;
    if (options.savesTo !== undefined) body.saves_to = options.savesTo;
    if (options.toolset !== undefined) body.toolset = options.toolset;
    // Sent either way, so an answer that drops it says the token reads none.
    if (options.personal) body.live_accounts = options.liveAccounts !== false;
    const route = options.personal ? "me/personal_tokens.create" : "me/service_accounts.create";
    const answer = await this.transport.post<TokenCreated>(route, body, opts);
    // A server a release behind mints the token and leaves `toolset` and `live_accounts`
    // out: the token stands, and the error hands it back.
    const missing: string[] = [];
    if (options.toolset !== undefined && answer.toolset == null) missing.push("toolset");
    if (body.live_accounts === true && answer.live_accounts !== true) missing.push("live_accounts");
    if (missing.length > 0) {
      throw notAppliedError("token create", missing, true, { answer: { ...answer } });
    }
    return answer;
  }

  /** Revoke a token by name: it stops authenticating, and its own grants go with it. */
  revokeToken(name: string, opts?: CallOptions): Promise<TokenRevoked> {
    return this.transport.post<TokenRevoked>("me/service_accounts.revoke", { name }, opts);
  }
}
