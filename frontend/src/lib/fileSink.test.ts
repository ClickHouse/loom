import { afterEach, describe, expect, it, vi } from "vitest";
import { openFileSink, SinkTooLarge } from "./fileSink";

const bytes = (text: string) => new TextEncoder().encode(text);

describe("openFileSink", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    delete (globalThis as { showSaveFilePicker?: unknown }).showSaveFilePicker;
  });

  it("refuses a buffer past its bound and names the command that writes the file", async () => {
    const command = "loom erasure export --user-id u-42 --out u-42.json";
    const sink = await openFileSink("u-42.json", { cliCommand: command, maxBytes: 8 });
    expect(sink).not.toBeNull();
    await sink?.write(bytes("12345"));
    const past = sink?.write(bytes("6789"));
    await expect(past).rejects.toBeInstanceOf(SinkTooLarge);
    await expect(past).rejects.toThrow(command);
  });

  it("writes each chunk to the picker's file and buffers nothing", async () => {
    const written: string[] = [];
    const file = {
      write: vi.fn(async (chunk: Uint8Array) => {
        written.push(new TextDecoder().decode(chunk));
      }),
      close: vi.fn(async () => undefined),
      abort: vi.fn(async () => undefined),
    };
    (globalThis as { showSaveFilePicker?: unknown }).showSaveFilePicker = vi.fn(async () => ({
      createWritable: async () => file,
    }));
    const blob = vi.spyOn(URL, "createObjectURL");
    const sink = await openFileSink("p.json", { cliCommand: "loom", maxBytes: 4 });
    await sink?.write(bytes('{"a":'));
    await sink?.write(bytes("[1,2,3]}"));
    await sink?.close();
    expect(written).toEqual(['{"a":', "[1,2,3]}"]);
    expect(sink?.written).toBe(13);
    expect(file.close).toHaveBeenCalledTimes(1);
    expect(blob).not.toHaveBeenCalled();
  });

  it("answers null when the person closes the picker", async () => {
    (globalThis as { showSaveFilePicker?: unknown }).showSaveFilePicker = vi.fn(async () => {
      throw new DOMException("closed", "AbortError");
    });
    expect(await openFileSink("p.json", { cliCommand: "loom" })).toBeNull();
  });
});
