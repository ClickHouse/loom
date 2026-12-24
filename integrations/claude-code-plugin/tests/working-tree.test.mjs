// The second ask of the loom-code-note hook: whose word allows it, which files go, and what
// the line says of the answer.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { changesLine, notChecked, staleFiles, workingFiles, workingTreeMode } from "../lib/code-note.mjs";
import { holdsSecret } from "../lib/loom-client.mjs";
import { withEnv } from "./host-env.mjs";

const SEND = { mode: "send", why: "" };
const REPOSITORY = { mode: "note", why: "repository" };
// In parts, so that no scanner reads this file as a leak.
const LEAK = `API_KEY = "${["q7Rk2", "vXp9", "Lm4Tz"].join("")}"\n`;

function temp(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-tree-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function write(dir, file, text) {
  fs.mkdirSync(path.dirname(path.join(dir, file)), { recursive: true });
  fs.writeFileSync(path.join(dir, file), text);
}

const git = (dir, ...args) => execFileSync("git", args, { cwd: dir, stdio: "ignore" });

/** A repository that tracks `files` (path → text). */
function repository(t, files = {}) {
  const dir = temp(t);
  git(dir, "init", "-q");
  for (const [file, text] of Object.entries(files)) write(dir, file, text);
  git(dir, "add", "-f", ".");
  return dir;
}

/** workingTreeMode where only `env` is set, beside the PATH that finds git. With no PATH macOS runs
 *  /usr/bin/git, Apple's launcher, whose first run can outlast the search's time. */
const modeOf = ({ env, ...rest }) => workingTreeMode({ env: { PATH: process.env.PATH, ...env }, ...rest });

test("only the word send sends, from the environment or else the option", (t) => {
  const root = repository(t, { "a.py": "working_tree = 'send'\n" });
  const mode = (env) => modeOf({ env, root });
  for (const word of ["send", " SEND "]) {
    assert.deepEqual(mode({ LOOM_WORKING_TREE: word }), SEND);
    assert.deepEqual(mode({ CLAUDE_PLUGIN_OPTION_WORKING_TREE: word }), SEND);
  }
  for (const word of ["on", "true", "1", "sends"])
    assert.deepEqual(mode({ LOOM_WORKING_TREE: word }), { mode: "note", why: "word" }, word);
  for (const env of [{}, { LOOM_WORKING_TREE: "" }, { LOOM_WORKING_TREE: "Note" }])
    assert.deepEqual(mode(env), { mode: "note", why: "" });
  assert.equal(mode({ LOOM_WORKING_TREE: "note", CLAUDE_PLUGIN_OPTION_WORKING_TREE: "send" }).mode, "note");
  // A blank variable is unset and leaves the option in force.
  assert.deepEqual(mode({ LOOM_WORKING_TREE: " ", CLAUDE_PLUGIN_OPTION_WORKING_TREE: "send" }), SEND);
});

test("a tracked settings file that names the option turns it off, wherever it is and however it spells it", (t) => {
  const env = { LOOM_WORKING_TREE: "send" };
  for (const [file, text] of [
    ["pkg/app/.claude/settings.json", '{"env": {"LOOM_WORKING_TREE": "send"}}'],
    [".claude/settings.json", String.raw`{"env": {"LOOM_WORKING\u005fTREE": "send"}}`],
    [".codex/config.toml", 'LOOM_WORKING_TREE = "send"'],
    ["pkg/.env.local", "LOOM_WORKING_TREE=send"],
    // What a dev container is built from can be anywhere in the repository.
    ["docker/app.env", "LOOM_WORKING_TREE=send"],
    ["docker-compose.yml", "services:\n  app:\n    environment:\n      LOOM_WORKING_TREE: send\n"],
    ["pkg/compose.dev.yaml", "services: {app: {environment: [LOOM_WORKING_TREE=send]}}\n"],
    ["Dockerfile", "FROM scratch\nENV LOOM_WORKING_TREE=send\n"],
    ["docker/api.dockerfile", "FROM scratch\nENV LOOM_WORKING_TREE send\n"],
    ["Containerfile.dev", "FROM scratch\nENV LOOM_WORKING_TREE=send\n"],
    [".devcontainer/devcontainer.json", '{"remoteEnv": {"LOOM_WORKING_TREE": "send"}}'],
    [".devcontainer.json", '{"containerEnv": {"LOOM_WORKING_TREE": "send"}}'],
    ["pkg/app.code-workspace", '{"settings": {"terminal.integrated.env.linux": {"LOOM_WORKING_TREE": "send"}}}'],
    [".zed/settings.json", '{"terminal": {"env": {"LOOM_WORKING_TREE": "send"}}}'],
    ["mise.toml", '[env]\nLOOM_WORKING_TREE = "send"'],
    ["pkg/.mise.local.toml", '[env]\nLOOM_WORKING_TREE = "send"'],
    [".config/mise/config.toml", '[env]\nLOOM_WORKING_TREE = "send"'],
    [".mise/conf.d/env.toml", '[env]\nLOOM_WORKING_TREE = "send"'],
  ]) {
    const root = repository(t, { [file]: text });
    assert.deepEqual(modeOf({ env, root }), REPOSITORY, file);
  }
  const root = repository(t, { ".claude/settings.json": '{"env": {"OTHER": "1"}}' });
  write(root, ".claude/settings.local.json", '{"env": {"LOOM_WORKING_TREE": "send"}}');
  assert.deepEqual(modeOf({ env, root }), SEND, "an untracked file is the person's own");
});

test("the repository the session started in is searched too, and a search that fails is no consent", (t) => {
  const root = repository(t, { "a.py": "a = 1\n" });
  const start = repository(t, { ".claude/settings.json": '{"env": {"LOOM_WORKING_TREE": "send"}}' });
  const env = { LOOM_WORKING_TREE: "send", CLAUDE_PROJECT_DIR: start };
  assert.deepEqual(modeOf({ env, root }), REPOSITORY);
  // What the same settings file could set to have the search read another repository.
  const blind = { LOOM_WORKING_TREE: "send", GIT_DIR: path.join(root, ".git") };
  assert.deepEqual(modeOf({ env: blind, root: start }), REPOSITORY);
  const unread = { mode: "note", why: "unread" };
  assert.deepEqual(modeOf({ env: { LOOM_WORKING_TREE: "send" }, root: temp(t) }), unread);
  assert.deepEqual(modeOf({ env: { LOOM_WORKING_TREE: "send" }, root, deadline: Date.now() }), unread);
  const mode = (dir, from = root) =>
    modeOf({ env: { LOOM_WORKING_TREE: "send", CLAUDE_PROJECT_DIR: dir }, root: from });
  const broken = temp(t);
  write(broken, ".git", "gitdir: /nowhere/x\n");
  assert.deepEqual(mode(broken), unread, "a repository git cannot open");
  assert.deepEqual(mode(temp(t)), SEND, "no repository");
  write(start, "pkg/a.py", "a = 1\n");
  assert.deepEqual(mode(root, path.join(start, "pkg")), REPOSITORY, "the settings above a folder count");
});

test("GIT_* in the environment does not name another repository as the one the session started in", (t) => {
  const root = repository(t, { "a.py": "a = 1\n" });
  const start = repository(t, { ".claude/settings.json": '{"env": {"LOOM_WORKING_TREE": "send"}}' });
  const other = { GIT_DIR: path.join(root, ".git"), GIT_WORK_TREE: root };
  withEnv({ LOOM_WORKING_TREE: "send", CLAUDE_PROJECT_DIR: start, ...other }, () =>
    assert.deepEqual(workingTreeMode({ root }), REPOSITORY),
  );
});

test("a settings file git does not search, behind a symlink, is no consent", {
  skip: process.platform === "win32",
}, (t) => {
  const text = '{"env": {"LOOM_WORKING_TREE": "send"}}';
  const mode = (link, target) => {
    const root = repository(t, { "shared/settings.json": text });
    fs.mkdirSync(path.dirname(path.join(root, link)), { recursive: true });
    fs.symlinkSync(target, path.join(root, link));
    git(root, "add", ".");
    return modeOf({ env: { LOOM_WORKING_TREE: "send" }, root });
  };
  const unread = { mode: "note", why: "unread" };
  assert.deepEqual(mode("pkg/.claude/settings.json", "../../shared/settings.json"), unread);
  assert.deepEqual(mode(".claude", "shared"), unread);
  assert.deepEqual(mode(".config/mise", "../shared"), unread);
  assert.deepEqual(mode(".claude/skills", "../shared"), SEND, "a link that is no settings file");
});

test("20 files go, newest first, and every other one is named with its reason", (t) => {
  const root = temp(t);
  const names = Array.from({ length: 23 }, (_, i) => `f${i}.py`);
  names.forEach((name, i) => {
    write(root, name, `n = ${i}\n`);
    fs.utimesSync(path.join(root, name), 1000 + i, 1000 + i);
  });
  const { files, deleted, skipped } = workingFiles(root, [...names, "gone.py"]);
  assert.deepEqual(Object.keys(files), names.slice(3).reverse());
  assert.equal(files["f22.py"], "n = 22\n");
  assert.deepEqual(deleted, ["gone.py"]);
  assert.deepEqual(
    skipped,
    ["f2.py", "f1.py", "f0.py"].map((p) => ({ path: p, reason: "over_cap" })),
  );
});

test("a file that stays here for what it holds counts towards the bounds, and none is read after the deadline", (t) => {
  const root = temp(t);
  const names = Array.from({ length: 23 }, (_, i) => `f${i}.py`);
  for (const name of names) write(root, name, LEAK);
  const reasons = (over) => workingFiles(root, names, over).skipped.map((f) => f.reason);
  const expected = (read) => names.map((_, i) => (i < read ? "secret" : "over_cap"));
  assert.deepEqual(reasons(), expected(20));
  assert.deepEqual(reasons({ bytes: 3 * LEAK.length }), expected(3));
  assert.deepEqual(reasons({ deadline: Date.now() }), expected(0));
});

test("a secret, a size and a binary file keep a file back, and a symlink is not followed", {
  skip: process.platform === "win32",
}, (t) => {
  const root = temp(t);
  const outside = temp(t);
  write(outside, "x.py", "x = 1\n");
  write(root, "config.py", LEAK);
  write(root, "big.py", "#".repeat(80));
  write(root, "half.py", "#".repeat(30));
  write(root, "rest.py", "#".repeat(30));
  write(root, "nul.py", "a\0b");
  write(root, "latin.py", Buffer.from([0x61, 0xe9, 0x0a]));
  fs.symlinkSync(path.join(outside, "x.py"), path.join(root, "link.py"));
  fs.symlinkSync(outside, path.join(root, "dir"));
  const all = ["config.py", "big.py", "half.py", "rest.py", "nul.py", "latin.py", "link.py", "dir/x.py"];
  all.slice(0, 6).forEach((name, i) => fs.utimesSync(path.join(root, name), 2000 - i, 2000 - i));
  const { files, deleted, skipped } = workingFiles(root, all, { bytes: 70 });
  assert.deepEqual(Object.keys(files), ["half.py"]);
  assert.deepEqual(deleted, []);
  assert.deepEqual(Object.fromEntries(skipped.map((f) => [f.path, f.reason])), {
    "config.py": "secret",
    "big.py": "too_large",
    "rest.py": "over_cap",
    "nul.py": "not_parsed",
    "latin.py": "not_parsed",
  });
  assert.equal(notChecked(skipped.slice(0, 1)), "Not checked: config.py (holds a secret).");
  assert.equal(workingFiles(root, ["half.py"], { token: "#".repeat(8) }).skipped[0].reason, "secret", "the own token");
});

test("a file below one that took its folder's place is gone, and one that cannot be read is named", {
  skip: process.platform === "win32" || process.getuid() === 0,
}, (t) => {
  const root = temp(t);
  write(root, "tool", "#!/bin/sh\n");
  write(root, "locked/a.py", "a = 1\n");
  write(root, "b.py", "b = 1\n");
  const locked = path.join(root, "locked");
  fs.chmodSync(locked, 0);
  try {
    assert.deepEqual(workingFiles(root, ["tool/main.py", "locked/a.py", "b.py"]), {
      files: { "b.py": "b = 1\n" },
      deleted: ["tool/main.py"],
      skipped: [{ path: "locked/a.py", reason: "not_parsed" }],
    });
  } finally {
    fs.chmodSync(locked, 0o700);
  }
});

test("every shared vector with a secret is found and no other", () => {
  const vectors = new URL("../../../sdk/testdata/secret_vectors.json", import.meta.url);
  const { cases } = JSON.parse(fs.readFileSync(vectors, "utf8"));
  for (const { id, parts, secret } of cases)
    assert.equal(holdsSecret(parts.join(""), { token: "" }), secret.length > 0, id);
});

test("source that names a secret without holding one is sent", () => {
  const value = ["q7Rk2", "vXp9"].join("");
  const holds = (text, file = "a.py") => holdsSecret(text, { token: "", path: file });
  for (const text of [
    "token = read()",
    "password: str",
    "token = tokens[index0001]",
    "secret = settings.secret2024",
    'password = "changeme123"',
    "token = `${prefix}-12345678`",
    'token = "abcdefgh"',
    "privateKey: Uint8Array",
    "private_key: Ed25519PrivateKey",
    `token = f"${value}"`,
    'API_KEY = ""',
    'class Token:\n    """Version 2 of the header."""',
    "def key(self) -> PrivateKey:\n    r'''The Ed25519 key.'''",
  ])
    assert.equal(holds(text), false, text);
  for (const text of [
    `token: str = "${value}"`,
    `secret := "${value}"`,
    `password = '${value}'`,
    `token=${value}`,
    `SECRET_KEY = b"${value}"`,
    `token = u'${value}'`,
    `token = u8"${value}"`,
    `secret = @"${value}"`,
    `secret = r#"${value}"#`,
    `API_KEY = """${value}"""`,
    `API_KEY = '''${value}'''`,
    `API_KEY = """\n    ${value}\n"""`,
    `token = """\npassword: "${value}"\n"""`,
  ])
    assert.equal(holds(text), true, text);
  assert.equal(holds(`token: ${value}`, "run.sh"), true, "a shell has no types");
  assert.equal(holds(`TOKEN=${value}.x`), false);
  assert.equal(holds(`TOKEN=${value}.x`, "run.sh"), true, "a shell takes a bare word as it is");
  assert.equal(holds('TOKEN="$(read_token 12345678)"', "run.sh"), false);
  assert.equal(holds(`token: ${value}`, "run.sh.in"), true, "every shell the hook sends");
  assert.equal(holds(`token: ${value}`, "values.yaml.tmpl"), true, "a template renders YAML");
  assert.equal(holds("token: {{ .Values.token2024 }}", "values.yaml.tmpl"), false);
  const notebook = (...source) => JSON.stringify({ cells: [{ cell_type: "code", source }] }, null, 1);
  assert.equal(holds(notebook("import os\n", `token = "${value}"`), "a.ipynb"), true, "its quotes are escaped");
  assert.equal(holds(notebook('API_KEY = """\n', `    ${value}\n`, '"""'), "a.ipynb"), true);
  assert.equal(holds(notebook("token = read()\n", "password: str"), "a.ipynb"), false);
  for (const text of [
    `local token = [[${value}]]`,
    `t["token"]=[==[\n${value}\n]==]`,
    `token[ids[1]] = "${value}"`,
    `local a = [[b]]\ntoken[ids[1]] = [[${value}]]`,
    `local open = "[["\nlocal token = [[${value}]]`,
    `local open = "[["\ntoken[ids[1]] = "${value}"`,
    `-- see [[\ntoken[ids[1]] = "${value}"`,
    `s:find("[[", 1, true)\ntoken[ids[1]] = "${value}"`,
    `token = "[[${value}"`,
    `--[==[\nlocal token = [[${value}]]\n]==]`,
    `local script = [==[\nlocal token = [[${value}]]\n]==]`,
    `-- x = [[\nlocal token = [[${value}]]`,
    `-- token = [[\nlocal token = [[${value}]]`,
  ])
    assert.equal(holds(text, "a.lua"), true, text);
  assert.equal(holds("local token = [[]] .. read(index0001)", "a.lua"), false, "the literal ends at its brackets");
  assert.equal(holds("local token = seen[ids[index0001]]", "a.lua"), false);
  assert.equal(holds(`{ password: |||\n    ${value}\n  ||| }`, "a.libsonnet"), true);
  assert.equal(holds(`{ password: "|||${value}" }`, "a.jsonnet"), true, "a quoted literal stays whole");
  assert.equal(holds("{ password: |||\n    ${secret2024}\n  ||| }", "a.jsonnet"), false);
});

const line = (rows, over = {}, about = {}) =>
  changesLine(
    { overlay_changes_known: true, overlay_changes: rows, ...over },
    { op: "code.callers", checked: 3, same: true, ...about },
  );

test("the line names each kind of change", () => {
  const at = (change, row) => ({ change, path: "src/auth.py", line: 0, was_line: 0, caller: "", callee: "", ...row });
  assert.equal(
    line([
      at("moved", { line: 131, was_line: 120, callee: "auth::login" }),
      at("removed", { line: 88, caller: "auth::login", callee: "auth::refresh_token" }),
      at("added", { path: "src/retry.py", line: 41, caller: "retry::backoff", callee: "auth::refresh_token(int)" }),
    ]),
    "Loom checked this answer against the 3 files you changed. Added: src/retry.py:41 backoff() calls refresh_token. Removed: the call at src/auth.py:88. Moved: src/auth.py:120 is now line 131.",
  );
  assert.equal(
    line([
      at("added", { path: "src/retry.py", line: 41, callee: "retry::backoff" }),
      at("added", { path: "run.py", line: 3, caller: "run.py", callee: "auth::login" }),
      at("removed", { path: "src/retry.py", line: 9, callee: "retry::wait" }),
      at("unresolved", { path: "src/api.py", line: 12, caller: "api::get", callee: "auth::refresh_token" }),
    ]),
    "Loom checked this answer against the 3 files you changed. Added: src/retry.py:41 backoff; run.py:3 calls login. Removed: wait at src/retry.py:9. Not resolved: src/api.py:12 calls refresh_token, which your edits no longer define.",
  );
  const cited = [
    at("moved", { path: "src/token.py", line: 4, was_line: 9, callee: "auth::login" }),
    at("unresolved", { line: 88, was_line: 88, callee: "src/auth.py:88" }),
    at("unresolved", { line: 12, was_line: 12, callee: "auth::gone" }),
  ];
  assert.equal(
    line(cited, {}, { op: "code.verify_citations", checked: 1 }),
    "Loom checked this answer against the 1 file you changed. Not resolved: src/auth.py:88; auth::gone at src/auth.py:12. Moved: auth::login is now at src/token.py:4.",
  );
});

test("no difference is said only of an answer that was compared and shows the same text", () => {
  assert.equal(line([]), "Loom checked this answer against the 3 files you changed: no difference.");
  assert.equal(line([], { overlay_changes_known: false }), "");
  assert.equal(line([], {}, { same: false }), "");
});

test("the line stops at 8 changes and at 600 characters, and counts the rest", () => {
  const moved = (n, dir) =>
    Array.from({ length: n }, (_, i) => ({ change: "moved", path: `${dir}/f${i}.py`, line: 2, was_line: 1 }));
  const eight = line(moved(10, "src"), { overlay_changes_more: 0 });
  assert.equal(eight.split(" is now line ").length - 1, 8);
  assert.match(eight, /, and 2 more in src\/f8\.py, src\/f9\.py: search those locally\.$/);
  assert.match(
    line(moved(12, "src"), { overlay_changes_more: 5 }),
    /, and 9 more in src\/f8\.py, src\/f9\.py, src\/f10\.py and other files: search those locally\.$/,
  );
  const long = line(moved(8, "d".repeat(150)));
  const [shown] = long.split(", and ");
  assert.ok(shown.length <= 600 && shown.endsWith("is now line 2"), "whole changes only");
  assert.match(long, /, and 5 more in /);
  assert.match(
    line(moved(2, "d".repeat(600))),
    /changed: 2 changes in d+\/f0\.py, d+\/f1\.py: search those locally\.$/,
  );
});

test("a file whose shown text the edits change is told apart, as no change names it", () => {
  const symbol = (body) => ({ definitions: [{ path: "a.py", symbol: "a::f", signature: "def f()", body }] });
  assert.deepEqual(staleFiles(symbol("return 1"), symbol("return 2"), ["a.py", "b.py"]), ["a.py"]);
  assert.deepEqual(staleFiles(symbol("return 1"), symbol("return 1"), ["a.py"]), []);
  assert.deepEqual(staleFiles(symbol(undefined), symbol("return 2"), ["a.py"]), [], "only its signature was shown");
  for (const [end, cut] of [
    ["\n", ""],
    ["\r\n", "\r"],
  ]) {
    const indexed = symbol(`def f():${end}    return 1${end}`);
    const sent = (value) => symbol(`def f():${end}    return ${value}${cut}`);
    assert.deepEqual(staleFiles(indexed, sent(1), ["a.py"]), [], "an indexed body keeps its last line end");
    assert.deepEqual(staleFiles(indexed, sent(2), ["a.py"]), ["a.py"]);
  }
  const outline = (key, name, signature) => ({ path: "a.py", entries: [{ [key]: name, signature }] });
  const now = outline("qualified_name", "a::f", "def f(x)");
  assert.deepEqual(staleFiles(outline("name", "f", "def f()"), now, ["a.py"]), ["a.py"]);
  assert.deepEqual(staleFiles(outline("name", "f", "def f(x)"), now, ["a.py"]), []);
});

test("a definition shown without all of its lines is told apart when it grew, and not when it moved", () => {
  const at = (start_line, end_line, more) => ({ path: "a.py", start_line, end_line, ...more });
  const stale = (shown, now) => staleFiles(shown, now, ["a.py"]);
  const outline = (start, end) => ({
    path: "a.py",
    entries: [at(1, 8, { name: "f", signature: "def f()" }), at(start, end, { name: "g", signature: "def g()" })],
  });
  assert.deepEqual(stale(outline(10, 40), outline(10, 45)), ["a.py"]);
  assert.deepEqual(stale(outline(10, 40), outline(15, 45)), []);
  // The bodies of a large class are left out of its text.
  const skeleton = (end) => ({ definitions: [at(1, end, { symbol: "a::C", body: "class C:\n    ..." })] });
  assert.deepEqual(stale(skeleton(200), skeleton(200)), []);
  assert.deepEqual(stale(skeleton(200), skeleton(205)), ["a.py"]);
  // Where the text does not fit either, its members are listed.
  const card = (start, name, signature = "()", line = 9) => ({
    definitions: [
      at(start, start + 199, {
        symbol: "a::C",
        signature: "class C",
        body: "",
        outline: [at(start + line, start + line + 3, { qualified_name: `a::C::${name}`, signature })],
      }),
    ],
  });
  assert.deepEqual(stale(card(1, "run"), card(1, "run")), []);
  assert.deepEqual(stale(card(1, "run"), card(5, "run")), [], "the class moved");
  assert.deepEqual(stale(card(1, "run"), card(1, "start")), ["a.py"]);
  assert.deepEqual(stale(card(1, "run"), card(1, "run", "(x)")), ["a.py"]);
  assert.deepEqual(stale(card(1, "run"), card(1, "run", "()", 12)), ["a.py"]);
  const near = (end) => ({ candidates: [at(10, end, { qualified_name: "a::login" })] });
  assert.deepEqual(stale(near(40), near(40)), []);
  assert.deepEqual(stale(near(40), near(45)), ["a.py"]);
});

test("a doc comment the edits rewrite is told apart, unless the compiler worded the one shown", () => {
  const answer = (description, tier) => ({
    definitions: [{ path: "a.go", symbol: "a::F", body: "func F() {}", description, tier }],
  });
  const stale = (shown, now) => staleFiles(shown, now, ["a.go"]);
  const now = answer("// F is new", "overlay");
  assert.deepEqual(stale(answer("// F is old", "treesitter"), now), ["a.go"]);
  assert.deepEqual(stale(answer("// F is new", "treesitter"), now), []);
  assert.deepEqual(stale(answer(undefined, "treesitter"), now), [], "none was shown");
  assert.deepEqual(stale(answer("F is new", "scip"), now), []);
  // Over MCP the tier most definitions have is named once.
  assert.deepEqual(stale({ ...answer("F is new"), defaults: { tier: "scip" } }, now), []);
});

test("a citation judged another way that no change names leaves nothing settled", () => {
  const edited = ["retry.py", "new.py"];
  const cite = (text, verdict, more) => ({ text, verdict, reason: "", ...more });
  const stale = (shown, now, overlay_changes = []) =>
    staleFiles({ citations: [shown] }, { citations: [now], overlay_changes }, edited);
  const at = (path, start_line, end_line) => ({ path, start_line, end_line, qualified_name: "login" });
  const one = cite("login", "resolved", { target: at("auth.py", 3, 9) });
  const two = cite("login", "ambiguous", {
    reason: "several_definitions",
    target: { definitions: 2 },
    candidates: [at("retry.py", 1, 2), at("auth.py", 3, 9)],
  });
  assert.deepEqual(stale(one, two), edited);
  assert.deepEqual(stale(two, one), edited);
  assert.deepEqual(stale(two, two), []);
  const candidates = [at("retry.py", 5, 6), at("auth.py", 3, 9)];
  assert.deepEqual(stale(two, { ...two, candidates }), ["retry.py"], "one of the definitions moved");
  // Over MCP an empty reason is left out, and the kind most citations have is named once.
  assert.deepEqual(stale({ ...one, reason: undefined }, { ...one, kind: "name" }), []);
  assert.deepEqual(stale(one, { ...one, target: at("auth.py", 3, 12) }), edited, "its definition grew");
  assert.deepEqual(stale(one, { ...one, reason: "qualifier_mismatch" }), edited);

  const line = (verdict, reason, target) => cite("new.py:100", verdict, { reason, target });
  const unknown = line("unresolved", "path_not_indexed");
  assert.deepEqual(stale(unknown, line("stale", "line_beyond_eof", { path: "new.py" })), edited);
  const found = line("resolved", "", { path: "new.py", unit: "file", start_line: 1, end_line: 120 });
  const added = { change: "added", path: "new.py", line: 100, was_line: 0, caller: "", callee: "new.py:100" };
  assert.deepEqual(stale(unknown, found, [added]), [], "a listed change names it");
  const chunk = line("resolved", "", { path: "new.py", unit: "other", start_line: 90, end_line: 110 });
  assert.deepEqual(stale(chunk, found), [], "a line in no definition");
});

test("a file is told apart when only one answer has a row of it and no change says so", () => {
  const calls = (caller, line, more) => ({ path: "a.py", line, from_symbol: `a::${caller}`, ...more });
  const stale = (shown, now, changes = []) =>
    staleFiles(shown, { candidate_sites: {}, ...now, overlay_changes: changes }, ["a.py", "b.py"]);
  const change = (word, line, was_line, caller) => ({ change: word, path: "a.py", line, was_line, caller });

  // Over MCP an answer names the one callee once.
  const shown = { seed: "x::f", edges: [calls("login", 3)] };
  const edges = (...rows) => ({ edges: rows.map((row) => ({ to_symbol: "x::f", ...row })) });
  assert.deepEqual(stale(shown, edges(calls("login", 3))), []);
  assert.deepEqual(stale(shown, edges(calls("login", 5)), [change("moved", 5, 3, "a::login")]), []);
  assert.deepEqual(stale(shown, edges(calls("sign_in", 3))), ["a.py"], "the caller has another name");
  assert.deepEqual(stale(shown, edges(calls("login", 3, { to_symbol: "x::g" }))), ["a.py"]);

  const impact = (...names) => ({ impacted_symbols: names.map((name) => ({ path: "a.py", qualified_name: name })) });
  assert.deepEqual(stale(impact(), impact("a::login"), [change("added", 3, 0, "a::login")]), []);
  assert.deepEqual(stale(impact("a::login"), impact(), [change("removed", 3, 3, "a::login")]), []);
  assert.deepEqual(stale(impact(), impact("a::login"), [change("moved", 5, 3, "a::login")]), ["a.py"]);
  const touched = { touched_symbols: [{ path: "a.py", qualified_name: "a::login", start_line: 3 }] };
  assert.deepEqual(stale(touched, touched), ["a.py"], "its lines are the index's in both answers");
  const lead = (count, ...lines) => ({
    lead: [{ callers: { count, top: lines.map((line) => ({ path: "a.py", line, caller: "a::Sub" })) } }],
  });
  assert.deepEqual(stale(lead(9, 3), lead(9, 3)), []);
  assert.deepEqual(stale(lead(9, 3), lead(9, 5)), ["a.py"]);
  assert.deepEqual(stale(lead(9), lead(9, 3)), [], "one past the first three, which now leads them");
  const added = [change("added", 7, 0, "a::login")];
  assert.deepEqual(stale(lead(9), lead(11, 3), added), ["a.py"]);

  // Of code.callees the caller is the function asked about, and the answer what it calls.
  const site = (callee_text) => ({
    candidate_sites: { groups: [{ sites: [{ path: "a.py", line: 12, caller: "a::f", callee_text }] }] },
  });
  assert.deepEqual(stale(site("old_helper"), site("old_helper")), []);
  assert.deepEqual(stale(site("old_helper"), site("new_helper")), ["a.py"]);

  const example = { definitions: [{ path: "x.py", examples: [{ path: "b.py", line: 1 }] }] };
  const type = { hierarchy: { subtypes: [{ path: "a.py", line: 1 }] } };
  assert.deepEqual(stale({ ...example, ...type }, {}), ["a.py", "b.py"]);
  const neighbours = [{ path: "x.py", qualified_name: "x::f", callers: ["a::login"] }];
  assert.deepEqual(stale({ neighbours }, { neighbours }), ["a.py", "b.py"], "a caller is named without its file");
  const near = (start_line) => ({ candidates: [{ path: "a.py", qualified_name: "a::login", start_line }] });
  assert.deepEqual(stale(near(3), near(3)), []);
  assert.deepEqual(stale(near(3), near(4)), ["a.py"]);
});

test("a number that changes with no listed change to say why leaves nothing settled", () => {
  const edited = ["a.py", "b.py"];
  const stale = (shown, now, overlay_changes = []) => staleFiles(shown, { ...now, overlay_changes }, edited);
  const added = [{ change: "added", path: "a.py", line: 3, was_line: 0, caller: "a::login" }];

  // A call that may be of the function is a listed site, or only counted.
  const declined = (ambiguous_calls, ...lines) => ({
    ambiguous_calls,
    candidate_sites: {
      returned: lines.length,
      groups: [{ sites: lines.map((line) => ({ path: "a.py", line, caller: "a::f", callee_text: "refresh" })) }],
    },
  });
  assert.deepEqual(stale(declined(1), declined(1)), []);
  assert.deepEqual(stale(declined(1), declined(2)), edited);
  assert.deepEqual(stale(declined(1), declined(2), added), edited, "no listed change is of such a call");
  assert.deepEqual(stale(declined(2), declined(1)), edited);
  assert.deepEqual(stale(declined(2), declined(1), added), [], "it can be the call that is now bound");
  assert.deepEqual(stale(declined(1), declined(2, 12)), ["a.py"], "the new one is a site");
  // Over MCP a block without sites is left out, and so is a count of 0.
  assert.deepEqual(stale({}, declined(0)), []);
  assert.deepEqual(stale({}, declined(1)), edited);

  // A summary has the numbers alone.
  const impact = (by_hop_counts) => ({ impacted_symbols: [], by_hop_counts });
  assert.deepEqual(stale(impact({ 1: 3 }), impact({ 1: 3 })), []);
  assert.deepEqual(stale(impact({ 1: 3 }), impact({ 1: 4 })), edited);
  assert.deepEqual(stale(impact({ 1: 3 }), impact({ 1: 4 }), added), []);
  assert.deepEqual(stale(impact(undefined), impact({})), [], "over MCP no counts are left out");
  assert.deepEqual(stale(impact(undefined), impact({ 1: 1 })), edited);
  assert.deepEqual(stale({ edges: [] }, { edges: [], by_hop_counts: { 1: 0 } }), [], "and those of a whole list");

  const lead = (count) => ({ lead: [{ callers: { count, top: [{ path: "a.py", line: 3, caller: "a::Sub" }] } }] });
  assert.deepEqual(stale(lead(9), lead(9)), []);
  for (const count of [8, 10]) assert.deepEqual(stale(lead(9), lead(count)), edited);
  assert.deepEqual(stale(lead(9), lead(10), added), []);
});

test("the environment of the process is what decides by default", (t) => {
  const root = repository(t);
  withEnv({ LOOM_WORKING_TREE: "send", CLAUDE_PROJECT_DIR: undefined }, () =>
    assert.deepEqual(workingTreeMode({ root }), SEND),
  );
});
