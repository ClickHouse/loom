import { describe, expect, it } from "vitest";

// styles.css draws Loom's elements from Click UI's variables. A variable Click UI renames or
// drops in a release resolves to nothing, and the border or fill it gave goes without a sound.

// vitest blanks CSS imports (`css: false`), so the files are read from disk; the frontend
// tsconfig carries no node types, hence the computed specifier and the cast.
async function text(rel: string): Promise<string> {
  const fs = (await import(/* @vite-ignore */ "node:" + "fs")) as { readFileSync(p: URL, enc: "utf8"): string };
  return fs.readFileSync(new URL(rel, import.meta.url), "utf8");
}

describe("styles.css", () => {
  it("reads only the Click UI variables the dark theme the dashboard loads defines", async () => {
    const theme = "../node_modules/@clickhouse/click-ui/dist/esm/theme/styles/";
    const click = (await text(`${theme}tokens-dark.css`)) + (await text(`${theme}global.css`));
    const defined = new Set([...click.matchAll(/(--[\w-]+)\s*:/g)].map((m) => m[1]));
    const read = [
      ...(await text("./styles.css")).matchAll(/var\((--(?:click|global|palette|spaces|sizes|typography)-[\w-]+)/g),
    ].map((m) => m[1]);
    expect(read.length).toBeGreaterThan(100);
    expect([...new Set(read)].filter((v) => !defined.has(v))).toEqual([]);
  });
});
