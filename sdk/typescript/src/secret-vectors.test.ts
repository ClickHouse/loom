/** The shared secret vectors: `redactSecrets` removes every case's secrets and keeps the
 * rest, as the server detector, the CLI, the Python SDK and the plugins do. */
import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { redactSecrets } from "./pointers.js";

interface Case {
  id: string;
  parts: string[];
  secret: string[];
  keep: string[];
}

// A missing file fails the suite: every consumer is held to this one file.
const { cases }: { cases: Case[] } = JSON.parse(
  readFileSync(new URL("../../testdata/secret_vectors.json", import.meta.url), "utf8"),
);

it("reads every case", () => {
  expect(cases.length).toBeGreaterThan(20);
});

it.each(cases.map((c) => [c.id, c] as const))("%s", (_id, c) => {
  // The case's text exists only here: no committed line holds a secret whole.
  const out = redactSecrets(c.parts.join(""));
  expect(c.secret.filter((s) => out.includes(s))).toEqual([]);
  expect(c.keep.filter((k) => !out.includes(k))).toEqual([]);
});
