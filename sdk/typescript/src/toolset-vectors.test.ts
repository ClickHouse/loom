/** The shared toolset vectors: `canonicalToolset` gives each vector's `canonical`, as the
 * server's `canonical_toolset` and the Python SDK's copy do (`tests/unit/test_toolset_vectors.py`). */
import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { canonicalToolset } from "./toolsets.js";

interface Vector {
  name: string;
  toolset: string;
  canonical: string;
}

// A missing file fails the suite: the server and both SDKs are held to this one file.
const FILE: { description: string; vectors: Vector[] } = JSON.parse(
  readFileSync(new URL("../../testdata/toolset_vectors.json", import.meta.url), "utf8"),
);

it("the vector file holds named vectors", () => {
  expect(FILE.description).not.toBe("");
  const names = FILE.vectors.map((v) => v.name);
  expect(names.length).toBeGreaterThan(0);
  expect(new Set(names).size).toBe(names.length);
});

it.each(FILE.vectors.map((v) => [v.name, v] as const))("%s", (_name, vector) => {
  expect(canonicalToolset(vector.toolset)).toBe(vector.canonical);
});
