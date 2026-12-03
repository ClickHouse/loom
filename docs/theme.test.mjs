import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const theme = readFileSync(new URL("./theme.css", import.meta.url), "utf8");
const defaultDark = ':root:not([data-theme="light"], [data-cui-theme="light"])';

test("applies dark documentation tokens until light mode is explicit", () => {
  assert.ok(theme.includes(`${defaultDark} {\n  --blume-background:`));
  assert.ok(theme.includes(`${defaultDark} .loom-logo-background,`));
});

test("gives article text the article column's width, as code and tables have", () => {
  assert.doesNotMatch(theme, /\.prose\s*>[^{}]*\bp\b[^{}]*\{[^}]*max-(inline-size|width)/);
});
