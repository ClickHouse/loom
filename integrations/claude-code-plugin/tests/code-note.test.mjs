// The note on a Loom code answer: which lines it gets, from what git found.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { answerBody, codeCall, codeResponsePaths } from "../lib/code-answer.mjs";
import { CANNOT_COMPARE, askedName, changedFiles, driftNote, givesList } from "../lib/code-note.mjs";

const FRESH = { seen: {}, told: false };

/** driftNote for an answer that names `paths`, where `changed` (path → state) differs
 *  and all of it changed here, unless `over` says otherwise. */
const note = (paths, changed, over = {}) =>
  driftNote({
    paths,
    changed: new Map(Object.entries(changed)),
    mine: new Set(Object.keys(changed)),
    isList: false,
    name: "",
    cut: false,
    compared: true,
    prefixes: [],
    state: FRESH,
    ...over,
  });
const text = (...args) => note(...args).text;
const callers = (over = {}) => ({ isList: true, name: "refresh_token", ...over });

test("the four lines, word for word", () => {
  const two = { "src/auth.py": "edit", "src/token.py": "edit" };
  const first = note(["src/auth.py", "src/token.py", "src/same.py"], two);
  assert.equal(
    first.text,
    "Loom: the lines for src/auth.py and src/token.py are from the indexed commit; you have newer versions of both. Go by your files, not these lines.",
  );
  assert.equal(
    text(["src/auth.py", "src/token.py"], two, { state: first.state }),
    "Loom: older lines: src/auth.py, src/token.py.",
  );
  assert.equal(
    text([], { "src/retry.py": "edit", "src/api.py": "edit", "src/cli.py": "edit" }, callers()),
    "Loom: 3 files you changed are not in this list: src/retry.py, src/api.py, src/cli.py. Grep them for refresh_token before you rely on it.",
  );
  assert.equal(
    text(["src/auth.py"], {}, { compared: false }),
    "Loom cannot compare this checkout with the indexed commit, so lines in its code answers may be older than your files.",
  );
});

test("one file and three files read as sentences, and a state that is no plain edit is written", () => {
  assert.equal(
    text(["a.py"], { "a.py": "edit" }),
    "Loom: the lines for a.py are from the indexed commit; you have a newer version. Go by your file, not these lines.",
  );
  assert.equal(
    text(["a.py", "b.py", "c.py"], { "a.py": "new", "b.py": "deleted", "c.py": "since" }),
    "Loom: the lines for a.py (new), b.py (deleted) and c.py (changed since the index) are from the indexed commit; you have newer versions of all of them. Go by your files, not these lines.",
  );
  assert.equal(
    text([], { "a.py": "edit" }, callers({ name: "" })),
    "Loom: 1 file you changed is not in this list: a.py. Grep it before you rely on it.",
  );
});

test("a new state gives the full line again, for every file the answer names", () => {
  const { state } = note(["a.py", "b.py"], { "a.py": "edit", "b.py": "edit" });
  assert.match(
    text(["a.py", "b.py"], { "a.py": "edit", "b.py": "deleted" }, { state }),
    /^Loom: the lines for a\.py and /,
  );
  assert.match(
    text(["a.py", "c.py"], { "a.py": "edit", "c.py": "edit" }, { state }),
    /^Loom: the lines for a\.py and /,
  );
  assert.equal(text(["b.py"], { "b.py": "edit" }, { state }), "Loom: older lines: b.py.");
});

test("the state keeps the newest 500 files", () => {
  const paths = Array.from({ length: 501 }, (_, i) => `f${i}.py`);
  const { state } = note(paths, Object.fromEntries(paths.map((p) => [p, "edit"])));
  assert.equal(Object.keys(state.seen).length, 500);
  assert.equal("f0.py" in state.seen, false);
});

test("the files a list lacks are named each time, whole", () => {
  const changed = { "a.py": "edit", "b.py": "new" };
  const first = note(["a.py"], changed, callers());
  const missing =
    "Loom: 1 file you changed is not in this list: b.py (new). Grep it for refresh_token before you rely on it.";
  assert.equal(first.text.split("\n")[1], missing);
  assert.equal(text(["a.py"], changed, callers({ state: first.state })), `Loom: older lines: a.py.\n${missing}`);
  assert.equal(text([], changed), "", "an answer that is no list lacks nothing");
});

test("a list lacks no file that can hold no call the index reads", () => {
  const changed = { "docs/a.md": "edit", "src/gone.py": "deleted", "other/b.py": "edit", "src/B.TSX": "edit" };
  assert.match(
    text([], changed, callers({ prefixes: ["src/"] })),
    /^Loom: 1 file you changed is not in this list: src\/B\.TSX\./,
  );
  const suffixes = { "run.sh.in": "edit", "a.c.in": "edit", "x.component.html": "edit", "index.html": "edit" };
  assert.match(text([], suffixes, callers()), /^Loom: 2 files .* list: run\.sh\.in, x\.component\.html\./);
  // Changed on both sides to the same text: the index has it.
  assert.equal(text([], {}, callers({ mine: new Set(["src/same.py"]) })), "");
});

test("a cut list says that a file may be missing", () => {
  assert.equal(
    text([], { "a.py": "edit", "b.py": "edit" }, callers({ cut: true })),
    "Loom: 2 files you changed may be missing from this list: a.py, b.py. Grep them for refresh_token before you rely on it.",
  );
});

test("six paths, then how many more", () => {
  const paths = Array.from({ length: 10 }, (_, i) => `f${i}.py`);
  const changed = Object.fromEntries(paths.map((p) => [p, "edit"]));
  const six = "f0.py, f1.py, f2.py, f3.py, f4.py, f5.py and 4 more";
  assert.ok(text(paths, changed).startsWith(`Loom: the lines for ${six} are from`));
  assert.ok(text([], changed, callers()).startsWith(`Loom: 10 files you changed are not in this list: ${six}. Grep`));
});

test("a file changed only upstream is not called newer", () => {
  const behind = { mine: new Set() };
  const first = note(["a.py"], { "a.py": "since" }, behind);
  assert.equal(
    first.text,
    "Loom: the lines for a.py are from the indexed commit; you have another version. Go by your file, not these lines.",
  );
  assert.equal(
    text(["a.py"], { "a.py": "since" }, { ...behind, state: first.state }),
    "Loom: lines of another version: a.py.",
  );
  assert.match(
    text(["a.py", "b.py"], { "a.py": "edit", "b.py": "deleted" }, { mine: new Set(["a.py"]) }),
    /for a\.py and b\.py \(not in your checkout\) are .* you have other versions of both\./,
  );
  assert.equal(text([], { "a.py": "since" }, callers(behind)), "", "nor is it a file you changed");
});

test("the compare line comes once, beside the lines for uncommitted changes", () => {
  const first = note(["a.py"], { "a.py": "edit" }, { compared: false });
  assert.equal(first.text.split("\n")[1], CANNOT_COMPARE);
  assert.equal(text(["a.py"], { "a.py": "edit" }, { compared: false, state: first.state }), "Loom: older lines: a.py.");
});

test("an answer of 60 files misses none of them, and a candidate site's file is named", () => {
  const files = Array.from({ length: 60 }, (_, i) => `f${i}.py`);
  const body = {
    edges: files.map((path) => ({ path })),
    candidate_sites: { groups: [{ sites: [{ path: "site.py" }] }] },
    registrations: [{ path: "table.c" }],
  };
  const paths = codeResponsePaths(body, { max: Infinity });
  assert.deepEqual(paths, [...files, "table.c", "site.py"]);
  assert.equal(codeResponsePaths(body).length, 50, "the outcome stash keeps its bound");
  assert.equal(text(paths, { "f59.py": "edit" }, callers()).split("\n").length, 1);
  assert.match(text(paths, { "site.py": "edit" }, callers()), /^Loom: the lines for site\.py /);
});

test("codeResponsePaths covers every code op response shape", () => {
  const at = (path) => [{ path }];
  assert.deepEqual(codeResponsePaths({ results: [...at("a"), ...at("a")] }), ["a"]);
  assert.deepEqual(codeResponsePaths({ path: "o", entries: [{ name: "f" }] }), ["o"]);
  assert.deepEqual(
    codeResponsePaths({
      tests: [
        { path: "t", lines: [3] },
        { path: "like", similarity: 0.5 },
      ],
    }),
    ["t"],
  );
  const facts = { declaration: { file: "d", line: 3 }, randomized_in_ci: { randomized: true, file: "r", line: 9 } };
  assert.deepEqual(codeResponsePaths(facts), ["d", "r"]);
  assert.deepEqual(codeResponsePaths({ declaration: {}, randomized_in_ci: { randomized: false } }), []);
  assert.deepEqual(codeResponsePaths({ definitions: [{ path: "d", examples: [...at("test"), ...at("d")] }] }), [
    "d",
    "test",
  ]);
  assert.deepEqual(codeResponsePaths({ citations: at("c") }), ["c"]);
  assert.deepEqual(codeResponsePaths({ edges: at("e") }), ["e"]);
  assert.deepEqual(codeResponsePaths({ impacted_symbols: at("i"), touched_symbols: at("t") }), ["i", "t"]);
  const related = { matches: at("m"), definitions: [...at("m"), ...at("d")], dependencies: at("dependency") };
  assert.deepEqual(codeResponsePaths({ matches: [], related }), ["m", "d", "dependency"]);
  assert.deepEqual(codeResponsePaths({ evidence: [{ path: "v" }, { from: "x" }] }), ["v"]);
  assert.deepEqual(codeResponsePaths({ frames: [{ path: "f", resolved: true }, { frame: "u" }] }), ["f"]);
  assert.deepEqual(codeResponsePaths({ edges: 1, node_index: [{ path: "n", line: 3 }, { path: "" }] }), ["n"]);
  assert.deepEqual(codeResponsePaths({ paths: ["h1", "h2"] }), ["h1", "h2"]);
  assert.deepEqual(codeResponsePaths({ examples: [{ caller: "f", path: "x", line: 3, body: "f()" }] }), ["x"]);
  assert.deepEqual(codeResponsePaths({ results: [], bundle: { files: at("b"), left_out: at("l") } }), ["b"]);
  assert.deepEqual(codeResponsePaths({ matches: [], files: [{ path: "g", first_line: 2 }] }), ["g"]);
  assert.deepEqual(codeResponsePaths({ uses: at("u") }), ["u"]);
  assert.deepEqual(codeResponsePaths({ uses: { count: 1, top: at("u") } }), ["u"]);
  assert.deepEqual(codeResponsePaths({ uses: { count_floor: 900, skipped: "hub" } }), []);
  const lead = [
    { path: "l", callers: { top: at("c") }, tested: { unread: "busy" } },
    { path: "m", callers: {} },
  ];
  assert.deepEqual(codeResponsePaths({ lead }), ["l", "m", "c"]);
  assert.deepEqual(codeResponsePaths({ read_sources: [{ path: "r", sites: at("s") }] }), ["r", "s"]);
  const beside = {
    candidates: at("n"),
    hierarchy: { supertypes: at("up"), subtypes: at("down") },
    documented_in: at("doc"),
    registrations: at("table"),
  };
  assert.deepEqual(codeResponsePaths(beside), ["n", "up", "down", "doc", "table"]);
  assert.deepEqual(codeResponsePaths({ edit_targets: [beside] }), ["n", "up", "down", "doc", "table"]);
  assert.deepEqual(codeResponsePaths({ edges: [], candidates: ["Auth::refresh"] }), [], "names, not files");
  assert.deepEqual(codeResponsePaths({ hops: at("hop") }), ["hop"]);
  assert.deepEqual(codeResponsePaths({ symbol: { path: "def" } }), ["def"]);
  assert.deepEqual(codeResponsePaths({ context: "pack" }), []);
});

test("a file the index does not hold is not among an answer's files", () => {
  const read = { path: "a", status: "complete" };
  assert.deepEqual(codeResponsePaths({ path: "new", entries: [], indexed: false }), []);
  assert.deepEqual(codeResponsePaths({ results: [read, { path: "new", status: "not_indexed" }] }), ["a"]);
  const citations = [
    { path: "a", reason: "line_beyond_eof" },
    { path: "new", reason: "path_not_indexed" },
    { path: "docs/new", reason: "not_covered" },
  ];
  assert.deepEqual(codeResponsePaths({ citations }), ["a"]);
  assert.deepEqual(codeResponsePaths({ path: "new", causes: ["path_not_indexed"] }), []);
  assert.deepEqual(codeResponsePaths({ path: "a", causes: ["ledger_failed"] }), ["a"]);
});

test("codeCall reads a code tool's call, and the one a loom_op call names", () => {
  const input = { name: "f" };
  const call = (tool_name, tool_input) => codeCall({ tool_name, tool_input });
  assert.deepEqual(call("mcp__plugin_clickhouse-loom_loom__loom_code_symbol", input), { op: "code.symbol", input });
  assert.deepEqual(call("mcp__loom__loom_code_verify_citations"), { op: "code.verify_citations", input: {} });
  for (const other of ["mcp__loom__loom_search", "mcp__github__loom_code_symbol", "mcp__github__loom_op", "Read"]) {
    assert.equal(call(other, { op: "code.symbol", arguments: input }), null, other);
  }
  assert.equal(codeCall({}), null, "a payload that names no tool");
  const routed = (tool_input) => call("mcp__plugin_clickhouse-loom_loom__loom_op", tool_input);
  assert.deepEqual(routed({ op: "code.callees", arguments: input }), { op: "code.callees", input });
  assert.deepEqual(routed({ op: " code_verify_citations ", arguments: input }), { op: "code.verify_citations", input });
  assert.deepEqual(routed({ op: "code.repo.set_documents" }), { op: "code.repo.set_documents", input: {} });
  // The server runs an op whose `arguments` are empty, and refuses other text and a list.
  for (const empty of [null, ""]) assert.deepEqual(routed({ op: "code.map", arguments: empty })?.input, {});
  for (const refused of [JSON.stringify(input), [input]]) {
    assert.equal(routed({ op: "code.callees", arguments: refused }), null, JSON.stringify(refused));
  }
  for (const op of ["memory.search", "memory_set", "code", "help", "", 7, undefined]) {
    assert.equal(routed({ op, arguments: input }), null, String(op));
  }
  assert.equal(routed(undefined), null);
});

test("answerBody reads an answer as each host hands it over", () => {
  const body = { edges: [] };
  const block = { type: "text", text: JSON.stringify(body) };
  for (const response of [{ content: [], structuredContent: body }, { content: [block] }, [block], body, block.text]) {
    assert.deepEqual(answerBody(response), body, JSON.stringify(response));
  }
  for (const none of [
    { isError: true, structuredContent: body },
    { is_error: true, structuredContent: body },
    { error: "timed out", structuredContent: body },
    { content: [{ type: "text", text: "Not found" }] },
    "",
    null,
  ]) {
    assert.equal(answerBody(none), null, JSON.stringify(none));
  }
});

test("givesList: a computed list, empty or not, and no summary or refusal", () => {
  assert.equal(givesList("code.callers", { name: "f" }, { edges: [] }), true);
  assert.equal(givesList("code.impact", { name: "f" }, { impacted_symbols: [] }), true);
  assert.equal(givesList("code.impact", { name: "f", summary_only: true }, { impacted_symbols: [] }), false);
  assert.equal(givesList("code.callees", { name: "f" }, { edges: [], ambiguous: true }), false);
  assert.equal(givesList("code.symbol", { name: "f" }, { definitions: [] }), false);
});

test("changedFiles reads the disk for the wanted files alone", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-note-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  for (const name of ["a.py", "b.py", "c.py"]) fs.writeFileSync(path.join(dir, name), "");
  const looked = t.mock.method(fs, "existsSync");
  const entries = [
    { path: "b.py", xy: " M" },
    { path: "c.py", xy: "??" },
    { path: "other.py", xy: "??" },
  ];
  const wanted = new Set(["a.py", "b.py", "c.py", "gone.py", "same.py"]);
  assert.deepEqual(
    Object.fromEntries(changedFiles(dir, { committed: ["a.py", "gone.py", "far.py"] }, entries, wanted)),
    {
      "a.py": "since",
      "gone.py": "deleted",
      "b.py": "edit",
      "c.py": "new",
    },
  );
  assert.equal(looked.mock.callCount(), 4);
});

test("askedName: the bare name asked for, or the first definition of the walk", () => {
  assert.equal(askedName({ name: "Auth::refresh" }, {}), "refresh");
  assert.equal(askedName({ name: "src/auth.py:12" }, { seed_symbols: ["src.auth::Auth::refresh"] }), "refresh");
  assert.equal(askedName({ symbol_id: "0f" }, { seed: "Pool<int>::take" }), "take");
  assert.equal(askedName({ files: ["src/auth.py"] }, {}), "");
});
