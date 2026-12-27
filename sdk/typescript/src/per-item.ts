/**
 * Per-item content in the reads a client makes on its own (the TypeScript twin of
 * `loom.per_item`).
 *
 * A per-item document is one Loom serves through its own access list, as each copy of a
 * source whose items say who may open them. A read the client makes on its own, not at a
 * model's or a person's choice (a framework's recall callback, a retriever), goes through
 * `Agent.automaticRead`: it sends `include_per_item` with the client's `automaticPerItem`
 * and the header `X-Loom-Read: automatic`. At `"own"`, the default, and at `false` a
 * document search serves no per-item document; at `true` it serves every one the caller's
 * per-item check admits, within each collection's `recall_per_item` limit. What each value
 * asks of other reads is in docs/architecture/access-lists.md ("Which reads serve per-item
 * content").
 *
 * A reader of documents whose answer left out per-item documents the caller may read says
 * so once per process (`warnLeftOut`): a `LoomPerItemWarning` process warning where the
 * runtime has one, else a line on the client's logger.
 *
 * A framework store, session or chat memory reads back its own scope as an automatic read:
 * a row there that carries per-item content, one its token kept or labelled, comes back
 * when the token's per-item check admits its documents, at `true`, and at `"own"` when the
 * token wrote it. Of the rows other writers drew from per-item documents, a memory recall
 * serves those the check admits at `true` alone. A save that drew on per-item content can
 * be kept for the caller's person, filed under that person's user, as the write's answer
 * says (`withheld.kept_in`). A `memory.get`, `memory.list` or `memory.bulk_get` the client
 * makes on its own at `"own"` or `true` reads the caller's own kept rows of the namespace
 * back whatever user it names; at `false` it takes none filed under another user
 * (`readBackUser`). A row kept in another namespace than the store reads, or under another
 * user than a reader of one user reads (`memory.get` and the rest at `false`, a recall
 * through `memory.search` or `context.pack` under a named user, or a store that checks the
 * user of each row it reads), is never read back, so the writer warns of it (`warnKept`,
 * `LoomKeptWriteWarning`).
 */

import { LoomError } from "./errors.js";
import type { KeptIn, Withheld } from "./generated/ops.js";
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
 * What an answer's `include_per_item` entry counts as left out by the request's own
 * `include_per_item` that the caller may read: 0 when it has no such entry, when the count
 * failed, or when a collection limit left the content out (`clamped`).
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

/** A write's `withheld` that names where its row is kept, as `keptElsewhere` returns it. */
export type Kept = Withheld & { kept_in: KeptIn };

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}

/**
 * The `withheld` of each row a write's answer kept where its writer does not read it back:
 * its `withheld.kept_in` names another namespace than `namespace` or, for a writer whose
 * reads are scoped to `userId`, another user. A writer that reads back through
 * `memory.get`, `memory.list` or `memory.bulk_get` passes `readBackUser`'s user. The answer
 * itself for a write of one row, each row of its `written` for a write of many.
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
 * The user a writer that reads its rows back through `memory.get`, `memory.list` or
 * `memory.bulk_get` under `userId` passes to `keptElsewhere` and `warnKept`, given the
 * client's `automaticPerItem`: `userId` at `false`, where those reads take no row filed
 * under another user; none at `"own"` and `true`, where they serve the token's own kept
 * rows whatever user they name.
 */
export function readBackUser(setting: AutomaticPerItem, userId: string): string | undefined {
  return setting === false ? userId : undefined;
}

/**
 * What `writer` says of the rows its save kept where it does not read them back
 * (`keptElsewhere`): how many, each place they are kept and the ways forward the answer
 * offers. `kept` holds at least one row; an empty one throws a `LoomError`.
 */
export function keptMessage(writer: string, kept: Kept[]): string {
  if (!kept.length) throw new LoomError("keptMessage needs a row keptElsewhere returned");
  const places = new Set(
    kept.map(({ kept_in: where }) => `namespace '${where.namespace}' under user '${where.user_id}'`),
  );
  const ways = new Set<string>();
  for (const withheld of kept) {
    for (const way of Array.isArray(withheld.ways_forward) ? withheld.ways_forward : []) {
      if (!record(way)?.route) continue;
      const how = way.link || way.change;
      ways.add(how ? `${way.route} (${how})` : String(way.route));
    }
  }
  const rows = kept.length === 1 ? "1 saved row was" : `${kept.length} saved rows were`;
  const scopes = places.size === 1 ? "a scope" : "scopes";
  const text = `${writer}: ${rows} kept in ${[...places].join(" and ")}, ${scopes} it does not read back`;
  return ways.size ? `${text}; ways forward: ${[...ways].join(", ")}` : text;
}

/**
 * Warn when `answer` kept rows of `writer`'s save where it does not read them back: outside
 * `namespace` or, for a writer whose reads are scoped to `userId` (`keptElsewhere`), under
 * another user (`keptMessage`). A `LoomKeptWriteWarning` process warning where the runtime has one, else
 * a line on `log`.
 */
export function warnKept(writer: object, answer: unknown, namespace: string, log: Logger, userId?: string): void {
  const kept = keptElsewhere(answer, namespace, userId);
  if (kept.length) emit(keptMessage(writer.constructor.name, kept), KEPT_WRITE_WARNING, log);
}
