/** The shared session protection vectors: this client's walk gives each vector its outcome. */
import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import {
  observeResponse,
  SessionProtection,
  type SessionProtectionStore,
  SessionProtectionUnavailable,
} from "./session-protection.js";

interface Fill {
  key: string;
  count: number;
  value: Record<string, unknown>;
  text_repeat?: { unit: string; count: number };
}

interface Vector {
  name: string;
  envelope: Record<string, unknown>;
  expect: string;
  fill?: Fill[];
}

// A missing file fails the suite: every client's walk is held to this one file.
const FILE: { description: string; vectors: Vector[] } = JSON.parse(
  readFileSync(new URL("../../testdata/session_protection_vectors.json", import.meta.url), "utf8"),
);

function family() {
  const state = { value: "clean" as "clean" | "protected", marks: 0 };
  const store: SessionProtectionStore = {
    async read() {
      return state.value;
    },
    async mark() {
      state.marks++;
      state.value = "protected";
    },
  };
  return { state, root: new SessionProtection(store) };
}

/** The vector's envelope with each fill applied in order. A filled array holds separate
 * copies: the walk refuses an object it meets twice. */
function envelopeOf(vector: Vector): Record<string, unknown> {
  const envelope = structuredClone(vector.envelope);
  for (const fill of vector.fill ?? []) {
    const value = { ...fill.value };
    if (fill.text_repeat) value.text = fill.text_repeat.unit.repeat(fill.text_repeat.count);
    envelope[fill.key] = Array.from({ length: fill.count }, () => structuredClone(value));
  }
  return envelope;
}

const object = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value);

/** Whether `value` holds every key of `required` and none outside `required` and `optional`. */
function hasKeys(value: object, required: string[], optional: string[] = []): boolean {
  const keys = Object.keys(value);
  return required.every((key) => keys.includes(key)) && keys.every((key) => [...required, ...optional].includes(key));
}

it("the vector file has the form every client's reader expects", () => {
  expect(hasKeys(FILE, ["description", "vectors"])).toBe(true);
  expect(typeof FILE.description === "string" && FILE.description.length > 0).toBe(true);
  expect(Array.isArray(FILE.vectors) && FILE.vectors.length > 0).toBe(true);
  const names = FILE.vectors.map((vector) => vector.name);
  expect(new Set(names).size).toBe(names.length);
  for (const vector of FILE.vectors) {
    const row = `vector ${vector.name}`;
    expect(hasKeys(vector, ["name", "envelope", "expect"], ["fill"]), row).toBe(true);
    expect(typeof vector.name === "string" && vector.name.length > 0, row).toBe(true);
    expect(object(vector.envelope), row).toBe(true);
    expect(["mirrored", "clean", "refused"], row).toContain(vector.expect);
    for (const fill of vector.fill ?? []) {
      expect(hasKeys(fill, ["key", "count", "value"], ["text_repeat"]), row).toBe(true);
      expect(Object.hasOwn(vector.envelope, fill.key), row).toBe(true);
      expect(Number.isInteger(fill.count) && fill.count > 0, row).toBe(true);
      expect(object(fill.value), row).toBe(true);
      if (fill.text_repeat === undefined) continue;
      expect(hasKeys(fill.text_repeat, ["unit", "count"]), row).toBe(true);
      expect(typeof fill.text_repeat.unit, row).toBe("string");
      expect(Number.isInteger(fill.text_repeat.count), row).toBe(true);
    }
  }
});

it.each(FILE.vectors.map((vector) => [vector.name, vector] as const))("%s", async (_name, vector) => {
  const { state, root } = family();
  const envelope = envelopeOf(vector);
  if (vector.expect === "refused") {
    await expect(observeResponse(envelope, [root])).rejects.toBeInstanceOf(SessionProtectionUnavailable);
    expect(state.value).toBe("protected");
    return;
  }
  expect(await observeResponse(envelope, [root])).toBe(envelope);
  expect(state.marks).toBe(vector.expect === "mirrored" ? 1 : 0);
  expect(state.value).toBe(vector.expect === "mirrored" ? "protected" : "clean");
});
