import type { CostLine, MemoryRead, ServedMemory, SessionCost, SessionReceipt } from "../api/session";

/** One served memory of `team`, unchanged since and with no signal; `over` sets the rest. */
export function servedMemory(memory_key: string, over: Partial<ServedMemory> = {}): ServedMemory {
  return {
    namespace: "team",
    memory_key,
    version: "1",
    since: "current",
    pinned: false,
    verified: false,
    used: false,
    likely_used: false,
    misled: false,
    ...over,
  };
}

/** One memory read: `acme/ch-port` at the start of the session; `over` sets the rest. */
export function memoryRead(over: Partial<MemoryRead> = {}): MemoryRead {
  return {
    ts: "2026-12-10T10:00:00Z",
    request_id: "req-1",
    trigger: "session_start",
    cause: "",
    operation: "context.pack",
    items: [servedMemory("acme/ch-port")],
    ...over,
  };
}

export const costOf = (usd: number, over: Partial<CostLine> = {}): CostLine => ({
  usd,
  input_tokens: 0,
  output_tokens: 0,
  embedding_tokens: 0,
  estimated: false,
  unpriced_calls: 0,
  ...over,
});

/** $4.16 in three lines and nothing left out; `over` sets the rest. */
export function sessionCost(over: Partial<SessionCost> = {}): SessionCost {
  return {
    agent_model: costOf(4.1234, { input_tokens: 1_200_000, output_tokens: 38_000 }),
    loom_requests: costOf(0.0112, { input_tokens: 41_000, embedding_tokens: 9_000 }),
    loom_background: costOf(0.0254, { input_tokens: 88_000, output_tokens: 6_000, estimated: true }),
    total: costOf(4.16, {
      input_tokens: 1_329_000,
      output_tokens: 44_000,
      embedding_tokens: 9_000,
      estimated: true,
    }),
    partial: [],
    shared_work_note: "Consolidation and repository indexing are shared work, not part of a session.",
    ...over,
  };
}

/** A `session.receipt` answer with `reads` and `sessionCost()`; `over` sets the rest. */
export function receiptOf(reads: MemoryRead[], over: Partial<SessionReceipt> = {}): SessionReceipt {
  return {
    session_id: "sess-0001-aaaa-bbbb",
    client: "claude-code",
    first_ts: reads[0]?.ts ?? null,
    last_ts: reads.at(-1)?.ts ?? null,
    own: true,
    running: false,
    empty_reason: "",
    cost: sessionCost(),
    reads,
    totals: { reads: reads.length, memories: reads.reduce((n, r) => n + r.items.length, 0) },
    silent: { total: 0, by_reason: {} },
    silent_known: false,
    coverage: { receipts_on: true, kept_since: null, truncated: false, starts_before: false },
    next_cursor: "",
    ...over,
  };
}

/** The answer for a session the caller sees nothing of. */
export const noReceipt = (): SessionReceipt =>
  receiptOf([], { empty_reason: "no_such_session", cost: null, reads: null, totals: null, coverage: null, own: false });
