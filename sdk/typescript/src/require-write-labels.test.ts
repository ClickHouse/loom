/** A transport built with `requireWriteLabels` sends an op that stores content only once
 *  `ops.capabilities` reads `write_labels: "enforced"`; until then it throws the not-applied
 *  error and sends nothing. `enforced` is kept for its life, `pending` for 30 s. */
import { describe, expect, it } from "vitest";
import { Capabilities, capabilities, type WriteLabels, writeLabelsOf } from "./capabilities.js";
import { LoomClient } from "./client.js";
import { NotAppliedError } from "./errors.js";
import { OPS } from "./generated/ops.js";
import { Transport, WRITE_LABELS_PENDING_MS, WRITE_LABELS_PENDING_TEXT } from "./transport.js";

const SET = { memory_key: "k", value: "v", memory_type: "semantic" };
const SET_ANSWER = { memory_key: "k", memory_id: "m", version: 1, content_sha256: "s" };

/** A fake Loom answering `ops.capabilities` with `writeLabels` (undefined: no such key) and every
 *  other op with `SET_ANSWER`, keeping each request's op name. */
function fakeServer(writeLabels: string | undefined) {
  const state = { writeLabels, seen: [] as string[], now: 1_000_000 };
  const fetch = async (url: string): Promise<Response> => {
    const op = url.slice(url.lastIndexOf("/") + 1);
    state.seen.push(op);
    const body =
      op === "ops.capabilities"
        ? {
            ops: [],
            build_commit: "",
            schema_version: "",
            ...(state.writeLabels ? { write_labels: state.writeLabels } : {}),
          }
        : SET_ANSWER;
    return new Response(JSON.stringify(body), { status: 200 });
  };
  const options = (requireWriteLabels = true) => ({
    baseUrl: "http://loom.test",
    apiKey: "k",
    fetch,
    now: () => state.now,
    logLevel: "off" as const,
    retry: { maxAttempts: 1 },
    requireWriteLabels,
  });
  const transport = (requireWriteLabels = true) => new Transport(options(requireWriteLabels));
  return { state, options, transport };
}

describe("requireWriteLabels", () => {
  it.each([["pending"], [undefined], ["unknown"]])(
    "refuses a write unsent while the server answers %s",
    async (answer) => {
      const { state, transport } = fakeServer(answer);
      const err = await transport()
        .post("memory.set", SET)
        .catch((e: unknown) => e);
      expect(err).toBeInstanceOf(NotAppliedError);
      const e = err as NotAppliedError;
      expect([e.fields, e.stored, e.message]).toEqual([
        ["write_labels"],
        false,
        `memory.set: ${WRITE_LABELS_PENDING_TEXT}`,
      ]);
      expect([e.category, e.retryable]).toEqual(["dependency", true]);
      expect(state.seen).toEqual(["ops.capabilities"]);
    },
  );

  it("sends every write to an enforced server after one read", async () => {
    const { state, transport } = fakeServer("enforced");
    const t = transport();
    const stores = OPS.filter((o) => o.storesContent).map((o) => o.name);
    expect(stores).toEqual([
      "knowledge.bulk_add",
      "knowledge.upsert",
      "memory.bulk_set",
      "memory.import",
      "memory.pin",
      "memory.set",
      "working_memory.append",
      "working_memory.replace",
      "working_memory.set",
    ]);
    for (const op of stores) expect(await t.post(op, SET)).toEqual(SET_ANSWER);
    expect(state.seen).toEqual(["ops.capabilities", ...stores]);
  });

  it("reads a pending answer again once it lapses", async () => {
    const { state, transport } = fakeServer("pending");
    const t = transport();
    for (let i = 0; i < 2; i++) await expect(t.post("memory.set", SET)).rejects.toBeInstanceOf(NotAppliedError);
    state.now += WRITE_LABELS_PENDING_MS;
    state.writeLabels = "enforced";
    expect(await t.post("memory.set", SET)).toEqual(SET_ANSWER);
    expect(state.seen).toEqual(["ops.capabilities", "ops.capabilities", "memory.set"]);
  });

  it.each([
    [false, "memory.set"],
    [true, "memory.get"],
  ])("reads no capabilities when the option is %s and the op is %s", async (require, op) => {
    const { state, transport } = fakeServer("pending");
    expect(await transport(require).post(op, SET)).toEqual(SET_ANSWER);
    expect(state.seen).toEqual([op]);
  });

  it("is a LoomClient option, and Capabilities reads write_labels", async () => {
    const { state, options } = fakeServer("enforced");
    const client = new LoomClient(options());
    expect(client.transport.requireWriteLabels).toBe(true);
    expect((await capabilities(client)).writeLabels).toBe("enforced");
    state.writeLabels = undefined;
    expect((await capabilities(client)).writeLabels).toBe("pending");
    expect(new Capabilities([], "", "", undefined).writeLabels).toBe("pending");
  });

  it.each<[unknown, WriteLabels]>([
    ["enforced", "enforced"],
    ["pending", "pending"],
    ["unknown", "pending"],
    [undefined, "pending"],
  ])("writeLabelsOf reads write_labels %s as %s", (answer, expected) => {
    expect(writeLabelsOf({ write_labels: answer })).toBe(expected);
  });
});
