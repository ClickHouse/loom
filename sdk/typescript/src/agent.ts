/**
 * `Agent` and `Datapack` — the identity-bound entry points, mirroring the
 * Python SDK.
 *
 * Loom addresses every memory by the identity tuple
 * (org, namespace, agent, user_id, session_id, run_id). An `Agent` holds the
 * first three and fills them into every call; `user_id` / `session_id` /
 * `run_id` are per-call and default to the wire's sentinel `"-"` when the op
 * has the field. A `Datapack` holds (org, namespace) plus the platform
 * defaults so `.agent(name)` spawns Agents without repeating them.
 *
 * The `consumer` option names the product this process
 * speaks for — the ledger's `consumer` column, what the
 * recall credit keys on. The transport stamps it on every
 * body that names none; `agent.consumer` reads it back.
 *
 *     const pack = new Datapack("acme", "support", { baseUrl, apiKey });
 *     const bot = pack.agent("assistant");
 *     // waits until a search finds the new key
 *     await bot.remember("user_seat_pref", "Prefers an aisle seat", { userId: "u1", wait_for_verdict: true });
 *     const hits = await bot.recall("seat preference", { userId: "u1" });
 *     const answer = await bot.ask("which seat should I book?", { userId: "u1" });
 */

import type { AccountClient } from "./account.js";
import { checkOpName } from "./address.js";
import { coverage, DEFAULT_MEMBERSHIP_CACHE_S, MembershipCheck } from "./audience.js";
import { LoomClient, type LoomClientOptions, type OpInput, type OpOutput } from "./client.js";
import { Delegation } from "./delegation.js";
import { LoomError } from "./errors.js";
import { OP_BY_NAME, type OpName } from "./generated/ops.js";
import { PER_ITEM_FIELD } from "./per-item.js";
import { blockFor, searchRequest } from "./pointers.js";
import { Publication, type PublicationOptions, publishedOnly } from "./publication.js";
import { envVar, HEADER_TEXT, scriptName } from "./runtime.js";
import { Session, type SessionOptions } from "./session.js";
import { AgentTools, type AgentToolsOptions } from "./tools.js";
import { ToolsetTools, type ToolsetToolsOptions } from "./toolset-tools.js";
import type { CallOptions } from "./transport.js";

export const SENTINEL = "-";

export interface Scope {
  userId?: string;
  sessionId?: string;
  runId?: string;
  /** Override the constructor-bound agent for this call only (orchestrators). */
  agentId?: string;
}

type IdentityFields = {
  org: string;
  namespace: string;
  agent?: string;
  user_id?: string | null;
  session_id?: string | null;
  run_id?: string | null;
};

/** Everything of an op's input except the identity the Agent fills in. */
export type Body<K extends OpName> = Omit<OpInput<K>, keyof IdentityFields> &
  Partial<Pick<OpInput<K>, Extract<keyof OpInput<K>, "agent">>>;

/** The ops whose input takes `include_per_item`: the reads `Agent.automaticRead` can send. */
export type PerItemOp = { [K in OpName]: "include_per_item" extends keyof OpInput<K> ? K : never }[OpName];

/** The options of an `Agent` beside its client's. */
export interface AgentOptions {
  /** How long `agent.audience.checkMembers` keeps an answer, 0 to 600 seconds (default 600). */
  membershipCacheS?: number;
}

export class Datapack {
  readonly client: LoomClient;
  constructor(
    readonly org: string,
    readonly namespace: string,
    opts: LoomClientOptions | LoomClient,
    private readonly agentOptions: AgentOptions = {},
  ) {
    this.client = opts instanceof LoomClient ? opts : new LoomClient(opts);
  }
  agent(name: string): Agent {
    return new Agent(this.org, this.namespace, name, this.client, this.agentOptions);
  }
}

/** An agent that names itself `""`, `"-"` or `"*"` is every
 *  other unnamed caller to the ledger, the mentor and the cost views. The
 *  default is the process's script name under an `sdk-ts:` prefix. */
export function defaultAgentName(agent: string | undefined): string {
  const given = (agent ?? "").trim();
  if (given && given !== "-" && given !== "*") return given;
  return `sdk-ts:${scriptName() ?? "bot"}`;
}

/** A verb's options, split into the identity scope and the op's own fields. */
function splitScope<T extends Scope>(scope: T): [Scope, Omit<T, keyof Scope>] {
  const { userId, sessionId, runId, agentId, ...rest } = scope;
  return [{ userId, sessionId, runId, agentId }, rest];
}

export class Agent {
  readonly client: LoomClient;
  readonly agent: string;
  /** What a reply's coverage tells the person who asked (`coverage.askerNote`). */
  readonly coverage = coverage;
  private mentorBriefStarted = false;
  #delegation: Delegation | undefined;
  // The Agent `withAudience` scoped this one from, whose delegation both use.
  #scopedFrom: Agent | undefined;
  #membership: MembershipCheck;
  // The audience every call of this Agent names (`withAudience`); undefined for none.
  #audience: string | undefined;
  constructor(
    readonly org: string,
    readonly namespace: string,
    agent: string,
    opts: LoomClientOptions | LoomClient,
    options: AgentOptions = {},
  ) {
    this.client = opts instanceof LoomClient ? opts : new LoomClient(opts);
    this.agent = defaultAgentName(agent);
    if (this.agent !== agent) {
      this.client.transport.log.warn(
        `loom: agent name "${agent}" is anonymous; using "${this.agent}" — pass a real agent name so the mentor, cost and provenance can tell this bot apart`,
      );
    }
    this.#membership = new MembershipCheck(this, {
      membershipCacheS: options.membershipCacheS ?? DEFAULT_MEMBERSHIP_CACHE_S,
    });
  }

  /**
   * A bot's membership check: `await agent.audience.checkMembers(group, persons)` says
   * whether everyone in a conversation is a member of `group`, one of the bot's registered
   * audience groups, kept `membershipCacheS`. Not the audience the Agent's calls name:
   * that is the client's `audience`, or `withAudience`.
   */
  get audience(): MembershipCheck {
    return this.#membership;
  }

  /**
   * Run `fn` with an Agent whose calls name who will read every answer: each call through
   * the Agent `fn` is given (its verbs, `call`, and the sessions, tools and publications it
   * makes) sends `X-Loom-Audience`, over the client's `audience`, and a content read's
   * answer must echo it (`NotAppliedError` otherwise). A call's own `opts.audience` wins;
   * nested, the innermost wins. Calls through `client` directly are not scoped. The scoped
   * Agent shares this one's client, membership check, mentor brief and delegation.
   */
  async withAudience<T>(audience: string, fn: (scoped: Agent) => T | Promise<T>): Promise<T> {
    const named = typeof audience === "string" ? audience.trim() : "";
    if (!named || !HEADER_TEXT.test(named))
      throw new TypeError(
        "withAudience: the audience is group:<id>, everyone, public or user:<person>, in printable ASCII",
      );
    // One brief for this Agent and every scoped one: started here, never by the copy.
    this.startMentorBrief();
    const scoped = new Agent(this.org, this.namespace, this.agent, this.client);
    scoped.#scopedFrom = this;
    scoped.#membership = this.#membership;
    scoped.#audience = named;
    scoped.mentorBriefStarted = true;
    return await fn(scoped);
  }

  /**
   * `opts` with this Agent's audience (`withAudience`) when the call names none: what each
   * call of this Agent, and of the sessions, tools and publications it makes, sends.
   */
  callOptions(opts?: CallOptions): CallOptions | undefined {
    return this.#audience === undefined || opts?.audience !== undefined ? opts : { ...opts, audience: this.#audience };
  }

  /**
   * Tokens that read as a person who approved this bot, with grants kept in this process's
   * memory: `agent.delegation.tokenFor({ person })`. A bot on several replicas builds its own
   * `new Delegation(agent, { store, returnUrl })` with a shared `GrantStore`. An Agent from
   * `withAudience` uses the delegation of the Agent it came from.
   */
  get delegation(): Delegation {
    if (this.#scopedFrom) return this.#scopedFrom.delegation;
    this.#delegation ??= new Delegation(this);
    return this.#delegation;
  }

  /**
   * The store's advice to this agent — `mentor.brief` for
   * (org, namespace, agent): the planes it never uses, the hints with the
   * counts behind them, and whether past hints were followed. Logs up to
   * three hints at INFO and returns the brief. Call it once at startup; a
   * bot that never renders a context pack has no other session-start
   * channel. Per-call hints still arrive on every response (`X-Loom-Hint`,
   * logged by the transport) without this call.
   */
  async mentor(opts: { windowSeconds?: number } = {}): Promise<OpOutput<"mentor.brief">> {
    const brief = await this.client.call("mentor.brief", {
      org: this.org,
      namespace: this.namespace,
      agent: this.agent,
      ...(opts.windowSeconds ? { window_seconds: opts.windowSeconds } : {}),
    });
    for (const h of (brief.hints ?? []).slice(0, 3)) {
      if (h.text) this.client.transport.log.info(`loom mentor (${h.code}, ${h.severity}): ${h.text}`);
    }
    return brief;
  }

  /**
   * How to use Loom, as Markdown — `mentor.guide`: the loop, where each kind
   * of state goes and how to read answers (`"skill"`), every plane with its
   * ops (`"reference"`), or both (`"all"`). Put it in the system prompt of an
   * agent that has no plugin to carry it.
   */
  async guide(part: "skill" | "reference" | "all" = "skill"): Promise<string> {
    const out = await this.call("mentor.guide", { part });
    return out.text;
  }

  /** With `LOOM_MENTOR_BRIEF=on`, the first call of an Agent also runs
   *  `mentor()` in the background (opt-in: a hidden request surprises a test
   *  that counts them; the explicit `mentor()` is the default path). */
  private startMentorBrief(): void {
    if (this.mentorBriefStarted) return;
    this.mentorBriefStarted = true;
    if ((envVar("LOOM_MENTOR_BRIEF") ?? "").toLowerCase() !== "on") return;
    void this.mentor().catch(() => undefined);
  }

  /** Your own tokens, through this Agent's client: see `AccountClient`. */
  get account(): AccountClient {
    return this.client.account;
  }

  /** The consumer label the transport stamps on every body; `""` = none. */
  get consumer(): string {
    return this.client.transport.consumer;
  }

  /** The identity fields this Agent stamps on a call, for the given per-call scope. */
  identity(scope: Scope = {}): IdentityFields {
    return {
      org: this.org,
      namespace: this.namespace,
      agent: scope.agentId ?? this.agent,
      user_id: scope.userId ?? SENTINEL,
      session_id: scope.sessionId ?? SENTINEL,
      run_id: scope.runId ?? SENTINEL,
    };
  }

  /**
   * Call any op with the identity filled in. Fields the op's input does not
   * declare are dropped by the server's model, so stamping all six is safe
   * for every op; the ones you pass in `body` win. A read whose `agent` defaults to
   * every agent's rows (`memory.search`, `memory.ask`, `OpSpec.everyAgent`) is sent
   * `"*"` there, not this Agent's name, unless `scope.agentId` or the body names one.
   * A `scope.runId` also labels the call (`X-Loom-Run-Id`), so an op with no
   * `run_id` field is recorded under the run; `opts.runId` labels a call without
   * putting the run in its body, where on a read it would filter to the run's own rows.
   */
  async call<K extends OpName>(name: K, body: Body<K>, scope: Scope = {}, opts?: CallOptions): Promise<OpOutput<K>> {
    // Before the mentor brief can start: a refused name sends nothing.
    checkOpName(name);
    if (name !== "mentor.brief") this.startMentorBrief();
    // An op whose `agent` defaults to every agent's rows (memory.search, memory.ask) reads
    // them all, as the server's default does: this Agent's own name would narrow it.
    const ids = OP_BY_NAME[name]?.everyAgent && !scope.agentId ? { ...scope, agentId: "*" } : scope;
    const input = { ...this.identity(ids), ...(body as object) } as OpInput<K>;
    const runId = opts?.runId ?? scope.runId;
    return this.client.call(name, input, this.callOptions(runId === undefined ? opts : { ...opts, runId }));
  }

  /**
   * `call` for a read this client makes on its own rather than one a person asked for: a
   * framework's recall callback or retriever. The body carries `include_per_item` set to the
   * client's `automaticPerItem` (a value in `body` is replaced) and the request carries
   * `X-Loom-Read: automatic`, so the server holds the read to what an automatic read may
   * serve. `per-item.ts` says what each setting serves.
   */
  automaticRead<K extends PerItemOp>(name: K, body: Body<K>, scope: Scope = {}, opts?: CallOptions) {
    const marked = { ...(body as object), [PER_ITEM_FIELD]: this.client.transport.automaticPerItem } as Body<K>;
    return this.call(name, marked, scope, { ...opts, automaticRead: true });
  }

  // ---- the memory verbs an agent loop uses -----------------------------------

  /** Write or update one memory by key (`memory.set`). */
  remember(memoryKey: string, value: string, scope: Scope & Omit<Body<"memory.set">, "memory_key" | "value"> = {}) {
    const [ids, rest] = splitScope(scope);
    return this.call("memory.set", { memory_key: memoryKey, value, ...rest } as Body<"memory.set">, ids);
  }

  /** Semantic search over every agent's memories in the namespace (`memory.search`); `agentId` narrows. */
  recall(query: string, scope: Scope & Omit<Body<"memory.search">, "query"> = {}) {
    const [ids, rest] = splitScope(scope);
    return this.call("memory.search", { query, ...rest } as Body<"memory.search">, ids);
  }

  /** Grounded answer with citations, or an abstention (`memory.ask`); reads like `recall`. */
  ask(query: string, scope: Scope & Omit<Body<"memory.ask">, "query"> = {}) {
    const [ids, rest] = splitScope(scope);
    return this.call("memory.ask", { query, ...rest } as Body<"memory.ask">, ids);
  }

  /** Extract memories from a conversation's turns (`memory.set_from_messages`). */
  ingest(
    messages: OpInput<"memory.set_from_messages">["messages"],
    scope: Scope & Omit<Body<"memory.set_from_messages">, "messages"> = {},
  ) {
    const [ids, rest] = splitScope(scope);
    return this.call("memory.set_from_messages", { messages, ...rest } as Body<"memory.set_from_messages">, ids);
  }

  /** Tell loom what happened to a memory it served (`memory.outcome`): the feedback loop. */
  outcome(
    memoryKey: string,
    outcome: OpInput<"memory.outcome">["outcome"],
    scope: Scope & Omit<Body<"memory.outcome">, "memory_key" | "outcome"> = {},
  ) {
    const [ids, rest] = splitScope(scope);
    return this.call("memory.outcome", { memory_key: memoryKey, outcome, ...rest } as Body<"memory.outcome">, ids);
  }

  /** One budgeted block of everything relevant for a prompt (`context.pack`). */
  contextPack(body: Body<"context.pack"> = {} as Body<"context.pack">, scope: Scope = {}) {
    return this.call("context.pack", body, scope);
  }

  /**
   * The code pointer block for a task prompt, to put above it before a coding agent
   * starts, built by the rule of the coding-agent plugins' prompt hook: the same query,
   * and the same gate and text for the same answer. `""` when the index does not stand
   * behind its answer or the prompt is one the hook sends no pointer search for. A
   * plugin also sends a request of several lines with its lines, so its answer for such
   * a prompt can differ. One `code.search` on the code namespace `namespace` with no
   * reranker and no model-backed leg; with `serverDefaults` the search runs the ones
   * the deployment configures, a model call each for every block. It sends at most
   * 2,000 characters of the request inside the prompt, with credentials replaced
   * (`pointerRequest(prompt)` is the body). `topK` is the most pointers listed (1 to 5,
   * default 3); `checkoutPrefix` is written before each path (`repo/`); `org` is the
   * namespace's org when it is not this Agent's.
   */
  async pointerBlock(
    prompt: string,
    opts: { namespace: string; topK?: number; checkoutPrefix?: string; org?: string; serverDefaults?: boolean },
  ): Promise<string> {
    const request = searchRequest(prompt, { topK: opts.topK, serverDefaults: opts.serverDefaults });
    if (!request) return "";
    const scope = { namespace: opts.namespace, ...(opts.org ? { org: opts.org } : {}) };
    const reply = await this.call("code.search", { ...request, ...scope } as Body<"code.search">);
    return blockFor(prompt, request, reply, { checkoutPrefix: opts.checkoutPrefix });
  }

  /**
   * Whether this Agent's token may call `op` on its namespace:
   * true / false when known, undefined when the SDK cannot tell — then make the call.
   */
  async canCall(op: string): Promise<boolean | undefined> {
    return (await this.client.capabilities()).canCall(op, this.namespace);
  }

  // ---- what an agent framework holds ---------------------------

  /** A conversation this Agent resumes, appends to and flushes: see `Session`. */
  session(sessionId: string, opts: SessionOptions = {}): Session {
    return new Session(this, sessionId, opts);
  }

  /** Loom's verbs as the model's tools, bound to a scope: see `AgentTools`. */
  tools(scope?: Scope, opts?: AgentToolsOptions): AgentTools;
  /**
   * The tools the server's MCP listing carries on `opts.toolset`, bound to a scope and run
   * over MCP: see `ToolsetTools`, whose `load()` reads the listing.
   */
  tools(scope: Scope, opts: ToolsetToolsOptions): ToolsetTools;
  tools(scope: Scope = {}, opts: AgentToolsOptions | ToolsetToolsOptions = {}): AgentTools | ToolsetTools {
    const given = opts as Partial<AgentToolsOptions & ToolsetToolsOptions>;
    if (given.toolset === undefined) {
      if (given.raiseErrors || given.replyChars !== undefined || given.client !== undefined)
        throw new LoomError("raiseErrors, replyChars and client apply to a toolset's tools");
      return new AgentTools(this, scope, opts as AgentToolsOptions);
    }
    if (given.only !== undefined || given.codeNamespace !== undefined || given.maxResultChars !== undefined)
      throw new LoomError(
        "only, maxResultChars and codeNamespace apply to Loom's verbs; a toolset lists the server's tools whole",
      );
    return new ToolsetTools(this, scope, opts as ToolsetToolsOptions);
  }

  /**
   * A set of writes readers see whole or not at all, in `opts.namespace` (by default this
   * Agent's): parts first, then a marker at `opts.markerUri` (by default `publication/<id>`).
   * See `Publication`.
   */
  publication(publicationId: string, opts: PublicationOptions = {}): Publication {
    return new Publication(this, publicationId, opts);
  }

  /**
   * `hits` less each one tagged `publication:<id>` whose publication has no marker or lists
   * another revision of it: see `publishedOnly`.
   */
  publishedOnly<H extends object>(hits: readonly H[], opts: { namespace?: string } = {}): Promise<H[]> {
    return publishedOnly(this, hits, opts);
  }
}
