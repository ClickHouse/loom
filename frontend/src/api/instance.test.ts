import { afterEach, describe, expect, it, vi } from "vitest";

const post = vi.hoisted(() => vi.fn());
vi.mock("../api", async (orig) => ({ ...(await orig<typeof import("../api")>()), post }));

import { downloadBundle, uploadBundle, type Transfer } from "./instance";

afterEach(() => vi.clearAllMocks());

describe("bundle parts", () => {
  it("uploads a file part by part, the first starting the upload and the last flagged", async () => {
    post.mockImplementation(async (_path: string, body: { seq: number }) => ({ id: "u1", parts: body.seq + 1 }));
    const bytes = new Uint8Array(11).map((_, i) => 250 - i);
    const sent: number[] = [];
    const t = await uploadBundle(new Blob([bytes]), (n) => sent.push(n), 4);
    expect(t.id).toBe("u1");
    const bodies = post.mock.calls.map(([path, body]) => {
      expect(path).toBe("/v1/instance.bundle.put_part");
      return body;
    });
    expect(bodies.map((b) => [b.transfer_id, b.seq, b.last])).toEqual([
      ["", 0, false],
      ["u1", 1, false],
      ["u1", 2, true],
    ]);
    const joined = bodies.flatMap((b) => Array.from(atob(b.data_b64), (c) => c.charCodeAt(0)));
    expect(new Uint8Array(joined)).toEqual(bytes);
    expect(sent).toEqual([4, 8, 11]);
  });

  it("refuses an empty file", async () => {
    await expect(uploadBundle(new Blob([]))).rejects.toThrow("empty");
    expect(post).not.toHaveBeenCalled();
  });

  it("downloads a stored bundle's parts in order, joined", async () => {
    post.mockImplementation(async (_path: string, body: { seq: number }) => ({
      data_b64: btoa(["ab", "cd", "e"][body.seq]),
    }));
    const blob = await downloadBundle({ id: "t1", parts: 3 } as Transfer);
    expect(await blob.text()).toBe("abcde");
    expect(post.mock.calls.map(([, b]) => b)).toEqual([0, 1, 2].map((seq) => ({ transfer_id: "t1", seq })));
  });
});
