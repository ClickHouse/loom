// The plugin's fold of team vocabulary text against the server's: every case of the
// fixture the server's tests/unit/test_vocabulary_fold.py also reads.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { FOLD_VERSION, foldTokens } from "../lib/vocabulary-fold.mjs";

const CASES = JSON.parse(fs.readFileSync(new URL("./fixtures/vocabulary-fold.json", import.meta.url), "utf8"));

test("the fixture is this fold's version", () => {
  assert.equal(CASES.fold_version, FOLD_VERSION);
});

test("every name and text folds to the server's tokens and key", () => {
  for (const c of CASES.cases) {
    const tokens = foldTokens(c.text);
    assert.deepEqual(tokens, c.fold_tokens, JSON.stringify(c.text));
    assert.equal(tokens.join("_"), c.key_text, JSON.stringify(c.text));
  }
});
