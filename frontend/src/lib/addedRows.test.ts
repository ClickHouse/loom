import { describe, expect, it } from "vitest";

import { repositoryText } from "../test/opNames";
import { ADDED_PAGE_KEYS, NO_ANSWERS, notAnAnswer, pagesOf, parseAddedFile, searchCommands } from "./addedRows";

// The Python SDK reads the same fixtures (tests/unit/test_read_added_file.py,
// tests/unit/test_search_commands.py), so the CLI and the tab give the same pages and the
// same script bytes. null in a frontend-only checkout, which has no tests tree.
type FileFixture = {
  file: string;
  pages: unknown[];
  errors: { file: string; words: string }[];
  bom_file: { file: string; pages: unknown[] };
};
type ScriptFixture = { cases: { name: string; forms: string[]; script: string }[] };
const fileText = await repositoryText("tests/fixtures", "added_rows_search.json");
const files = fileText === null ? null : (JSON.parse(fileText) as FileFixture);
const scriptText = await repositoryText("tests/fixtures", "search_commands_cases.json");
const scripts = scriptText === null ? null : (JSON.parse(scriptText) as ScriptFixture);

describe("parseAddedFile", () => {
  // Fails when a pretty-printed answer is refused or a duplicate is sent twice.
  it("reads the search's file as the fixture's pages", () => {
    if (files === null) return;
    expect(parseAddedFile(files.file)).toEqual(files.pages);
  });

  // Fails when the tab words a file that is no search's otherwise than the CLI, or reads a
  // key that is no string, such as 0 or false, where the CLI refuses it.
  it("gives the CLI's words for a file that holds no search answer", () => {
    if (files === null) return;
    for (const c of files.errors) expect(() => parseAddedFile(c.file)).toThrow(c.words);
    expect(() => parseAddedFile("")).toThrow(NO_ANSWERS);
    expect(() => parseAddedFile('{"lines": []} 42')).toThrow(notAnAnswer(2));
  });

  // Fails when a file saved with a byte order mark is read otherwise than the CLI reads it.
  it("drops a leading byte order mark as the file is read, as the CLI does", async () => {
    if (files === null) return;
    const text = await new File([files.bom_file.file], "rows.json").text();
    expect(parseAddedFile(text)).toEqual(files.bom_file.pages);
  });

  it("holds at most 500 keys of a kind a page", () => {
    const lines = Array.from({ length: ADDED_PAGE_KEYS + 1 }, (_, i) => ({ namespace: "eng", source_uri: `d/${i}` }));
    const pages = parseAddedFile(JSON.stringify({ lines }));
    expect(pages.map((p) => p.documents?.length)).toEqual([500, 1]);
  });
});

describe("searchCommands", () => {
  // Fails when the tab's Copy search commands gives other bytes than the CLI prints.
  it("gives the fixture's script for each case", () => {
    if (scripts === null) return;
    for (const c of scripts.cases) expect(searchCommands(c.forms)).toBe(c.script);
  });

  it("pages every grep and memory.list call to the end", () => {
    const script = searchCommands(["a"]);
    expect(script.match(/ignore_case:=true limit:=1000/g)).toHaveLength(2);
    expect(script).toContain("agent='*' user_id='*' session_id='*'");
    expect(script).toContain(`search 'a'`);
  });

  // Fails when a form that starts with @ reaches loom call as name=TEXT, read as a file.
  it("sends each form and cursor as JSON", () => {
    const script = searchCommands(["@ana"]);
    expect(script.match(/pattern:="\$form"/g)).toHaveLength(2);
    expect(script).toContain('contains:="$form"');
    expect(script.match(/cursor:="\$cursor"/g)).toHaveLength(2);
    expect(script).not.toMatch(/ (pattern|contains|cursor)="/);
  });
});

describe("pagesOf", () => {
  it("adds listed rows again by namespace and kind", () => {
    expect(
      pagesOf([
        { namespace: "eng", key: "d/1", kind: "document" },
        { namespace: "eng", key: "m-1", kind: "memory" },
        { namespace: "ops", key: "d/2", kind: "document" },
      ]),
    ).toEqual([
      { namespace: "eng", documents: ["d/1"] },
      { namespace: "ops", documents: ["d/2"] },
      { namespace: "eng", memories: ["m-1"] },
    ]);
  });
});
