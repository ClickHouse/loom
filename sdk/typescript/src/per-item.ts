/**
 * Per-item content in the reads a client makes on its own (the TypeScript twin of
 * `loom.per_item`).
 *
 * A per-item document is one Loom serves through its own access list, as each copy of a
 * source whose items say who may open them; a per-item row is a memory drawn from such a
 * document, or kept in one person's own scope because it drew on one. A read the client
 * makes on its own, not at a model's or a person's choice (a framework's recall callback,
 * a retriever), goes through `Agent.automaticRead`: it sends `include_per_item` with the
 * client's `automaticPerItem` and the header `X-Loom-Read: automatic`. `"own"`, the
 * default, serves no per-item document and only the per-item rows the caller's principal
 * wrote; `false` serves none; `true` serves every one the caller's per-item check admits,
 * within each collection's `recall_per_item` limit.
 *
 * A reader of documents whose answer left out per-item documents the caller may read says
 * so once per process (`warnLeftOut`): a `LoomPerItemWarning` process warning where the
 * runtime has one, else a line on the client's logger.
 *
 * A framework store, session or chat memory reads back its own scope, which holds the rows
 * its token kept or labelled. A save that drew on per-item content can be kept in another
 * namespace, or under another user, than the store reads, as the write's answer says
 * (`withheld.kept_in`); the store does not read such a row back, so it warns of it
 * (`warnKept`, `LoomKeptWriteWarning`).
 */

import type { Logger } from "./logging.js";
import type { CallOptions } from "./transport.js";

/** What a read the client makes on its own asks of per-item content. */
export type AutomaticPerItem = boolean | "own";

export const DEFAULT_AUTOMATIC_PER_ITEM: AutomaticPerItem = "own";
/** The request field every content read takes. */
export const PER_ITEM_FIELD = "include_per_item";
/** The request header that marks a read the client made on its own, and its value. */
export const READ_HEADER = "X-Loom-Read";
export const AUTOMATIC_READ = "automatic";
/** The `type` of the process warning `warnLeftOut` emits. */
export const PER_ITEM_WARNING = "LoomPerItemWarning";
/** The `type` of the process warning `warnKept` emits. */
export const KEPT_WRITE_WARNING = "LoomKeptWriteWarning";

/** `value` as a setting of `automaticPerItem`, or `undefined` when it is not one. */
export function asAutomaticPerItem(value: unknown): AutomaticPerItem | undefined {
  return value === true || value === false || value === "own" ? value : undefined;
}

/**
 * `body` and `opts` of a read the client makes on its own (`Agent.automaticRead`): the body
 * carries `setting` as `include_per_item`, replacing one it has, and the options mark the
 * request `X-Loom-Read: automatic`.
 */
export function automaticReadOf<B extends object>(
  body: B,
  setting: AutomaticPerItem,
  opts?: CallOptions,
): { body: B; opts: CallOptions } {
  return { body: { ...body, [PER_ITEM_FIELD]: setting }, opts: { ...opts, automaticRead: true } };
}

/**
 * How many per-item documents and rows the caller may read an answer left out by the
 * request's own `include_per_item`: its `include_per_item` entry's count, 0 when it has
 * none, when the count failed, or when a collection limit left them out (`clamped`).
 */
export function leftOut(answer: unknown): number {
  const applied = (answer as { applied?: unknown } | null | undefined)?.applied;
  if (!Array.isArray(applied)) return 0;
  for (const entry of applied) {
    if (entry === null || typeof entry !== "object") continue;
    const { field, reason, left_out: count } = entry as Record<string, unknown>;
    if (field !== PER_ITEM_FIELD) continue;
    return reason === "left_out" && Number.isInteger(count) && (count as number) > 0 ? (count as number) : 0;
  }
  return 0;
}

// The reader classes that warned in this process.
const warned = new Set<unknown>();

type EmitWarning = (message: string, options: { type: string }) => void;

/**
 * Warn, once per process for each reader class, that `answer` left out per-item documents
 * the caller may read (`leftOut`), naming the count and the client setting that reads them.
 */
export function warnLeftOut(reader: object, answer: unknown, log: Logger): void {
  const count = leftOut(answer);
  if (!count) return;
  const kind = reader.constructor;
  if (warned.has(kind)) return;
  warned.add(kind);
  const message =
    `${kind.name} left out ${count} ${count === 1 ? "document" : "documents"} you may read: set automaticPerItem: true ` +
    "on the client to read the documents served through their own access lists, within each collection's limit";
  emit(message, PER_ITEM_WARNING, log);
}

function emit(message: string, type: string, log: Logger): void {
  const proc = (globalThis as { process?: { emitWarning?: EmitWarning } }).process;
  if (typeof proc?.emitWarning === "function") proc.emitWarning(message, { type });
  else log.warn(message);
}

/** Where a write's answer kept a row it withheld from the namespace written to. */
export interface KeptIn {
  namespace: string;
  user_id: string;
}

/** A way forward a write's answer offers for a row it withheld: a setting to change or a page to open. */
export interface WayForward {
  route: string;
  change?: string | null;
  link?: string | null;
}

/** What a write's answer says of a row it withheld: where it is kept (null on a labelled row) and the ways forward. */
export interface Withheld {
  kept_in?: KeptIn | null;
  ways_forward?: WayForward[];
}

/** A `withheld` that names where its row is kept, as `keptElsewhere` returns it. */
export type Kept = Withheld & { kept_in: KeptIn };

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}

/**
 * The `withheld` of each row a write's answer kept where its writer does not read it back:
 * its `withheld.kept_in` names another namespace than `namespace` or, for a writer whose
 * reads are scoped to `userId`, another user. The answer itself for a write of one row, each
 * row of its `written` for a write of many.
 */
export function keptElsewhere(answer: unknown, namespace: string, userId?: string): Kept[] {
  const written = record(answer)?.written;
  const rows = [answer, ...(Array.isArray(written) ? written : [])];
  const kept: Kept[] = [];
  for (const row of rows) {
    const withheld = record(record(row)?.withheld);
    const keptIn = record(withheld?.kept_in);
    if (withheld && keptIn && (keptIn.namespace !== namespace || (userId !== undefined && keptIn.user_id !== userId))) {
      kept.push(withheld as unknown as Kept);
    }
  }
  return kept;
}

/**
 * What `writer` says of the rows its save kept where it does not read them back
 * (`keptElsewhere`): how many, where they are kept and the ways forward the answer offers.
 */
export function keptMessage(writer: string, kept: Kept[]): string {
  const where = kept[0].kept_in;
  const ways = new Set<string>();
  for (const withheld of kept) {
    for (const way of Array.isArray(withheld.ways_forward) ? withheld.ways_forward : []) {
      if (!record(way)?.route) continue;
      const how = way.link || way.change;
      ways.add(how ? `${way.route} (${how})` : String(way.route));
    }
  }
  const rows = kept.length === 1 ? "1 saved row was" : `${kept.length} saved rows were`;
  const text =
    `${writer}: ${rows} kept in namespace '${where.namespace}' under user '${where.user_id}', ` +
    "a scope it does not read back";
  return ways.size ? `${text}; ways forward: ${[...ways].join(", ")}` : text;
}

/**
 * Warn when `answer` kept rows of `writer`'s save where it does not read them back: outside
 * `namespace` or, for a writer whose reads are scoped to `userId`, under another user
 * (`keptMessage`). A `LoomKeptWriteWarning` process warning where the runtime has one, else
 * a line on `log`.
 */
export function warnKept(writer: object, answer: unknown, namespace: string, log: Logger, userId?: string): void {
  const kept = keptElsewhere(answer, namespace, userId);
  if (kept.length) emit(keptMessage(writer.constructor.name, kept), KEPT_WRITE_WARNING, log);
}
