// A file a streamed download is written into chunk by chunk: a file the browser's save
// picker opened, where the browser has one, so no download is held whole in memory; else a
// buffer saved through a link once the stream ends, which stops past `BUFFER_MAX_BYTES`.
import { saveBlob } from "./download";

/** The most bytes a download without a save picker holds before it is saved. */
export const BUFFER_MAX_BYTES = 200 * 1024 * 1024;

/** The buffer passed `BUFFER_MAX_BYTES`: the message names the CLI command that writes the
 *  file instead. */
export class SinkTooLarge extends Error {
  constructor(readonly cliCommand: string) {
    super(`This file is larger than this browser can hold; run ${cliCommand}`);
    this.name = "SinkTooLarge";
  }
}

export interface FileSink {
  /** Bytes written so far. */
  readonly written: number;
  write(chunk: Uint8Array): Promise<void>;
  /** The file is whole: keep it. */
  close(): Promise<void>;
  /** Discard what was written. */
  abort(): Promise<void>;
}

interface WritableFile {
  write(data: Uint8Array): Promise<void>;
  close(): Promise<void>;
  abort(reason?: unknown): Promise<void>;
}

interface SaveHandle {
  createWritable(): Promise<WritableFile>;
}

type SavePicker = (opts: { suggestedName: string }) => Promise<SaveHandle>;

function savePicker(): SavePicker | null {
  const picker = (globalThis as { showSaveFilePicker?: SavePicker }).showSaveFilePicker;
  return typeof picker === "function" ? picker : null;
}

/** A sink for `filename`; null when the person closed the save picker. `cliCommand` is the
 *  command a file too large for the buffer is written with instead. */
export async function openFileSink(
  filename: string,
  opts: { cliCommand: string; type?: string; maxBytes?: number },
): Promise<FileSink | null> {
  const picker = savePicker();
  if (picker) {
    let handle: SaveHandle;
    try {
      handle = await picker({ suggestedName: filename });
    } catch (e) {
      if (e instanceof DOMException && e.name === "AbortError") return null;
      throw e;
    }
    const file = await handle.createWritable();
    let written = 0;
    return {
      get written() {
        return written;
      },
      async write(chunk) {
        await file.write(chunk);
        written += chunk.byteLength;
      },
      close: () => file.close(),
      abort: () => file.abort(),
    };
  }
  const max = opts.maxBytes ?? BUFFER_MAX_BYTES;
  let parts: Uint8Array[] = [];
  let written = 0;
  return {
    get written() {
      return written;
    },
    async write(chunk) {
      if (written + chunk.byteLength > max) {
        parts = [];
        throw new SinkTooLarge(opts.cliCommand);
      }
      parts.push(chunk);
      written += chunk.byteLength;
    },
    async close() {
      saveBlob(new Blob(parts as BlobPart[], { type: opts.type ?? "application/octet-stream" }), filename);
      parts = [];
    },
    async abort() {
      parts = [];
    },
  };
}
