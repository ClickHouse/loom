import {
  copiesWithheld,
  detailsHidden,
  isAssignedSource,
  isWorkerSource,
  kindLabel,
  rateWords,
  readerPolicyShort,
  syncBadge,
  workerModeWords,
  type KnowledgeSource,
  type KnowledgeSourceProgress,
} from "./knowledgeSources";
import { wordLines } from "./catalogCard";
import { listTimeTitle } from "./format";
import { contractMode, linkPatternLine } from "./sourceContract";
import { derivationProgress } from "./sourceDerivation";

export type SourceColumnKey =
  | "name"
  | "kind"
  | "state"
  | "mode"
  | "words"
  | "link_pattern"
  | "progress"
  | "who_reads"
  | "last_success"
  | "rate";

/** One column of the Library's source list: its label and its value in words, "—" where
 *  the server sends none. `time`: the server time a value names, drawn as a list time
 *  after `lead`; `tip`: what the value's tooltip adds. */
export interface SourceColumn {
  key: SourceColumnKey;
  label: string;
  text: string;
  time?: string;
  lead?: string;
  tip?: string;
}

const ABSENT = "—";

function counted(n: number): string {
  return n.toLocaleString("en-US");
}

/** The noun a count of `n` takes: the singular for one. */
function noun(n: number, singular: string): string {
  return n === 1 ? singular : `${singular}s`;
}

function numberOf(value: number | null | undefined): number | null {
  return typeof value === "number" ? value : null;
}

/** How far a source's current listing has come, in the words `loom knowledge source list
 *  --progress` prints: the items it read whole, the documents it read, of the upstream's
 *  estimate when one was given, and the pages a worker committed, "so far" while the
 *  listing runs, then the documents its passes wrote in the last hour when the server
 *  sends that rate; of a source shown `admitted`, only the documents the caller may read.
 *  "—" where the server sends nothing to word. */
export function progressWords(p: KnowledgeSourceProgress | null | undefined): string {
  if (!p) return ABSENT;
  const done = numberOf(p.documents_done);
  if (p.scope === "admitted") {
    return done === null ? ABSENT : `${counted(done)} ${noun(done, "document")} you can read`;
  }
  const parts: string[] = [];
  const items = numberOf(p.items_done);
  const total = numberOf(p.items_total);
  if (items !== null && total !== null) parts.push(`${counted(items)} of ${counted(total)} ${noun(total, "item")}`);
  const estimate = numberOf(p.documents_total_estimate);
  if (done !== null) {
    parts.push(
      estimate
        ? `${counted(done)} of ~${counted(estimate)} ${noun(estimate, "document")}`
        : `${counted(done)} ${noun(done, "document")}`,
    );
  }
  const pages = numberOf(p.pages_listed);
  if (pages !== null) parts.push(`${counted(pages)} ${noun(pages, "page")}`);
  if (parts.length === 0) return ABSENT;
  const rate = numberOf(p.rate_per_hour);
  const written = rate === null ? "" : ` · ${counted(rate)}/h`;
  return `${parts.join(", ")}${p.listing_ended_at ? "" : " so far"}${written}`;
}

/** A source's progress in words (`progressWords`); while the server words none, how far a
 *  running backfill of its profile has come (`Re-deriving 1,200 / 5,000`), else "—". */
export function progressText(s: Pick<KnowledgeSource, "progress" | "derivation">): string {
  const words = progressWords(s.progress);
  return words === ABSENT ? derivationProgress(s.derivation) || ABSENT : words;
}

/** The contract's columns: Words when it claims a word (how many are proven, each word's
 *  line as its catalogue card prints it in the tip), and Link pattern when it declares a
 *  pattern (its fixture check). None for a source whose entry carries no contract. */
export function contractColumns(contract: KnowledgeSource["contract"]): SourceColumn[] {
  if (!contract) return [];
  const lines = wordLines(contract.words);
  const proven = Object.values(contract.words).filter((view) => view.proven).length;
  return [
    ...(lines.length
      ? [{ key: "words" as const, label: "Words", text: `${proven} of ${lines.length} proven`, tip: lines.join("; ") }]
      : []),
    ...(contract.link_pattern
      ? [{ key: "link_pattern" as const, label: "Link pattern", text: linkPatternLine(contract.link_pattern) }]
      : []),
  ];
}

/** A source's list columns, in order. Each reads only what the answer carries, so an older
 *  server's row shows "—" where it sends no field. `admin`: the caller administers the
 *  namespace, which adds the Rate column the server answers to them alone. A contract
 *  adds its Words and Link pattern columns after Mode (`contractColumns`). */
export function sourceColumns(s: KnowledgeSource, admin = false): SourceColumn[] {
  // The sync state is shown only where the server answers it to this caller: an assigned
  // source's to every reader, any other source's details only to those it names.
  const assigned = isAssignedSource(s);
  const stateShown = assigned || !(detailsHidden(s) || isWorkerSource(s));
  const withheld = assigned ? copiesWithheld(s.sync, s.created_at) : "";
  // The last sync is the last success while it ended without an error.
  const success = s.sync.status === "ok" ? s.sync.last_synced_at : "";
  const successText = success ? listTimeTitle(success) : "";
  return [
    { key: "name", label: "Name", text: s.name },
    { key: "kind", label: "Kind", text: kindLabel(s.kind) },
    {
      key: "state",
      label: "State",
      text: stateShown ? syncBadge(s.sync, s.credential_mode, s.max_documents, withheld).text : ABSENT,
    },
    // How a source worker's registration reads ("read live"), else its contract's mode.
    { key: "mode", label: "Mode", text: workerModeWords(s) || contractMode(s.contract) || ABSENT },
    ...contractColumns(s.contract),
    { key: "progress", label: "Progress", text: progressText(s) },
    { key: "who_reads", label: "Who reads", text: readerPolicyShort(s.access_rule) },
    successText
      ? { key: "last_success", label: "Last success", text: successText, time: success }
      : { key: "last_success", label: "Last success", text: ABSENT },
    ...(admin ? [{ key: "rate" as const, label: "Rate", ...rateWords(s.rate) }] : []),
  ];
}
