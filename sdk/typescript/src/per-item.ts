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
 */

import type { Logger } from "./logging.js";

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

/** `value` as a setting of `automaticPerItem`, or `undefined` when it is not one. */
export function checkedAutomaticPerItem(value: unknown): AutomaticPerItem | undefined {
  return value === true || value === false || value === "own" ? value : undefined;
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
    `${kind.name} left out ${count} ${count === 1 ? "document" : "documents"} you may read: a client built with ` +
    "automaticPerItem: true reads the documents served through their own access lists, within each collection's limit";
  const proc = (globalThis as { process?: { emitWarning?: EmitWarning } }).process;
  if (typeof proc?.emitWarning === "function") proc.emitWarning(message, { type: PER_ITEM_WARNING });
  else log.warn(message);
}
