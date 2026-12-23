/**
 * A minimal MCP client of one Loom server: the handshake, the listing and tool calls
 * (the twin of the Python SDK's `loom._mcp_client`).
 *
 * `McpSession` speaks JSON-RPC over the Agent's `Transport` to `POST /mcp`, so a call
 * carries the Agent's credential, its 401 refresh and its 429 pacing, and nothing else of
 * the HTTP surface. It reads JSON replies only. The session keeps no state but its
 * `Mcp-Session-Id`.
 */

import { errorFromResponse, LoomError, NotFound } from "./errors.js";
import { CODE_STATUS, MCP_AGENT_ALIASES, MCP_AGENT_MAX_CHARS } from "./generated/ops.js";
import { notAppliedError } from "./not-applied.js";
import { checkHeaders, type Transport } from "./transport.js";
import { SDK_VERSION } from "./version.js";

/** The MCP protocol version this client speaks. */
export const PROTOCOL_VERSION = "2025-11-25";
/** The most `tools/list` pages one listing may take. */
export const MAX_LIST_PAGES = 20;

/** The route MCP is served on. */
export const MCP_PATH = "/mcp";
const SESSION_HEADER = "Mcp-Session-Id";

/**
 * The agent id the server makes of the MCP client name `name`: lower-cased, each run of
 * characters other than ASCII letters and digits made one hyphen, trimmed of hyphens and
 * cut to `MCP_AGENT_MAX_CHARS` characters (`""` when nothing is left, which the server
 * replaces with its default), then taken as the id `MCP_AGENT_ALIASES` gives it, if any.
 */
export function mcpAgent(name: string): string {
  const slug = name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, MCP_AGENT_MAX_CHARS);
  return MCP_AGENT_ALIASES.get(slug) ?? slug;
}

/**
 * The typed error of a coded MCP answer `detail`: the class its status picks, else the
 * class its code names (`CODE_STATUS`), else `fallbackStatus`'s, carrying the wait the
 * server put in `retry_after_s`, since MCP has no Retry-After header.
 */
export function refusalError(
  op: string,
  detail: Record<string, unknown>,
  requestId: string,
  fallbackStatus: number,
): LoomError {
  const status = Number.isInteger(detail.status)
    ? (detail.status as number)
    : (CODE_STATUS.get(String(detail.code ?? "")) ?? fallbackStatus);
  const wait = detail.retry_after_s;
  const retryAfterS = typeof wait === "number" && Number.isFinite(wait) && wait >= 0 ? wait : undefined;
  return errorFromResponse(op, status, { detail }, requestId, retryAfterS);
}

/** A tool as the server's `tools/list` sends it. */
export interface ListedTool {
  readonly name: string;
  readonly description: string;
  readonly inputSchema: Readonly<Record<string, unknown>>;
  readonly [key: string]: unknown;
}

/**
 * The listing twice over: `tools` as JSON reads it, and `exact`, the same tools with each
 * number kept as the server printed it (`1.0` stays `1.0`), which a hash of the listing
 * is taken over so it equals the server's.
 */
export interface Listing {
  readonly tools: readonly ListedTool[];
  readonly exact: readonly ListedTool[];
}

/** A JSON-RPC answer's `result`, and the request id the server echoed. */
export interface McpReply {
  readonly result: Record<string, unknown>;
  readonly requestId: string;
}

export interface McpSessionOptions {
  /** The toolset the connection lists, canonical (`canonicalToolset`). */
  toolset: string;
  /** The connection's reply budget in characters; unset, the server's. */
  replyChars?: number;
  /** Sent as `X-Loom-Client` on every request. */
  client: string;
  /**
   * The `clientInfo.name` of `initialize`, which the server takes as the connection's
   * agent: the one its writes and ledger rows name.
   */
  agent: string;
}

/**
 * One MCP connection on `/mcp?toolset=<toolset>[&reply_chars=<n>]`.
 *
 * The handshake runs once, on first use: `initialize`, whose `_meta.loom` must echo the
 * toolset this session asked for and, when it sent one, the connection's reply ceiling,
 * then `notifications/initialized`. `instructions` holds the instructions `initialize`
 * answered with (`""` for none). `agent` is the client name the server takes as the
 * connection's agent. `client` is sent as `X-Loom-Client` on every request, beside
 * `x-loom-caller-type: sdk`; one a header cannot carry throws here.
 */
export class McpSession {
  instructions = "";
  private readonly query: Record<string, string>;
  private readonly headers: Record<string, string>;
  private sessionId: string | undefined;
  private opening: Promise<void> | undefined;
  private nextId = 0;

  constructor(
    private readonly transport: Transport,
    private readonly opts: McpSessionOptions,
  ) {
    checkHeaders(MCP_PATH, { "X-Loom-Client": opts.client }, "client");
    this.query = { toolset: opts.toolset };
    if (opts.replyChars !== undefined) this.query.reply_chars = String(opts.replyChars);
    this.headers = {
      "MCP-Protocol-Version": PROTOCOL_VERSION,
      "X-Loom-Client": opts.client,
      "x-loom-caller-type": "sdk",
    };
  }

  /**
   * The listing, every page of it, each tool as the server sent it. Throws `LoomError` for
   * a listing that does not end within `MAX_LIST_PAGES` pages, one that lists no tool and a
   * tool without its name, description or input schema.
   */
  async tools(): Promise<Listing> {
    await this.handshake();
    const tools: ListedTool[] = [];
    const exact: ListedTool[] = [];
    let cursor: string | undefined;
    for (let page = 0; ; page++) {
      if (page === MAX_LIST_PAGES) throw new LoomError(`tools/list did not end within ${MAX_LIST_PAGES} pages`);
      const { text, reply } = await this.rpc("tools/list", cursor ? { cursor } : {});
      tools.push(...((reply.result.tools as ListedTool[] | undefined) ?? []));
      const kept = keepingNumbers(text) as { result?: { tools?: ListedTool[] } };
      exact.push(...(kept.result?.tools ?? []));
      cursor =
        typeof reply.result.nextCursor === "string" && reply.result.nextCursor ? reply.result.nextCursor : undefined;
      if (!cursor) break;
    }
    if (!tools.length) throw new LoomError(`toolset ${this.opts.toolset} lists no tools on this server`);
    for (const tool of tools as unknown[]) {
      const t = tool as Record<string, unknown> | null;
      if (
        typeof t !== "object" ||
        t === null ||
        typeof t.name !== "string" ||
        typeof t.description !== "string" ||
        typeof t.inputSchema !== "object" ||
        t.inputSchema === null
      )
        throw new LoomError("tools/list answered a tool without its name, description or schema");
    }
    return { tools, exact };
  }

  /**
   * `tools/call` once, waiting as long as a call of the op `timeoutOf` names does
   * (`Transport.request`). A 404 is the MCP transport's answer for a session the server no
   * longer knows, which a Loom server, taking any session id, never sends: the session is
   * opened again and the call sent once more, as the transport asks of a client. Nothing
   * else is resent, since a write routed by `loom_op` is not idempotent.
   */
  async call(
    name: string,
    args: Record<string, unknown>,
    headers: Record<string, string>,
    timeoutOf?: string,
  ): Promise<McpReply> {
    await this.handshake();
    const params = { name, arguments: args };
    const expired = this.sessionId;
    try {
      return (await this.rpc("tools/call", params, headers, timeoutOf)).reply;
    } catch (e) {
      if (!(e instanceof NotFound)) throw e;
      await this.handshake(expired);
      return (await this.rpc("tools/call", params, headers, timeoutOf)).reply;
    }
  }

  /**
   * End the session on the server (`DELETE /mcp`) and forget it. A failure is logged, not
   * thrown: the server ends an idle session itself, and a close in a `finally` must not
   * replace the error its block threw. A handshake in flight is waited for, so the session
   * it opens is ended too.
   */
  async close(): Promise<void> {
    await this.opening?.catch(() => {});
    const session = this.sessionId;
    this.sessionId = undefined;
    this.opening = undefined;
    if (!session) return;
    try {
      const res = await this.transport.request("DELETE", MCP_PATH, {
        query: this.query,
        headers: this.sent({}, session),
      });
      // An unread body holds its connection until it is collected.
      await res.body?.cancel();
    } catch (e) {
      this.transport.log.warn(`loom: ending the MCP session failed; the server ends it once idle: ${String(e)}`);
    }
  }

  /**
   * Open the session unless it is open, or being opened; with `expired`, open it again
   * when the session the server refused is still the current one.
   */
  private handshake(expired?: string): Promise<void> {
    if (this.opening && (expired === undefined || this.sessionId !== expired)) return this.opening;
    this.sessionId = undefined;
    const opening = this.open();
    this.opening = opening;
    // A failed handshake is tried again by the next call.
    opening.catch(() => {
      if (this.opening === opening) this.opening = undefined;
    });
    return opening;
  }

  private async open(): Promise<void> {
    const clientInfo = { name: this.opts.agent, version: SDK_VERSION };
    const { reply } = await this.rpc("initialize", { protocolVersion: PROTOCOL_VERSION, capabilities: {}, clientInfo });
    const version = reply.result.protocolVersion;
    if (version !== PROTOCOL_VERSION)
      throw new LoomError(`server speaks MCP ${String(version)}; this SDK speaks ${PROTOCOL_VERSION}`);
    const meta = reply.result._meta as { loom?: { toolset?: unknown; reply_chars?: unknown } } | undefined;
    const echo = meta?.loom ?? {};
    if (echo.toolset !== this.opts.toolset) throw notAppliedError("MCP initialize", ["toolset"], false);
    if (this.opts.replyChars !== undefined && !Number.isInteger(echo.reply_chars))
      throw notAppliedError("MCP initialize", ["reply_chars"], false);
    const instructions = reply.result.instructions;
    this.instructions = typeof instructions === "string" ? instructions : "";
    const res = await this.transport.request("POST", MCP_PATH, {
      json: { jsonrpc: "2.0", method: "notifications/initialized" },
      query: this.query,
      headers: this.sent({}),
    });
    await res.body?.cancel();
  }

  private async rpc(
    method: string,
    params: Record<string, unknown>,
    headers: Record<string, string> = {},
    timeoutOf?: string,
  ): Promise<{ text: string; reply: McpReply }> {
    const rpc = { jsonrpc: "2.0", id: ++this.nextId, method, params };
    const res = await this.transport.request("POST", MCP_PATH, {
      json: rpc,
      query: this.query,
      headers: this.sent(headers),
      timeoutOf,
    });
    const requestId = res.headers.get("X-Request-Id") ?? "";
    if (!(res.headers.get("Content-Type") ?? "").toLowerCase().includes("json")) {
      // A stream holds its connection open until it is cancelled.
      await res.body?.cancel();
      throw new LoomError("the server answered MCP as a stream; this SDK reads JSON replies", { requestId });
    }
    if (method === "initialize") this.sessionId = res.headers.get(SESSION_HEADER) || undefined;
    const text = await res.text();
    let answer: { result?: unknown; error?: unknown };
    try {
      answer = JSON.parse(text);
    } catch (e) {
      throw new LoomError(`${method}: the server's MCP answer is not JSON`, { cause: e, requestId });
    }
    if (answer?.error && typeof answer.error === "object") throw rpcError(answer.error as RpcError, requestId);
    const result = answer?.result;
    if (!result || typeof result !== "object" || Array.isArray(result))
      throw new LoomError(`${method}: the server's MCP answer holds no result`, { requestId });
    return { text, reply: { result: result as Record<string, unknown>, requestId } };
  }

  /** The headers of one request: the call's own, then the session's. */
  private sent(headers: Record<string, string>, session = this.sessionId): Record<string, string> {
    return { ...headers, ...this.headers, ...(session ? { [SESSION_HEADER]: session } : {}) };
  }
}

interface RpcError {
  code?: unknown;
  message?: unknown;
  data?: unknown;
}

/**
 * The error for a JSON-RPC `error`: the typed Loom error when its `data` names a Loom code
 * (a 5xx or 401 the server raised), else `LoomError`. Either keeps the RPC code as
 * `detail.rpc_code` and the message.
 */
function rpcError(error: RpcError, requestId: string): LoomError {
  const message = String(error.message ?? "");
  const data = error.data && typeof error.data === "object" ? (error.data as Record<string, unknown>) : {};
  const detail: Record<string, unknown> = { message, ...data, rpc_code: error.code };
  // A coded error whose status and code say nothing more is a 5xx, as the server reads one.
  if (detail.code) return refusalError(MCP_PATH, detail, requestId, 500);
  return new LoomError(`MCP error ${String(error.code)}: ${message}`, { requestId, detail });
}

type RawJson = (text: string) => unknown;
const rawJson = (JSON as unknown as { rawJSON?: RawJson }).rawJSON;

/**
 * `text` parsed with each number kept as written, where the runtime can (JSON source text
 * access); elsewhere as `JSON.parse` reads it.
 */
export function keepingNumbers(text: string): unknown {
  if (!rawJson) return JSON.parse(text);
  return JSON.parse(text, (_key, value, context?: { source?: string }) =>
    typeof value === "number" && context?.source !== undefined ? rawJson(context.source) : value,
  );
}
