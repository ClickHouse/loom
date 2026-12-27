// An export written page by page into one file (`pagedDownload`), with its progress, Cancel,
// Resume after a refused page, and Start again once the file was discarded.
import { useEffect, useRef, useState } from "react";
import { LONG_CALL_MS } from "../api";
import type { NextCall } from "../api/knowledge";
import { errorRequestId } from "./errors";
import { humanizeError } from "./errorWords";
import { openFileSink, SinkTooLarge } from "./fileSink";
import { type ExportPage, type PagedDownload, type PagedProgress, pagedDownload, StartAgain } from "./pagedDownload";

export type ExportFileState =
  | { kind: "idle" }
  | { kind: "running"; progress: PagedProgress }
  /** A page was refused: Resume continues from it into the same file. */
  | { kind: "refused"; text: string; progress: PagedProgress }
  /** The file was discarded: only Start again, from the first page into a new file. */
  | { kind: "discarded"; text: string }
  | { kind: "done"; progress: PagedProgress };

export interface ExportFileRequest {
  filename: string;
  /** The CLI command that writes the file when the browser cannot hold it. */
  cliCommand: string;
  first: (signal: AbortSignal) => Promise<ExportPage>;
  follow: (call: NextCall, signal: AbortSignal) => Promise<ExportPage>;
}

/** `text` as one POSIX shell word. */
export function shellWord(text: string): string {
  return /^[\w@%+=:,./-]+$/.test(text) ? text : `'${text.replaceAll("'", "'\\''")}'`;
}

/** "3 pages, 2,100 rows written". */
export function progressText(p: PagedProgress): string {
  const pages = `${p.pages.toLocaleString()} ${p.pages === 1 ? "page" : "pages"}`;
  return `${pages}, ${p.rows.toLocaleString()} ${p.rows === 1 ? "row" : "rows"} written`;
}

export function useExportFile() {
  const [state, setState] = useState<ExportFileState>({ kind: "idle" });
  const current = useRef<{ download: PagedDownload; cancel: AbortController; progress: PagedProgress } | null>(null);
  useEffect(() => () => current.current?.cancel.abort(), []);

  /** Writes the pages left; answers how the walk ended. */
  const drive = async (): Promise<ExportFileState["kind"]> => {
    const run = current.current;
    if (!run) return "idle";
    setState({ kind: "running", progress: { ...run.progress } });
    try {
      await run.download.run();
      current.current = null;
      setState({ kind: "done", progress: { ...run.progress } });
      return "done";
    } catch (e) {
      if (run.cancel.signal.aborted) {
        current.current = null;
        setState({ kind: "idle" });
        return "idle";
      }
      if (e instanceof StartAgain || e instanceof SinkTooLarge) {
        current.current = null;
        setState({ kind: "discarded", text: e.message });
        return "discarded";
      }
      const rid = errorRequestId(e);
      const text = humanizeError(e, { bare: true }) + (rid ? ` (request ${rid})` : "");
      setState({ kind: "refused", text, progress: { ...run.progress } });
      return "refused";
    }
  };

  /** Opens the file and writes every page; answers how the walk ended (`idle` when the
   *  picker was closed). */
  const start = async (request: ExportFileRequest): Promise<ExportFileState["kind"]> => {
    const sink = await openFileSink(request.filename, { cliCommand: request.cliCommand, type: "application/json" });
    if (!sink) return "idle";
    const cancel = new AbortController();
    const progress: PagedProgress = { pages: 0, rows: 0 };
    // Each page gets a long call's timeout of its own, and Cancel ends whichever is in flight.
    const signal = () => AbortSignal.any([cancel.signal, AbortSignal.timeout(LONG_CALL_MS)]);
    const download = pagedDownload(
      () => request.first(signal()),
      (call) => request.follow(call, signal()),
      sink,
      {
        signal: cancel.signal,
        onProgress: (p) => {
          Object.assign(progress, p);
          setState({ kind: "running", progress: { ...p } });
        },
      },
    );
    current.current = { download, cancel, progress };
    return drive();
  };

  return {
    state,
    start,
    resume: drive,
    /** Cancel: the request in flight is aborted, and the file discarded. */
    cancel: async () => {
      const run = current.current;
      current.current = null;
      run?.cancel.abort();
      await run?.download.discard();
      setState({ kind: "idle" });
    },
  };
}
