// A paged export written into one file as its pages arrive, so the tab never holds the
// whole export: one JSON object with the first page's fields, then each section's rows in
// one array (its first page's rows, held from the first answer, then each page its `next`
// reads), then `counts`, the rows written per section. Each continuation names the cursor
// of the walk's call before as `last_cursor`, which keeps a later section's cursor from the
// first page alive while the sections before it are walked.
import type { NextCall } from "../api/knowledge";
import { ApiError } from "./errors";
import { ROLLOUT_LINE } from "./errorWords";
import type { FileSink } from "./fileSink";
import { notApplied } from "./notApplied";

/** One answer of a paged export: its fields, each section a `{rows, next}` object. */
export type ExportPage = Record<string, unknown> & { ignored_args?: string[] | null };

export interface PagedProgress {
  pages: number;
  rows: number;
}

/** Said when a continuation outlived its lifetime: the file was discarded. */
export const EXPIRED_LINE =
  "This export's pages expired before it finished, so the file was incomplete and has been discarded.";

/** The walk cannot go on: the file was discarded, and only a new export from its first page
 *  can be written (`EXPIRED_LINE`, or `ROLLOUT_LINE` for a page an older server answered). */
export class StartAgain extends Error {
  constructor(message: string) {
    super(message);
    this.name = "StartAgain";
  }
}

export interface PagedDownload {
  /** Write the pages left; a refused page rejects with its error and a later call resumes
   *  from it. Rejects with `StartAgain` when the file was discarded. */
  run(): Promise<void>;
  /** Discard the file of a walk a refused page stopped. */
  discard(): Promise<void>;
}

interface Section {
  rows?: unknown[];
  truncated?: boolean;
  next?: NextCall | null;
}

function sectionsOf(page: ExportPage): string[] {
  return Object.keys(page).filter((k) => {
    const v = page[k] as Section | null;
    return v !== null && typeof v === "object" && Array.isArray(v.rows);
  });
}

function expired(e: unknown): boolean {
  return e instanceof ApiError && e.status === 422 && e.detail.reason === "page_expired";
}

/** `first` reads the first page and `follow` a section's `next`; `sink` receives the file,
 *  one write a page. Cancel through `signal`: the request in flight is aborted and the file
 *  discarded. */
export function pagedDownload(
  first: (signal?: AbortSignal) => Promise<ExportPage>,
  follow: (call: NextCall, signal?: AbortSignal) => Promise<ExportPage>,
  sink: FileSink,
  opts: { signal?: AbortSignal; onProgress?: (p: PagedProgress) => void } = {},
): PagedDownload {
  const encoder = new TextEncoder();
  const progress: PagedProgress = { pages: 0, rows: 0 };
  const totals: Record<string, number> = {};
  let head: ExportPage | null = null;
  let sections: string[] = [];
  let at = 0;
  let opened = false;
  let pending: NextCall | null = null;
  // The cursor of the walk's call before, sent with the next one.
  let lastCursor = "";
  // Text written with the next page: a section's close and the next one's held rows.
  let carry = "";
  let done = false;

  const rowsText = (name: string, rows: unknown[]) => {
    let text = "";
    for (const row of rows) {
      text += (totals[name] ? "," : "") + JSON.stringify(row);
      totals[name] = (totals[name] ?? 0) + 1;
    }
    progress.rows += rows.length;
    return text;
  };

  const write = async (text: string) => {
    await sink.write(encoder.encode(carry + text));
    carry = "";
  };

  // Opens the next section with the rows the first answer held for it, written with the
  // next write.
  const open = () => {
    const name = sections[at];
    const held = (head?.[name] as Section | null) ?? {};
    // A section cut with no next page: an older server, whose rows past the cut no call
    // reads.
    if (held.truncated && !held.next) throw new StartAgain(ROLLOUT_LINE);
    totals[name] = 0;
    const sep = at > 0 || carry.length > 1 ? "," : "";
    carry += `${sep}${JSON.stringify(name)}:[${rowsText(name, held.rows ?? [])}`;
    pending = held.next ?? null;
    // The held rows are in the file's text now: the first answer keeps no reference to them.
    if (head) head[name] = null;
    opened = true;
  };

  // Whether the walk stopped in a request: a refused page can be resumed, a sink that failed
  // cannot.
  let asking = false;
  const ask = async <T>(call: () => Promise<T>): Promise<T> => {
    asking = true;
    const answer = await call();
    asking = false;
    return answer;
  };

  const walk = async () => {
    if (head === null) {
      const page = await ask(() => first(opts.signal));
      // A first page with no `as_of`: an older server, which pages no section and holds no
      // read receipts, so its answer is no whole export even when it cut nothing.
      if (page.as_of == null) throw new StartAgain(ROLLOUT_LINE);
      sections = sectionsOf(page);
      const fields = Object.fromEntries(Object.entries(page).filter(([k]) => !sections.includes(k) && k !== "counts"));
      head = page;
      carry = JSON.stringify(fields).slice(0, -1);
      if (sections.length) open();
      await write("");
      progress.pages = 1;
      opts.onProgress?.({ ...progress });
    }
    while (at < sections.length) {
      const name = sections[at];
      if (!opened) open();
      while (pending) {
        const call = pending;
        const sent = lastCursor ? { ...call, arguments: { ...call.arguments, last_cursor: lastCursor } } : call;
        const page = await ask(() => follow(sent, opts.signal));
        if (notApplied(page, ["cursor"]).length) throw new StartAgain(ROLLOUT_LINE);
        lastCursor = String(call.arguments.cursor);
        const section = (page[name] as Section | undefined) ?? {};
        await write(rowsText(name, section.rows ?? []));
        pending = section.next ?? null;
        progress.pages += 1;
        opts.onProgress?.({ ...progress });
      }
      carry += "]";
      at += 1;
      opened = false;
    }
    await write(`${sections.length || carry.length > 1 ? "," : ""}"counts":${JSON.stringify(totals)}}`);
    await sink.close();
    done = true;
  };

  return {
    async run() {
      if (done) return;
      asking = false;
      try {
        await walk();
      } catch (e) {
        // A refused page keeps the walk where it stands, for Resume; anything else ends it.
        if (asking && !expired(e) && !opts.signal?.aborted) throw e;
        done = true;
        await sink.abort();
        throw expired(e) ? new StartAgain(EXPIRED_LINE) : e;
      }
    },
    async discard() {
      if (done) return;
      done = true;
      await sink.abort();
    },
  };
}
