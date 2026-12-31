// The receipts of source purges in words: the `knowledge.source.copies_purged` audit rows a
// source's purge writes once no live copy of it is left.
import { parseAuditSubject, type AuditEntry } from "../api/auditLog";
import { kindLabel } from "./knowledgeSources";
import { causeBy } from "./legalHolds";

export const COPIES_PURGED = "knowledge.source.copies_purged";

export interface SourcePurge {
  key: string;
  source: string;
  /** When no live copy of the source was left, ISO UTC; the row's time when unsaid. */
  doneAt: string;
  words: string;
}

/** What a receipt says in place of its counts where the server withheld them. */
const PURGE_COUNTS_WITHHELD = "counts withheld: they may count a copy you cannot read";

const count = (v: unknown): number => (typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0);
const copies = (n: number) => `${n.toLocaleString()} ${n === 1 ? "copy" : "copies"}`;

/** One receipt in words: what was deleted for good and why, the copies legal holds defer
 *  (naming the holds the row names) and whether it ran past its due time. A receipt without
 *  `purged` (an earlier purge's) counts its removed copies less the deferred ones. The
 *  server answers `removed` null and no holds to a reader whose labels may hide a copy the
 *  purge counted, and to anyone but a namespace admin when the purge could reach the
 *  namespace's mirror: the line then says the counts are withheld instead of reading as
 *  none. */
export function sourcePurge(row: AuditEntry): SourcePurge {
  const s = parseAuditSubject(row.subject);
  const source = typeof s.source === "string" ? s.source : "";
  const kind = typeof s.kind === "string" ? s.kind : "";
  const cause = typeof s.cause === "string" ? s.cause : "";
  const deferred = count(s.deferred);
  const purged = s.purged === undefined ? Math.max(count(s.removed) - deferred, 0) : count(s.purged);
  const holds = Array.isArray(s.hold_ids)
    ? s.hold_ids.filter((h): h is number => typeof h === "number").map((h) => `H-${h}`)
    : [];
  const parts =
    s.removed === null
      ? [`copies deleted for good ${causeBy(cause, kind)}`, PURGE_COUNTS_WITHHELD]
      : [`${copies(purged)} deleted for good ${causeBy(cause, kind)}`];
  if (deferred > 0)
    parts.push(
      `${copies(deferred)} deferred by ${holds.length ? `${holds.length === 1 ? "hold" : "holds"} ${holds.join(", ")}` : "legal holds"}`,
    );
  if (s.late === true) parts.push("finished past its due time");
  return {
    key: `${row.ts}/${row.request_id}/${typeof s.source_id === "string" ? s.source_id : source}`,
    source: kind ? `${source} (${kindLabel(kind)})` : source,
    doneAt: typeof s.done_at === "string" && s.done_at ? s.done_at : row.ts,
    words: parts.join("; "),
  };
}
