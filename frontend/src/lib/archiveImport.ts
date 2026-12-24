// A chat source's archive import jobs as knowledge.source.inspect lists them: their words,
// the figures each state shows, which jobs Cancel and Undo apply to, and the command that
// confirms a preview. The words copy the server's table (archive_jobs.ARCHIVE_WORDS), the
// state sets its archive_jobs.OPEN, STOPPABLE, ENDED and UNDOING, and the kinds
// slack_archive.ARCHIVE_KINDS; tests/unit/test_archive_import_words.py holds both copies
// equal to the server's.
import type { Identity } from "../api";
import STATES from "./archiveImportStates.json";
import WORDS from "./archiveImportWords.json";
import { ApiError } from "./errors";
import { parseChTime } from "./chTime";
import { fmtInt, sentenceCase } from "./format";

type Ns = Pick<Identity, "org" | "namespace">;

export interface ArchiveChannelCount {
  channel_id: string;
  name: string;
  /** Why the channel imports nothing (a skip reason); "" when it imports. */
  reason: string;
  /** For `not_read_live`: `not_held`, or the source's follow status of it. Absent from an
   *  older server. */
  live_status?: string;
  messages: number;
  documents: number;
  /** Day files of a channel skipped whole. Absent from an older server. */
  days?: number;
}

export interface ArchiveCountsOut {
  channels_found: number;
  channels_importable: number;
  messages: number;
  threads: number;
  documents: number;
  documents_held_live: number;
  /** Messages per skip reason, from the day files read. */
  skipped: Record<string, number>;
  /** Day files per reason never read. Absent from an older server, as are the two below. */
  not_read?: Record<string, number>;
  days_read?: number;
  days_total?: number;
  by_channel: ArchiveChannelCount[];
  channels_omitted: number;
  oldest_at: string;
  newest_at: string;
}

export interface ArchiveUndoOut {
  /** What the newest undo dry run counted. */
  documents: number;
  /** The count the last undo was confirmed with, which the three below split once it
   *  ends. Absent from an older server, as is `outcome`. */
  confirmed?: number;
  removed: number;
  held: number;
  rewritten: number;
  /** How the last undo ended: `undone`, or `failed` or `stalled` when it gave the job back
   *  the state it ended in before; "" while it runs. */
  outcome?: string;
  /** What an undo confirm sends; "" when nothing is left to confirm. */
  preview_sha256: string;
  expires_at: string;
}

export interface KnowledgeSourceArchiveImport {
  job_id: string;
  /** The effective state; a later server may send one this dashboard does not know. */
  state: string;
  error: string;
  /** The reason code under `error`. Absent from an older server. */
  error_reason?: string;
  paused_reason: string;
  requested_by: string;
  confirmed_by: string;
  cancelled_by: string;
  undone_by?: string;
  created_at: string;
  confirmed_at: string;
  started_at: string;
  ended_at: string;
  /** The dry run's counts; null until the preview is done. */
  preview: ArchiveCountsOut | null;
  preview_sha256: string;
  preview_expires_at: string;
  counts: ArchiveCountsOut;
  changed_channels: string[];
  /** Null before the job's first undo dry run; absent from an older server. */
  undo?: ArchiveUndoOut | null;
}

/** One mode per call: stop a job, count what an undo of one removes, or start that undo. */
export type ImportArchiveBody =
  | { cancel_job: string }
  | { undo_job: string; dry_run: true }
  | { undo_job: string; confirm: string; preview_sha256: string };

export interface ImportArchiveResult {
  name: string;
  job: KnowledgeSourceArchiveImport;
  starts_after: string;
  ignored_args?: string[];
}

export type WordKind = keyof typeof WORDS;

/** The words of `code` among `kind`'s; a code this dashboard does not know shows as sent. */
export function words(kind: WordKind, code: string): string {
  const table: Readonly<Record<string, string>> = WORDS[kind];
  return Object.hasOwn(table, code) ? table[code] : code;
}

// The states a source holds at most one job in, Stopping included.
const OPEN = new Set(STATES.open);
// The states a cancel stops.
const STOPPABLE = new Set(STATES.stoppable);
// The states an import ends in, which an undo can follow.
const ENDED = new Set(STATES.ended);
/** An undo the worker has yet to end. */
export const UNDOING = new Set(STATES.undoing);
// The source kinds whose platform's workspace export a source imports.
const KINDS = new Set(STATES.kinds);

/** Whether a source of `kind` imports its platform's workspace export. */
export function importsHistory(kind: string): boolean {
  return KINDS.has(kind);
}

/** Whether a job in `state` keeps its source from taking another: open, or a state this
 *  dashboard does not know, as the server counts it. */
export function isOpen(state: string): boolean {
  return OPEN.has(state) || !Object.hasOwn(WORDS.states, state);
}

/** Whether a Cancel stops a job in `state`. */
export function canCancel(state: string): boolean {
  return STOPPABLE.has(state);
}

/** Whether the job's import started, so its counts are what it wrote. A preview's walk
 *  sets `started_at` too, and only the import's start, after the confirm, moves it past
 *  `confirmed_at`: until then the counts hold the preview's plan, which a job stopped or
 *  stalled while queued keeps. */
export function imported(job: KnowledgeSourceArchiveImport): boolean {
  const at = (time: string) => parseChTime(time)?.getTime() ?? NaN;
  return Boolean(job.confirmed_at) && at(job.started_at) > at(job.confirmed_at);
}

/** How the job's last undo ended when it did not finish, and so gave the job back the
 *  state it ended in before (`failed`, `stalled`, or a code a later server sends); "" for
 *  none, one that finished, or one that runs. */
function undoGaveBack(job: KnowledgeSourceArchiveImport): string {
  const outcome = job.undo?.outcome ?? "";
  return outcome === "undone" ? "" : outcome;
}

/** Whether an undo may be asked of `job`: an ended import that wrote documents; once
 *  undone, only while a legal hold kept some of them, or when a later undo of it did not
 *  finish, which leaves its figures partial. */
export function canUndo(job: KnowledgeSourceArchiveImport): boolean {
  if (!ENDED.has(job.state) || !imported(job) || job.counts.documents <= 0) return false;
  return job.state !== "undone" || (job.undo?.held ?? 0) > 0 || Boolean(undoGaveBack(job));
}

/** The job Undo is offered on: none while any listed job is open (the server refuses an
 *  undo then), else the newest one an undo may be asked of, wherever it is listed, so a
 *  later preview that wrote nothing never hides the undo of the import that did. */
export function undoTarget(jobs: readonly KnowledgeSourceArchiveImport[]): KnowledgeSourceArchiveImport | null {
  if (jobs.some((job) => isOpen(job.state))) return null;
  return jobs.find(canUndo) ?? null;
}

/** "1 document", "120 documents". */
export const count = (n: number | undefined, noun: string) => `${fmtInt(n)} ${n === 1 ? noun : `${noun}s`}`;

/** "Checked 12 of 40 day files", "" before the job has read the export's listing. */
function checked(counts: ArchiveCountsOut): string {
  const total = counts.days_total ?? 0;
  return total > 0 ? `checked ${fmtInt(counts.days_read)} of ${fmtInt(total)} day files` : "";
}

function previewing(counts: ArchiveCountsOut): string {
  return sentenceCase([checked(counts), `${count(counts.messages, "message")} read so far`].filter(Boolean).join("; "));
}

/** "30 of 116 documents removed", of the count the undo was confirmed with: a dry run after
 *  an undo that did not finish counts again. */
const removedOf = (undo: ArchiveUndoOut | null | undefined) =>
  `${fmtInt(undo?.removed)} of ${fmtInt(undo?.confirmed ?? undo?.documents)} documents removed`;

function wouldHave(preview: ArchiveCountsOut): string {
  return `Would have written ${count(preview.documents, "document")} (${count(preview.messages, "message")}, ${count(preview.threads, "thread")})`;
}

/** The counts that hold a job's figures, and its line of them: a preview's counts until its
 *  import starts (the job's own are zero then), the job's own as they rise, and an undo's
 *  figures while and after it runs. Only an import that started writes, so a job that
 *  ended before its start shows what its preview would have written. "" for a state whose
 *  words say it all (a refusal, a state this dashboard does not know). */
export function figures(job: KnowledgeSourceArchiveImport): { headline: string; counts: ArchiveCountsOut | null } {
  const { counts, preview, undo } = job;
  // "40 of 120 documents written", the preview's count only where it differs.
  const written = (always: boolean) =>
    preview && (always || preview.documents !== counts.documents)
      ? `${fmtInt(counts.documents)} of ${fmtInt(preview.documents)} documents written`
      : `${count(counts.documents, "document")} written`;
  switch (job.state) {
    case "previewing":
      return { counts, headline: previewing(counts) };
    case "previewed":
      if (!preview) return { counts, headline: "" };
      return {
        counts: preview,
        headline:
          preview.documents === 0
            ? "Nothing to import."
            : `Will write ${count(preview.documents, "document")} (${count(preview.messages, "message")}, ${count(preview.threads, "thread")}); ${fmtInt(preview.documents_held_live)} already held by live sync`,
      };
    case "expired":
    case "superseded":
      return preview ? { counts: preview, headline: wouldHave(preview) } : { counts, headline: "" };
    case "queued":
      return { counts: preview, headline: preview ? `Will write ${count(preview.documents, "document")}` : "" };
    case "running":
    case "cancelling": {
      // A preview stopping has planned, not written, what its counts hold.
      if (!job.confirmed_at) return { counts, headline: previewing(counts) };
      return { counts, headline: [written(true), checked(counts)].filter(Boolean).join("; ") };
    }
    case "done":
    case "cancelled":
    case "failed":
    case "stalled":
      if (imported(job)) return { counts, headline: written(false) };
      return preview ? { counts: preview, headline: wouldHave(preview) } : { counts, headline: "Nothing written" };
    case "undo_queued":
      // The figures of an earlier undo stay on the job until the worker takes this one up.
      return { counts, headline: `${count(undo?.documents, "document")} to remove` };
    case "undoing":
      return { counts, headline: removedOf(undo) };
    case "undone":
      // An undo that did not finish leaves the figures it reached, which a finished one's
      // words would overstate.
      if (undoGaveBack(job)) return { counts, headline: removedOf(undo) };
      return {
        counts,
        headline: `Removed ${count(undo?.removed, "document")}; ${fmtInt(undo?.held)} kept by a legal hold; ${fmtInt(undo?.rewritten)} rewritten or removed since the count`,
      };
    default:
      return { counts, headline: "" };
  }
}

/** The words of the error a job ended on. Only `archive_unreadable`'s carry no remedy, so
 *  only there do its reason's words follow; every other error's words are complete. */
export function errorLine(job: KnowledgeSourceArchiveImport): string {
  if (!job.error) return "";
  const what = words("errors", job.error);
  const reason = job.error_reason ?? "";
  if (job.error !== "archive_unreadable" || !reason) return what;
  const why = words("error_reasons", reason);
  return `${what}: ${why.charAt(0).toLowerCase()}${why.slice(1)}`;
}

const full = (s: string) => (/[.!?…]$/.test(s) ? s : `${s}.`);

/** The job's state line: its state's words, then the error it ended on, why it waits, and
 *  how an undo that gave it back its state ended (an undone one's too), each a sentence. */
export function stateLine(job: KnowledgeSourceArchiveImport): string {
  const outcome = ENDED.has(job.state) ? undoGaveBack(job) : "";
  return [
    words("states", job.state),
    errorLine(job),
    job.paused_reason ? words("paused", job.paused_reason) : "",
    outcome ? words("undo_outcomes", outcome) : "",
  ]
    .filter(Boolean)
    .map(full)
    .join(" ");
}

/** Whether `e` refuses `body` from a server that does not serve its mode: one from before
 *  the mode reads the call as one with no mode, or a mode it serves, and its refusal lists
 *  the modes it does serve. */
export function modeNotServed(e: unknown, body: ImportArchiveBody): boolean {
  const served = e instanceof ApiError ? e.detail.modes : undefined;
  return Array.isArray(served) && !served.includes("cancel_job" in body ? "cancel_job" : "undo_job");
}

// Characters a POSIX shell takes in a word as they are.
const SHELL_PLAIN = /^[A-Za-z0-9_@%+=:,./-]+$/;
const shellWord = (s: string) => (SHELL_PLAIN.test(s) ? s : `'${s.replaceAll("'", `'\\''`)}'`);

/** The command that confirms a previewed job, the one the command line prints: at a
 *  terminal it shows the preview's counts and asks for the source's name, so it carries
 *  neither the name to confirm nor the hash. `--org` is always given: the command line
 *  takes the token's org by default, which the dashboard cannot know. */
export function confirmLine(ns: Ns, source: string, job: KnowledgeSourceArchiveImport): string {
  const flags: [string, string][] = [
    ["--org", ns.org],
    ["--namespace", ns.namespace],
    ["--name", source],
    ["--job", job.job_id],
  ];
  return ["loom knowledge source import-archive", ...flags.map(([flag, v]) => `${flag} ${shellWord(v)}`)].join(" ");
}
