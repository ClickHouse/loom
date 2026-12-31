/**
 * A bot that reads as a person, with the person's consent. Mirrors the Python SDK's
 * `loom.delegation`.
 *
 * `tokenFor({ person })` answers a short-lived access token that reads as that person,
 * exchanged with the bot's key for the refresh grant the person's approval gave it. With
 * no grant, or one whose consent ended, and `person` an address, it exchanges a person
 * assertion instead, which an org admin's group consent answers for a member of the group
 * with no approval. When neither holds it throws `DelegationRequired` with the consent
 * link to show that person alone. The approval sends the bot's return URL a `code`, which
 * `redeem({ code, person })` turns into the grant.
 *
 * A consent that names audiences (`consentLink({ person, audiences })`) binds every token
 * to one of them: `tokenFor({ person, audience })` picks it, and every read with that token
 * answers only what the audience may also read. A consent with none binds nothing, and each
 * request names its audience instead.
 *
 * Grants and PKCE verifiers live in a `GrantStore`, by default this process's memory. A
 * bot on several replicas, or one that restarts, passes its own shared store:
 *
 *     const delegation = new Delegation(agent, { store: vaultStore, returnUrl: URL });
 */

import type { Agent } from "./agent.js";
import { LoomClient } from "./client.js";
import {
  AuthError,
  busy,
  classed,
  DelegationRequired,
  LoomError,
  NETWORK_ERROR_CODE,
  NotAppliedError,
} from "./errors.js";
import { ASSERTION_TYPE, MachineLogin, TOKEN_EXCHANGE } from "./machine.js";
import { envVar } from "./runtime.js";

export const JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt";
export const REFRESH_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:refresh_token";
/** A cached token with less left is exchanged again before it is handed out. */
const REUSE_MIN_MS = 30_000;
const IN_MEMORY =
  "delegation grants are kept in this process's memory: a restart or another replica asks every person " +
  "again; pass a shared GrantStore to Delegation";

type FetchFn = (input: string, init: RequestInit) => Promise<Response>;

/** The bot's secret store: per person, its refresh grant and its PKCE verifier. */
export interface GrantStore {
  get(key: string): string | undefined | Promise<string | undefined>;
  put(key: string, value: string): void | Promise<void>;
  drop(key: string): void | Promise<void>;
}

/** The default: grants and verifiers in this process's memory, lost on a restart and not seen by another replica. */
export class MemoryGrantStore implements GrantStore {
  readonly #values = new Map<string, string>();
  get(key: string): string | undefined {
    return this.#values.get(key);
  }
  put(key: string, value: string): void {
    this.#values.set(key, value);
  }
  drop(key: string): void {
    this.#values.delete(key);
  }
}

/**
 * An access token that reads as one person. The token and the renewal link are private
 * fields behind getters, and neither `JSON.stringify` nor `console.log` shows them.
 */
export class DelegatedToken {
  readonly #accessToken: string;
  readonly #renewalLink: string;

  constructor(
    accessToken: string,
    /** Epoch milliseconds. */
    readonly expiresAt: number,
    /** When the consent ends, ISO 8601 as the server answered it. */
    readonly consentExpiresAt: string,
    renewalLink = "",
    /** The audience every read with the token answers for; "" for a consent that binds none. */
    readonly audPrincipal = "",
  ) {
    this.#accessToken = accessToken;
    this.#renewalLink = renewalLink;
  }

  /** The bearer that reads as the person. */
  get accessToken(): string {
    return this.#accessToken;
  }

  /**
   * Within the renewal notice: a link that extends the consent. Show it to the person alone
   * the next time they talk to the bot, at most once a day; every exchange in the notice
   * answers a fresh one.
   */
  get renewalLink(): string {
    return this.#renewalLink;
  }

  toJSON(): Record<string, unknown> {
    return { expiresAt: this.expiresAt, consentExpiresAt: this.consentExpiresAt, audPrincipal: this.audPrincipal };
  }

  /** What `console.log` and `util.inspect` show, whatever their options: `toJSON`'s fields. */
  [Symbol.for("nodejs.util.inspect.custom")](): Record<string, unknown> {
    return this.toJSON();
  }
}

export interface DelegationOptions {
  /** Where grants and verifiers live. Default: a `MemoryGrantStore`. */
  store?: GrantStore;
  /** One of the bot's registered redirect URIs. Default: `LOOM_DELEGATION_RETURN_URL`. */
  returnUrl?: string;
  /** Injected fetch (tests). Default: globalThis.fetch. */
  fetch?: FetchFn;
  /** Injected clock in ms (tests). */
  now?: () => number;
}

export interface TokenForOptions {
  /** The address the bot knows the person by. */
  person: string;
  /**
   * One of the audiences the person's consent names, which the token is bound to: needed when
   * it names several, refused for a consent that names none.
   */
  audience?: string;
  /** Rides through the approval to the return URL. */
  clientState?: string;
  /** The access token a call just answered 401 for: exchanged again. */
  refused?: string;
}

export interface ConsentLinkOptions {
  /** The address the bot knows the person by. */
  person: string;
  /**
   * Who the bot's answers for the person may reach besides them (`group:<id>`, `everyone` or
   * `public`); every token is then bound to one. Default none: tokens read as the person.
   */
  audiences?: string[];
  /** Rides through the approval to the return URL. */
  clientState?: string;
}

/** Tokens that read as people for the bot whose `MachineLogin` (LOOM_CLIENT_ID and key) the client sends. */
export class Delegation {
  readonly #loom: LoomClient;
  readonly #store: GrantStore;
  readonly #returnUrl: string;
  readonly #fetch: FetchFn;
  readonly #now: () => number;
  /** One cached token per person, by the audience it is bound to ("" for none). */
  readonly #tokens = new Map<string, Map<string, DelegatedToken>>();
  /** One call per person at a time: a second waits and takes the first one's token. */
  readonly #queues = new Map<string, Promise<unknown>>();
  #warned = false;

  constructor(owner: Agent | LoomClient, opts: DelegationOptions = {}) {
    this.#loom = owner instanceof LoomClient ? owner : owner.client;
    this.#store = opts.store ?? new MemoryGrantStore();
    this.#returnUrl = opts.returnUrl ?? envVar("LOOM_DELEGATION_RETURN_URL")?.trim() ?? "";
    const f = opts.fetch ?? (globalThis.fetch as FetchFn | undefined);
    if (!f) throw new LoomError("no fetch available: pass `fetch`");
    this.#fetch = f;
    this.#now = opts.now ?? (() => Date.now());
  }

  /**
   * A token that reads as `person`, bound to `audience` when given: the cached one for the
   * person and audience while it has 30 s left and is not `refused`, else one exchanged for the
   * person's grant or, with none and no `audience` asked, under an org admin's group consent
   * that holds them, which binds no audience. Throws `DelegationRequired` with a consent link
   * when the person must approve (again), one asking for `audience` when they have not approved
   * yet, and `NotAppliedError` when the server answers a token not bound to `audience`, as one a
   * release behind does.
   */
  tokenFor(opts: TokenForOptions): Promise<DelegatedToken> {
    return this.#serial(opts.person, () => this.#tokenFor(opts));
  }

  /**
   * The page that asks `person` to approve this bot, for the `audiences` given; show it to them
   * alone. A server that does not sign the audiences throws `NotAppliedError`.
   */
  consentLink(opts: ConsentLinkOptions): Promise<string> {
    return this.#serial(opts.person, () => this.#consentLink(opts));
  }

  /**
   * Turns the `code` an approval sent the return URL into `person`'s grant; `audience` binds its
   * first token, needed when the consent names several (`NotAppliedError` when the server does
   * not bind it).
   */
  redeem(opts: { code: string; person: string; audience?: string }): Promise<void> {
    return this.#serial(opts.person, () => this.#redeem(opts.code, opts.person, opts.audience));
  }

  async #tokenFor({
    person,
    audience: asked,
    clientState = "",
    refused = "",
  }: TokenForOptions): Promise<DelegatedToken> {
    const audience = normalAudience(asked);
    const held = this.#tokens.get(person);
    const cached = held?.get(audience);
    if (cached && cached.accessToken === refused) held?.delete(audience);
    else if (cached && cached.expiresAt - this.#now() >= REUSE_MIN_MS) return cached;
    if (!this.#returnUrl)
      throw new LoomError(
        "tokenFor needs a return URL: pass new Delegation(agent, { returnUrl }) or set LOOM_DELEGATION_RETURN_URL",
      );
    const login = this.#login();
    const consentFields = {
      consent_code_challenge: await pkceChallenge(await this.#verifier(person)),
      consent_return_url: this.#returnUrl,
      consent_client_state: clientState,
    };
    const what = `token for ${person}`;
    const grant = await this.#store.get(`grant:${person}`);
    if (grant) {
      const bind: Record<string, string> = audience ? { aud_principal: audience } : {};
      const res = await this.#exchange(login, grant, REFRESH_TOKEN_TYPE, { ...consentFields, ...bind });
      const body = await bodyObject(res);
      if (!required(res, body)) return this.#issued(person, audience, res, body, what);
      await this.#store.drop(`grant:${person}`);
      this.#tokens.delete(person);
      if (audience || !isAddress(person)) {
        // The refusal carries no link when the lapsed consent's audiences make it too long for a
        // sign-in: ask for the one audience this token needs.
        let link = linkOf(body);
        if (!link && audience) link = await this.#consentLink({ person, audiences: [audience], clientState });
        throw new DelegationRequired(`${person}'s consent to this bot no longer holds: show them consentLink`, link, {
          status: 400,
          code: "invalid_grant",
        });
      }
    }
    // A group consent binds no audience: it answers only a token asked for none.
    if (!audience && isAddress(person)) {
      const res = await this.#exchange(login, await login.personAssertion(person), JWT_TOKEN_TYPE, consentFields);
      const body = await bodyObject(res);
      if (required(res, body))
        throw new DelegationRequired(
          `${person} has not approved this bot and no group consent holds them: show them consentLink`,
          linkOf(body),
          { status: 400, code: "invalid_grant" },
        );
      // A server that takes only a refresh grant answers invalid_request.
      if (!(res.status === 400 && body.error === "invalid_request"))
        return this.#issued(person, audience, res, body, what);
    }
    const link = await this.#consentLink({ person, audiences: audience ? [audience] : [], clientState });
    throw new DelegationRequired(`${person} has not approved this bot: show them consentLink`, link);
  }

  /** The token exchange of `subject` (a refresh grant or a person assertion) with a fresh proof of the bot's key. */
  async #exchange(
    login: MachineLogin,
    subject: string,
    subjectType: string,
    fields: Record<string, string>,
  ): Promise<Response> {
    return this.#post(login, {
      grant_type: TOKEN_EXCHANGE,
      client_id: login.clientId,
      actor_token: await login.clientAssertion(),
      actor_token_type: JWT_TOKEN_TYPE,
      subject_token: subject,
      subject_token_type: subjectType,
      ...fields,
    });
  }

  async #redeem(code: string, person: string, asked?: string): Promise<void> {
    const audience = normalAudience(asked);
    const verifier = await this.#store.get(`verifier:${person}`);
    if (!verifier)
      throw new AuthError(
        "no consent link is pending for this person in this grant store: the PKCE verifier is kept by the " +
          "GrantStore that issued the link, so a bot on several replicas, or one that restarted, needs a shared GrantStore",
      );
    const login = this.#login();
    const res = await this.#post(login, {
      grant_type: "authorization_code",
      code,
      redirect_uri: this.#returnUrl,
      code_verifier: verifier,
      client_id: login.clientId,
      client_assertion_type: ASSERTION_TYPE,
      client_assertion: await login.clientAssertion(),
      ...(audience ? { aud_principal: audience } : {}),
    });
    await this.#issued(person, audience, res, await bodyObject(res), `code for ${person}`);
    // The next link gets a new verifier.
    await this.#store.drop(`verifier:${person}`);
  }

  #login(): MachineLogin {
    const login = this.#loom.transport.tokenProvider;
    if (!(login instanceof MachineLogin) || !login.hasKey)
      throw new AuthError("tokenFor needs the bot's key (LOOM_CLIENT_KEY_*)");
    return login;
  }

  /** The person's PKCE verifier, made and stored before its first link: one serves every link until a redemption uses it. */
  async #verifier(person: string): Promise<string> {
    const held = await this.#store.get(`verifier:${person}`);
    if (held) return held;
    const made = Buffer.from(crypto.getRandomValues(new Uint8Array(48))).toString("base64url");
    await this.#store.put(`verifier:${person}`, made);
    return made;
  }

  async #consentLink({ person, audiences = [], clientState = "" }: ConsentLinkOptions): Promise<string> {
    if (!this.#returnUrl)
      throw new LoomError(
        "consentLink needs a return URL: pass new Delegation(agent, { returnUrl }) or set LOOM_DELEGATION_RETURN_URL",
      );
    if (this.#store instanceof MemoryGrantStore && !this.#warned) {
      this.#warned = true;
      this.#loom.transport.log.warn(IN_MEMORY);
    }
    const out = await this.#loom.call("delegation.consent_link", {
      platform_user_hint: person,
      return_url: this.#returnUrl,
      client_state: clientState,
      code_challenge: await pkceChallenge(await this.#verifier(person)),
      ...(audiences.length ? { audiences } : {}),
    });
    return out.url;
  }

  async #post(login: MachineLogin, form: Record<string, string>): Promise<Response> {
    const url = `${login.baseUrl}/oauth/token`;
    let res: Response;
    try {
      res = await this.#fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded", Accept: "application/json" },
        body: new URLSearchParams(form).toString(),
        // Never followed: a redirect would carry the grant in the body elsewhere.
        redirect: "manual",
        signal: AbortSignal.timeout(30_000),
      });
    } catch (e) {
      const err = new LoomError(`bot ${login.clientId}: cannot reach ${login.origin}`, {
        cause: e,
        code: NETWORK_ERROR_CODE,
      });
      throw classed(err, "dependency", true);
    }
    if (res.status === 429 || res.status >= 500)
      throw busy(`bot ${login.clientId}: ${res.status}; retry shortly`, { status: res.status });
    return res;
  }

  /**
   * Stores a (re-signed) grant the answer carries and caches its access token for `audience`
   * (`normalAudience`).
   * Throws `NotAppliedError`, caching nothing, when `audience` was asked and the token is not
   * bound to it: a server a release behind ignores `aud_principal` and mints a token that reads
   * as the person for any audience.
   */
  async #issued(
    person: string,
    audience: string,
    res: Response,
    body: Record<string, unknown>,
    what: string,
  ): Promise<DelegatedToken> {
    const token = body.access_token;
    const expiresIn = body.expires_in;
    if (res.status !== 200 || typeof token !== "string" || !token || typeof expiresIn !== "number") {
      const error = typeof body.error === "string" ? body.error : "";
      const description = typeof body.error_description === "string" ? body.error_description : "";
      throw new AuthError(`${what}: ${error || res.status} ${description}`.trim(), {
        status: res.status,
        code: error,
        detail: { code: error, message: description, error, error_description: description },
      });
    }
    if (typeof body.refresh_token === "string" && body.refresh_token)
      await this.#store.put(`grant:${person}`, body.refresh_token);
    const bound = typeof body.aud_principal === "string" ? body.aud_principal : "";
    if (audience && bound !== audience)
      throw new NotAppliedError(
        `oauth/token: this server does not support aud_principal; it answered a token bound to ${bound || "no audience"}, not ${audience}`,
        ["aud_principal"],
        false,
      );
    const issued = new DelegatedToken(
      token,
      this.#now() + expiresIn * 1000,
      typeof body.consent_expires_at === "string" ? body.consent_expires_at : "",
      typeof body.renewal_link === "string" ? body.renewal_link : "",
      bound,
    );
    const held = this.#tokens.get(person) ?? new Map<string, DelegatedToken>();
    this.#tokens.set(person, held.set(audience, issued));
    return issued;
  }

  #serial<T>(person: string, run: () => Promise<T>): Promise<T> {
    const next = (this.#queues.get(person) ?? Promise.resolve()).then(run, run);
    const tail = next.catch(() => undefined);
    this.#queues.set(person, tail);
    void tail.then(() => {
      if (this.#queues.get(person) === tail) this.#queues.delete(person);
    });
    return next;
  }
}

/**
 * `audience` in the spelling the server parses and binds, trimmed and lower-cased, so each
 * spelling of one audience shares its cached token; "" for none.
 */
function normalAudience(audience: string | undefined): string {
  return (audience ?? "").trim().toLowerCase();
}

/** Whether `person` is an address a person assertion can name: one `@` between two non-empty parts, no space. */
function isAddress(person: string): boolean {
  const parts = person.split("@");
  return parts.length === 2 && parts[0] !== "" && parts[1] !== "" && !/\s/.test(person);
}

/** Whether the exchange was refused because the person must approve (again). */
function required(res: Response, body: Record<string, unknown>): boolean {
  return res.status === 400 && body.reason === "delegation_required";
}

function linkOf(body: Record<string, unknown>): string {
  return typeof body.consent_link === "string" ? body.consent_link : "";
}

async function pkceChallenge(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return Buffer.from(digest).toString("base64url");
}

async function bodyObject(res: Response): Promise<Record<string, unknown>> {
  try {
    const parsed: unknown = JSON.parse(await res.text());
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed as Record<string, unknown>;
  } catch {
    /* not JSON */
  }
  return {};
}
