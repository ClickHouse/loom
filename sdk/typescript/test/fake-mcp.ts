/**
 * A fake Loom MCP endpoint behind a `fetch`, for the toolset helper's tests: `initialize`
 * with the `_meta.loom` echo and any instructions, `tools/list` in pages, `tools/call` answered by `onCall` and
 * `DELETE /mcp`. `fetch` keeps every request it was sent.
 */
import { Agent } from "../src/agent.js";
import { PROTOCOL_VERSION } from "../src/mcp-client.js";

/** A small `context`-like listing: search, fetch and the op router. */
export const LISTING: ReadonlyArray<{ name: string; description: string; inputSchema: Record<string, unknown> }> = [
  {
    name: "loom_search",
    description: "Search the namespace's documents and memories.",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", minLength: 1 },
        contains: { type: "string" },
        top_k: { type: "integer", minimum: 1, maximum: 50, default: 10 },
      },
      required: ["query"],
    },
  },
  {
    name: "loom_fetch",
    description: "Read documents by source URI.",
    inputSchema: {
      type: "object",
      properties: {
        source_uri: { type: "string", maxLength: 512 },
        items: { type: "array", items: { type: "object" } },
      },
    },
  },
  {
    name: "loom_op",
    description: "Run a Loom op by name; op=help lists them.",
    inputSchema: {
      type: "object",
      properties: { op: { type: "string" }, arguments: { type: "object" }, query: { type: "string" } },
      required: ["op"],
    },
  },
];

/** One request the fake was sent. */
export interface Sent {
  /** `DELETE`, or the JSON-RPC method of a POST. */
  rpc: string;
  url: URL;
  headers: Headers;
  body: Record<string, unknown> | undefined;
}

export interface FakeMcpOptions {
  tools?: readonly unknown[];
  pages?: number;
  /** The `initialize` result's `_meta`; unset, it echoes the toolset asked for; `null` sends none. */
  meta?: unknown;
  version?: string;
  /** The `initialize` result's `instructions`; unset, it sends none. */
  instructions?: string;
  /** The text of the one `tools/list` result, served as it is in place of `tools`. */
  listText?: string;
  onCall?: (params: Record<string, unknown>, n: number) => Record<string, unknown> | Response;
}

/** A `tools/call` result. */
export function toolResult(
  structured: Record<string, unknown> | undefined,
  text: string,
  error = false,
): Record<string, unknown> {
  return {
    content: [{ type: "text", text }],
    ...(structured !== undefined ? { structuredContent: structured } : {}),
    ...(error ? { isError: true } : {}),
  };
}

function rpc(id: unknown, result: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify({ jsonrpc: "2.0", id, result }), {
    status: 200,
    headers: { "Content-Type": "application/json", "X-Request-Id": "rid-1", ...headers },
  });
}

export class FakeMcp {
  readonly requests: Sent[] = [];
  sessions = 0;
  private readonly tools: readonly unknown[];
  private readonly pages: number;

  constructor(private readonly opts: FakeMcpOptions = {}) {
    this.tools = opts.tools ?? LISTING;
    this.pages = opts.pages ?? 2;
  }

  methods(): string[] {
    return this.requests.filter((r) => r.url.pathname === "/mcp").map((r) => r.rpc);
  }

  calls(): Sent[] {
    return this.requests.filter((r) => r.rpc === "tools/call");
  }

  /** An Agent whose transport this fake answers, with the client's `audience`. */
  agent(namespace = "support", audience?: string): Agent {
    return new Agent("acme", namespace, "bot", {
      baseUrl: "http://example.invalid",
      fetch: this.fetch,
      logLevel: "off",
      audience,
    });
  }

  readonly fetch = async (input: string, init: RequestInit): Promise<Response> => {
    const url = new URL(input);
    const body = init.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
    const method = init.method === "DELETE" ? "DELETE" : String(body?.method ?? "?");
    this.requests.push({ rpc: method, url, headers: new Headers(init.headers), body });
    if (url.pathname !== "/mcp") return new Response("{}", { status: 200 });
    if (method === "DELETE") return new Response(JSON.stringify({ session_id: "" }), { status: 200 });
    const id = body?.id;
    if (method === "initialize") {
      this.sessions += 1;
      const result: Record<string, unknown> = { protocolVersion: this.opts.version ?? PROTOCOL_VERSION };
      if (this.opts.meta === undefined)
        result._meta = { loom: { toolset: url.searchParams.get("toolset"), reply_chars: null } };
      else if (this.opts.meta !== null) result._meta = this.opts.meta;
      if (this.opts.instructions !== undefined) result.instructions = this.opts.instructions;
      return rpc(id, result, { "Mcp-Session-Id": `s${this.sessions}` });
    }
    if (method === "notifications/initialized") return new Response(null, { status: 202 });
    if (method === "tools/list") {
      if (this.opts.listText !== undefined)
        return new Response(`{"jsonrpc":"2.0","id":${JSON.stringify(id)},"result":${this.opts.listText}}`, {
          headers: { "Content-Type": "application/json" },
        });
      const size = this.tools.length ? Math.ceil(this.tools.length / this.pages) : 1;
      const params = (body?.params ?? {}) as { cursor?: string };
      const start = Number(params.cursor ?? 0);
      const page: Record<string, unknown> = { tools: this.tools.slice(start, start + size) };
      if (start + size < this.tools.length) page.nextCursor = String(start + size);
      return rpc(id, page);
    }
    if (method === "tools/call") {
      const onCall = this.opts.onCall ?? (() => toolResult({ found: true }, "ok"));
      const reply = onCall(body?.params as Record<string, unknown>, this.calls().length);
      return reply instanceof Response ? reply : rpc(id, reply);
    }
    throw new Error(`unexpected MCP method ${method}`);
  };
}
