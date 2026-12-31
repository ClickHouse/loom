/**
 * A server's MCP toolset as the model's tools (the twin of the Python SDK's
 * `loom.toolset_tools`).
 *
 * `agent.tools(scope, { toolset: "context" })` lists the tools the server's MCP listing
 * carries on that toolset, as the listing gives them, and runs each call over MCP, so a
 * model sees the same names, descriptions, schemas and result text as an MCP client of
 * the same connection:
 *
 *     const tools = await bot.tools({ userId: "u1" }, { toolset: "context" }).load();
 *     const defs = tools.definitions("anthropic");
 *     // ... the model returns a tool call {name, input} ...
 *     const result = await tools.execute(call.name, call.input);
 *     await tools.close();
 *
 * The server cuts a long result to the connection's reply budget and says how to read the
 * rest. The text is returned whole by default. A field the server answered without throws
 * `NotAppliedError` whatever `raiseErrors` says.
 */

import type { Agent, Scope } from "./agent.js";
import { canonicalJson } from "./canonical-json.js";
import { sha256Hex } from "./digest.js";
import { LoomError } from "./errors.js";
import {
  LOOM_OP_HELP,
  MCP_TOOL_OPS,
  NO_DEFAULT_NAMESPACE_OPS,
  OP_BY_NAME,
  type OpName,
  REPLY_CHARS_MAX,
  RUN_WRITE_OPS,
  TOOLSET_MAX_CHARS,
} from "./generated/ops.js";
import { type ListedTool, MCP_PATH, McpSession, mcpAgent, refusalError } from "./mcp-client.js";
import { AUDIENCE, checkApplied } from "./not-applied.js";
import { parseArgs, shaped, type ToolDefinition, type ToolFormat, type ToolSource } from "./tools.js";
import { canonicalToolset } from "./toolsets.js";
import { checkHeaders } from "./transport.js";

/** A listed tool's input schema, as the server sent it. */
export type ListedSchema = Readonly<Record<string, unknown>>;

export interface ToolsetToolsOptions {
  /** The MCP toolset whose listing the tools are, such as `context` or `core+context`. */
  toolset: string;
  /** Throw a refusal's typed error instead of returning its text. */
  raiseErrors?: boolean;
  /** The connection's reply budget in characters, 1 to `REPLY_CHARS_MAX`; unset, the server's. */
  replyChars?: number;
  /** Sent as `X-Loom-Client`. Default `loom-sdk`. */
  client?: string;
}

export interface ToolCallOptions {
  /** Names the model turn on the call's ledger row (`x-loom-prompt-id`). */
  promptId?: string;
  /** Names the tool call on the call's ledger row (`x-loom-tool-call-id`). */
  toolCallId?: string;
  /**
   * Save the full text of a low-risk `code.search` reply before returning only ranked
   * paths and the follow-up note. Applies to simple `bodies: "paths"` replies with up
   * to five hits. A failed save rejects the call. Other replies pass through unchanged.
   */
  compactPaths?: (receipt: string) => void | Promise<void>;
}

// The tool that runs an op it names.
const LOOM_OP = "loom_op";

/**
 * The tools a server lists on one MCP toolset, bound to one Agent and scope.
 *
 * `load()` opens the connection and reads the listing once. The connection runs as the
 * Agent: its name is the MCP client name, which the server takes as the connection's
 * agent, and its namespace goes into each call of an op this SDK knows that names none,
 * but a search, code or tracker call's. The scope's `userId` and `sessionId` go into each
 * call's arguments the model left them out of. The scope's `runId` goes into a write's
 * arguments that name no run, as over HTTP, and is sent as `X-Loom-Run-Id`, the run each
 * call claims: the server files a call that names no run, or names that one, under it when
 * it is an active run of the caller in the token's default namespace, and under the MCP
 * session's own run otherwise, as when the run was begun in an Agent's namespace that is
 * not the token's default. The Agent's audience (`withAudience`), else the client's, goes
 * into the `audience` argument of each call of an op that answers content, as MCP takes
 * it; a call that names another audience throws `LoomError`, and a content answer that
 * does not echo it throws `NotAppliedError`. With an audience, a call that runs no op this
 * SDK knows, such as `loom_activate` or a newer op by its own tool or through `loom_op`,
 * and `instructions` throw `LoomError`: nothing shows that what they answer is kept to the
 * audience. A `loom_op` help call still goes.
 */
export class ToolsetTools implements ToolSource {
  readonly toolset: string;
  private readonly raiseErrors: boolean;
  private readonly session: McpSession;
  private listing: { tools: readonly ListedTool[]; exact: readonly ListedTool[] } | undefined;
  private names: ReadonlySet<string> = new Set();
  private loading: Promise<this> | undefined;

  constructor(
    readonly agent: Agent,
    readonly scope: Scope,
    opts: ToolsetToolsOptions,
  ) {
    const raw = opts.toolset;
    if (typeof raw !== "string" || raw.length === 0 || raw.length > TOOLSET_MAX_CHARS)
      throw new LoomError(
        `toolset must name an MCP listing in 1 to ${TOOLSET_MAX_CHARS} characters, such as context or core+context`,
      );
    const replyChars = opts.replyChars;
    if (replyChars !== undefined && (!Number.isInteger(replyChars) || replyChars < 1 || replyChars > REPLY_CHARS_MAX))
      throw new LoomError(`replyChars must be a whole number from 1 to ${REPLY_CHARS_MAX.toLocaleString("en-US")}`);
    this.toolset = canonicalToolset(raw);
    if (!this.toolset) throw new LoomError("toolset must name an MCP listing, such as context or core+context");
    if (scope.agentId !== undefined) throw new LoomError("agentId applies to Loom's verbs, not to a toolset's tools");
    this.raiseErrors = opts.raiseErrors ?? false;
    const servedAs = mcpAgent(agent.agent);
    if (servedAs !== agent.agent)
      agent.client.transport.log.warn(
        `loom: agent name "${agent.agent}" is not an MCP agent id; a toolset's calls write and are ledgered as "${servedAs || "the server's default MCP agent"}" while this Agent's HTTP calls use "${agent.agent}" — name the Agent in lower-case letters, digits and hyphens, and not as a client name the server aliases, to keep one agent id`,
      );
    this.session = new McpSession(agent.client.transport, {
      toolset: this.toolset,
      ...(replyChars !== undefined ? { replyChars } : {}),
      client: opts.client ?? "loom-sdk",
      agent: agent.agent,
    });
  }

  /**
   * Open the connection and read the listing, once; later calls return at once. A load that
   * fails ends the session it opened, so a caller that never got the tools has none to close.
   */
  load(): Promise<this> {
    if (!this.loading) {
      const loading = this.session.tools().then(
        (listing) => {
          this.listing = listing;
          this.names = new Set(listing.tools.map((t) => t.name));
          return this;
        },
        async (e: unknown) => {
          await this.session.close();
          throw e;
        },
      );
      // A failed load is tried again by the next call.
      loading.catch(() => {
        if (this.loading === loading) this.loading = undefined;
      });
      this.loading = loading;
    }
    return this.loading;
  }

  /** The listed tools in a provider's shape, names, descriptions and schemas as the server sent them. */
  definitions<F extends ToolFormat = "generic">(format?: F): ToolDefinition<F, string, ListedSchema>[] {
    const specs = this.loaded("definitions()").tools.map((t) => ({
      name: t.name,
      description: t.description,
      parameters: t.inputSchema,
    }));
    return shaped(format, specs);
  }

  has(name: string): boolean {
    this.loaded("has()");
    return this.names.has(name);
  }

  /**
   * The instructions the server's `initialize` answered with (`""` for none): how to use
   * the toolset's tools and, for a caller with a token, the caller's authored profile,
   * which the server records as read. An MCP client's host gives them to its model; put
   * them in the model's system prompt. A client with an audience gets `LoomError`: the
   * profile is the caller's own, which no audience narrows.
   */
  get instructions(): string {
    this.loaded("instructions");
    const audience = this.audience();
    if (audience)
      throw new LoomError(
        `instructions hold the caller's own profile, which no audience narrows, and this Agent's calls are read for "${audience}"`,
      );
    return this.session.instructions;
  }

  /**
   * The SHA-256 of the listing as a model reads it: each tool's name, description and
   * input schema, in listing order, as `canonicalJson`, each number as the server printed
   * it. The server's hash of the same listing is equal. A runtime without JSON source text
   * access reads `1.0` as `1`, so a schema holding such a number hashes otherwise there.
   * Throws `LoomError` where Web Crypto is missing.
   */
  async listingSha256(): Promise<string> {
    const rows = this.loaded("listingSha256()").exact.map((t) => [t.name, t.description, t.inputSchema]);
    const digest = await sha256Hex(new TextEncoder().encode(canonicalJson(rows)));
    if (digest === undefined) throw new LoomError("listingSha256 needs Web Crypto, which this runtime lacks");
    return digest;
  }

  /**
   * Run one tool call over MCP. By default the result is the text an MCP client of the
   * same connection reads. A refusal is that text too, unless `raiseErrors` was set. The call
   * waits for its answer as long as an HTTP call of its op does.
   */
  async execute(name: string, args: unknown, opts: ToolCallOptions = {}): Promise<string> {
    // Sent as headers: a value one cannot carry is refused by its option's name.
    if (opts.promptId) checkHeaders(MCP_PATH, { "x-loom-prompt-id": opts.promptId }, "promptId");
    if (opts.toolCallId) checkHeaders(MCP_PATH, { "x-loom-tool-call-id": opts.toolCallId }, "toolCallId");
    await this.load();
    // A copy: the caller's arguments are left as they were.
    const a = { ...parseArgs(args) };
    if (!this.has(name)) throw new LoomError(`${name} is not listed on toolset ${this.toolset}`);
    const [op, inner] = this.addressed(name, a);
    // As over HTTP: the write and its header name the same run.
    stampWrite(op, inner, this.scope.runId);
    const headers = this.agent.client.transport.callHeaders({ runId: this.scope.runId });
    if (opts.promptId) headers["x-loom-prompt-id"] = opts.promptId;
    if (opts.toolCallId) headers["x-loom-tool-call-id"] = opts.toolCallId;
    const reply = await this.session.call(name, a, headers, op);
    const result = reply.result;
    const content = Array.isArray(result.content) ? (result.content as Array<{ type?: unknown; text?: unknown }>) : [];
    const text = content
      .filter((c) => c?.type === "text")
      .map((c) => String(c.text ?? ""))
      .join("\n");
    const structured = result.structuredContent;
    const answer =
      structured && typeof structured === "object" && !Array.isArray(structured)
        ? (structured as Record<string, unknown>)
        : {};
    if (result.isError) {
      if (!this.raiseErrors) return text;
      throw refusalError(op || name, { ...answer, message: text }, reply.requestId, 0);
    }
    const call = {
      data: answer,
      status: 200,
      requestId: reply.requestId,
      schemaVersion: "",
      serverTimingMs: undefined,
      rateLimit: undefined,
      attempts: 1,
    };
    checkApplied(op, inner, call, headers);
    if (opts.compactPaths && op === "code.search" && inner.bodies === "paths" && !inner.explain) {
      const lines = pathLines(result, answer, text);
      if (lines !== undefined) {
        await opts.compactPaths(text);
        return lines;
      }
    }
    return text;
  }

  /** End the MCP session on the server. A failure to end it is logged, not thrown. */
  async close(): Promise<void> {
    await this.session.close();
  }

  private loaded(member: string): { tools: readonly ListedTool[]; exact: readonly ListedTool[] } {
    if (!this.listing) throw new LoomError(`call \`await tools.load()\` before ${member}`);
    return this.listing;
  }

  /** The audience a call is read for: the Agent's `withAudience`, else the client's (`""` for none). */
  private audience(): string {
    return this.agent.callOptions()?.audience || this.agent.client.transport.audience;
  }

  /**
   * The op a call of `name` runs (`""` for none) and the arguments that op reads, with the
   * scope's `userId` and `sessionId` and, for an op this SDK knows but a search, code or
   * tracker op, the Agent's namespace added where the call left them out, and the audience
   * for an op that answers content. A `loom_op` call names its op and carries its arguments
   * under `arguments`. With an audience, a call that runs no op this SDK knows throws
   * `LoomError`.
   */
  private addressed(name: string, a: Record<string, unknown>): [string, Record<string, unknown>] {
    let op: string;
    let inner: Record<string, unknown>;
    if (name !== LOOM_OP) {
      op = MCP_TOOL_OPS[name] ?? "";
      inner = a;
    } else {
      const named = String(a.op ?? "").trim();
      // A help call reads only `op` and `query`.
      if (LOOM_OP_HELP.has(named.toLowerCase())) return ["", {}];
      // As the server reads it: `memory_get` names `memory.get` too.
      op = [named, named.replace("_", ".")].find((n) => Object.hasOwn(OP_BY_NAME, n)) ?? named;
      // As the server reads it: an empty value (`""`, `[]`, `false`, `0`, `null`) is no arguments.
      const raw = a.arguments;
      const given = !raw || (Array.isArray(raw) && raw.length === 0) ? {} : raw;
      // Refused by the server, which says why.
      if (typeof given !== "object" || Array.isArray(given)) return [op, {}];
      inner = { ...(given as Record<string, unknown>) };
      a.arguments = inner;
    }
    const spec = Object.hasOwn(OP_BY_NAME, op) ? OP_BY_NAME[op as OpName] : undefined;
    // An op newer than this SDK gets no namespace: the server may fill none into it.
    const ownNamespace = !spec || NO_DEFAULT_NAMESPACE_OPS.has(op);
    const scoped: Array<[string, string | undefined]> = [
      ["user_id", this.scope.userId],
      ["session_id", this.scope.sessionId],
      ["namespace", ownNamespace ? undefined : this.agent.namespace || undefined],
    ];
    for (const [key, value] of scoped) if (value !== undefined && !(key in inner)) inner[key] = value;
    const audience = this.audience();
    if (!audience) return [op, inner];
    // `loom_activate` answers the primer, which holds the caller's own profile (the server
    // refuses it to a token bound to an audience), and an op newer than this SDK, by its own
    // tool or through `loom_op`, has no applied check to show its answer kept to one.
    if (!spec) {
      const runs = op ? `${name} names "${op}",` : `${name} runs`;
      throw new LoomError(
        `${runs} no op this SDK can keep to an audience, and this Agent's calls are read for "${audience}"`,
      );
    }
    if (spec.appliedFields?.[AUDIENCE] !== undefined) {
      // As HTTP refuses a field that names another audience than the header.
      const asked = String(inner[AUDIENCE] || "").trim();
      if (asked && asked.toLowerCase() !== audience.toLowerCase())
        throw new LoomError(
          `${name} names audience "${asked}", but this Agent's calls are read for "${audience}": send the call without an audience`,
        );
      inner[AUDIENCE] = audience;
    }
    return [op, inner];
  }
}

function onlyField(value: unknown, key: string): unknown {
  if (!value || typeof value !== "object" || Array.isArray(value) || Object.keys(value).length !== 1) return;
  return (value as Record<string, unknown>)[key];
}

/** Any extra field or text could carry a warning the model needs to see. */
function pathLines(result: Record<string, unknown>, answer: Record<string, unknown>, text: string): string | undefined {
  const { content, structuredContent, isError, ...metadata } = result;
  if (Object.keys(metadata).length || (isError !== undefined && isError !== false)) return;
  if (!Array.isArray(content) || content.length !== 1) return;
  const block = content[0];
  if (block?.type !== "text" || block.text !== text || Object.keys(block).length !== 2) return;
  const { results, retrieval_risk, retrieval_confidence, as_of, trace_run_id, note, ...extra } = answer;
  const commit = onlyField(as_of, "commit");
  if (
    Object.keys(extra).length ||
    retrieval_risk !== "low" ||
    typeof retrieval_confidence !== "number" ||
    !Number.isFinite(retrieval_confidence) ||
    retrieval_confidence < 0 ||
    retrieval_confidence > 1 ||
    typeof commit !== "string" ||
    !/^[a-f0-9]{7,64}$/.test(commit) ||
    typeof trace_run_id !== "string" ||
    !/^[a-f0-9]{32}$/.test(trace_run_id) ||
    (note !== undefined && note !== "More hits with bodies=auto.") ||
    !Array.isArray(results) ||
    results.length < 1 ||
    results.length > 5
  )
    return;
  const paths = new Set<string>();
  for (const row of results) {
    const path = onlyField(row, "path");
    if (
      typeof path !== "string" ||
      !/^[A-Za-z0-9_@.$+/-]{1,1024}$/.test(path) ||
      path.startsWith("-") ||
      path.split("/").some((part) => !part || part === "." || part === "..") ||
      paths.has(path)
    )
      return;
    paths.add(path);
  }
  // No allowed key or value contains a colon. An extra member separator
  // catches duplicate keys that a JSON decoder would silently collapse.
  const expected = canonicalJson(structuredContent);
  if (text.split(":").length !== expected.split(":").length) return;
  try {
    if (canonicalJson(JSON.parse(text)) !== expected) return;
  } catch {
    return;
  }
  return note ? [...paths, note].join("\n") : [...paths].join("\n");
}

/** Carry `runId` on a write's arguments that name no run of their own (the Python SDK's `stamp_write`). */
function stampWrite(op: string, inner: Record<string, unknown>, runId: string | undefined): void {
  if (runId && RUN_WRITE_OPS.has(op as OpName) && (!inner.run_id || inner.run_id === "-")) inner.run_id = runId;
}
