// Getting a checkout's repository indexed: the line its first session hears,
// the command that asks the server, and the option that asks unasked
// (lib/index-offer.mjs, bin/loom-index.mjs), against a stub Loom server.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";

import { assertMode, hostEnv } from "./host-env.mjs";
import { firstUseLine, httpsRemote, indexOnOpen, refusalText } from "../lib/index-offer.mjs";

const HOOK = fileURLToPath(new URL("../hooks/loom-session-start.mjs", import.meta.url));
const BIN = fileURLToPath(new URL("../bin/loom-index.mjs", import.meta.url));
const PLUGIN = { CLAUDE_PLUGIN_ROOT: fileURLToPath(new URL("..", import.meta.url)) };
const claims = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "o", namespaces: ["dev"], sub: "dev" })}.sig`;
const REMOTE = "https://github.com/z/w.git";
const PLAIN = "# Loom code index: z/w is not an indexed repository.";

/** A stub Loom that lists `repos` and answers `code.repo.add` with `add`
 *  ({status, body}); `sent` holds every request as {op, body}. */
async function fakeLoom({ repos = [], add = { status: 200, body: {} } } = {}) {
  const sent = [];
  const srv = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const op = req.url.replace(/^\/v1\//, "");
      sent.push({ op, body: raw ? JSON.parse(raw) : null, auth: req.headers.authorization || "" });
      const answer = op === "code.repo.add" ? add : { status: 200, body: op === "code.repos" ? { repos } : {} };
      res.writeHead(answer.status, { "content-type": "application/json" });
      res.end(JSON.stringify(answer.body));
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  return {
    url: `http://127.0.0.1:${srv.address().port}`,
    sent,
    adds: () => sent.filter((s) => s.op === "code.repo.add"),
    close: () => {
      srv.closeAllConnections();
      srv.close();
    },
  };
}

const REGISTERED = {
  status: 200,
  body: { org: "o", namespace: "code-w", repo: "z/w", branch: "main", index_stage: "queued" },
};
const refusal = (status, code, message) => ({ status, body: { detail: { code, message } } });

/** A checkout whose origin is `origin` and a home of its own, removed after the test. */
function checkout(t, origin = "git@github.com:z/w.git") {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-index-home-")));
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-index-repo-")));
  execFileSync("git", ["init", "-q"], { cwd: dir });
  if (origin) execFileSync("git", ["remote", "add", "origin", origin], { cwd: dir });
  t.after(() => {
    fs.rmSync(home, { recursive: true, force: true });
    fs.rmSync(dir, { recursive: true, force: true });
  });
  return { home, dir, offers: path.join(home, ".loom", "index-offers.json") };
}

function run(script, args, { url, home, cwd, env = {}, stdin }) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [script, ...args], {
      cwd,
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: home,
        TMPDIR: home,
        LOOM_BASE_URL: url,
        LOOM_API_KEY: TOKEN,
        ...env,
      }),
      stdio: ["pipe", "pipe", "ignore"],
    });
    let out = "";
    child.stdout.on("data", (c) => (out += c));
    child.on("close", (code) => resolve({ out, code }));
    child.stdin.end(stdin || "");
  });
}

/** One SessionStart in `box`'s checkout, as the host runs the hook; its stdout. */
async function session(loom, box, { client, env = PLUGIN } = {}) {
  const stdin = JSON.stringify({ cwd: box.dir, session_id: "s1", hook_event_name: "SessionStart" });
  const args = ["SessionStart", ...(client ? [client] : [])];
  // The memory plane's lines are not this file's subject.
  return (
    await run(HOOK, args, { url: loom.url, home: box.home, cwd: box.home, env: { LOOM_MODE: "code", ...env }, stdin })
  ).out;
}

const command = (loom, box, env = {}) => run(BIN, [], { url: loom.url, home: box.home, cwd: box.dir, env });
const saved = (box) => JSON.parse(fs.readFileSync(box.offers, "utf8"));

test("the remote sent to the server is its HTTPS address, with no credential, port, query or local path", () => {
  for (const remote of [
    "git@github.com:z/w.git",
    "ssh://git@github.com:22/z/w.git",
    "https://user:secret-token@github.com/z/w.git",
    "https://github.com/z/w/",
    "http://GitHub.com/z/w.git?token=abc#frag",
  ]) {
    assert.equal(httpsRemote(remote), REMOTE, remote);
  }
  assert.equal(httpsRemote("git@gitlab.example:group/sub/app.git"), "https://gitlab.example/group/sub/app.git");
  for (const local of [
    "",
    "/srv/git/app.git",
    "../app",
    "file:///srv/git/app.git",
    "C:\\src\\app",
    "https://github.com/app",
  ]) {
    assert.equal(httpsRemote(local), "", local);
  }
});

test("the first session in a repository no index holds names the command once; the machine remembers it", async (t) => {
  const loom = await fakeLoom();
  t.after(loom.close);
  const box = checkout(t);
  const first = await session(loom, box);
  assert.equal(
    first,
    `${PLAIN} Tell the user once: \`/loom:loom-index\` asks ${loom.url} to clone and index it, ` +
      "for code pointers with prompts and the code search tools.\n",
  );
  // Remembered beside the config, for this server and this repository, in a private file.
  assert.deepEqual(Object.keys(saved(box)), [`${loom.url} ${REMOTE}`]);
  assert.equal(saved(box)[`${loom.url} ${REMOTE}`].state, "offered");
  assertMode(box.offers, 0o600);
  // Every later session, under either client, says only that no index holds it.
  assert.equal(await session(loom, box), `${PLAIN}\n`);
  assert.match(await session(loom, box, { client: "codex", env: {} }), /is not an indexed repository\.\n/);
  assert.doesNotMatch(await session(loom, box, { client: "codex", env: {} }), /loom-index/);
  // With the option off, nothing was registered: the lookups alone reached the server.
  assert.deepEqual(loom.adds(), []);
  assert.deepEqual([...new Set(loom.sent.map((s) => s.op))].sort(), ["code.repos", "health"]);
});

test("Codex names its own command, and another repository or another server is said once more", async (t) => {
  const loom = await fakeLoom();
  const other = await fakeLoom();
  t.after(loom.close);
  t.after(other.close);
  const box = checkout(t);
  assert.match(await session(loom, box, { client: "codex", env: {} }), /Tell the user once: `\$loom-index` asks /);
  assert.match(await session(other, box), /Tell the user once: `\/loom:loom-index` asks /);
  assert.equal(Object.keys(saved(box)).length, 2);
});

test("memory mode, a checkout with no remote and an agent hear no offer, and nothing is remembered or sent", async (t) => {
  const loom = await fakeLoom();
  t.after(loom.close);
  const box = checkout(t);
  const memory = await session(loom, box, { env: { ...PLUGIN, LOOM_MODE: "memory", LOOM_INDEX_ON_OPEN: "on" } });
  assert.doesNotMatch(memory, /Loom code index|loom-index/);
  assert.deepEqual(
    loom.sent.filter((s) => s.op.startsWith("code.")),
    [],
  );
  assert.equal(fs.existsSync(box.offers), false);

  const bare = checkout(t, "");
  assert.match(await session(loom, bare), /^# Loom code index: this checkout has no git remote[^\n]*\n$/);
  const local = checkout(t, "/srv/git/app.git");
  assert.doesNotMatch(
    await session(loom, local, { env: { ...PLUGIN, LOOM_INDEX_ON_OPEN: "on" } }),
    /loom-index|index_on_open/,
  );
  assert.deepEqual(loom.adds(), []);

  // An agent has no person to tell and registers nothing as a side effect.
  const config = { LOOM_CONFIG_FILE: path.join(box.home, ".loom", "config.json") };
  const agent = { LOOM_CLIENT_ID: "bot", LOOM_WORKLOAD_TOKEN: "w", LOOM_INDEX_ON_OPEN: "on", ...config };
  const post = async () => assert.fail("an agent's session asked the server");
  assert.equal(await firstUseLine(box.dir, { client: "claude-code", serverUrl: loom.url, env: agent, post }), "");
  assert.equal(fs.existsSync(box.offers), false);
  // The same call for a person is the offer: the guard above is what kept it silent.
  assert.match(
    await firstUseLine(box.dir, { client: "claude-code", serverUrl: loom.url, env: config, post }),
    /loom-index/,
  );
  assert.equal(saved(box)[`${loom.url} ${REMOTE}`].state, "offered");
});

test("index_on_open is off unless the variable, the option or the config turns it on", () => {
  assert.equal(indexOnOpen({}), false);
  assert.equal(indexOnOpen({ CLAUDE_PLUGIN_OPTION_INDEX_ON_OPEN: "true" }), true);
  assert.equal(indexOnOpen({ LOOM_INDEX_ON_OPEN: "off", CLAUDE_PLUGIN_OPTION_INDEX_ON_OPEN: "true" }), false);
  assert.equal(indexOnOpen({ LOOM_INDEX_ON_OPEN: "on" }), true);
  const manifest = JSON.parse(fs.readFileSync(new URL("../.claude-plugin/plugin.json", import.meta.url), "utf8"));
  assert.equal(manifest.userConfig.index_on_open.default, false);
});

test("with index_on_open the first session asks the server once, with the remote's address and nothing else", async (t) => {
  const loom = await fakeLoom({ add: REGISTERED });
  t.after(loom.close);
  const box = checkout(t, "https://user:secret-token@github.com/z/w.git");
  const on = { ...PLUGIN, CLAUDE_PLUGIN_OPTION_INDEX_ON_OPEN: "true" };
  const first = await session(loom, box, { env: on });
  assert.equal(
    first,
    `${PLAIN} The \`index_on_open\` option asked ${loom.url} to index it as code-w; the code tools answer ` +
      "once the first index is built, and `/loom:loom-index` shows how far it is.\n",
  );
  assert.deepEqual(
    loom.adds().map((s) => s.body),
    [{ org: "o", repo: REMOTE, branch: "" }],
  );
  assert.equal(loom.adds()[0].auth, `Bearer ${TOKEN}`);
  assert.doesNotMatch(JSON.stringify(loom.sent), /secret-token/);
  assert.equal(saved(box)[`${loom.url} ${REMOTE}`].state, "asked");
  // A later session in a repository still being cloned asks nothing more.
  assert.equal(await session(loom, box, { env: on }), `${PLAIN}\n`);
  assert.equal(loom.adds().length, 1);
});

test("with index_on_open a refusal is said once and not asked again; a server that did not answer is asked again", async (t) => {
  const refusing = await fakeLoom({ add: refusal(403, "AUTH_INSUFFICIENT", "only platform admins add repositories") });
  t.after(refusing.close);
  const on = { ...PLUGIN, LOOM_INDEX_ON_OPEN: "on" };
  const box = checkout(t);
  assert.equal(
    await session(refusing, box, { env: on }),
    `${PLAIN} Tell the user once: the \`index_on_open\` option asked for its index, and this Loom token may not ` +
      `add a repository on ${refusing.url}; \`/loom:loom-index\` says more.\n`,
  );
  assert.equal(await session(refusing, box, { env: on }), `${PLAIN}\n`);
  assert.equal(refusing.adds().length, 1);
  assert.equal(saved(box)[`${refusing.url} ${REMOTE}`].state, "refused");

  // A person who saw the offer and then turned the option on is asked for once.
  const later = await fakeLoom({ add: REGISTERED });
  t.after(later.close);
  const seen = checkout(t);
  await session(later, seen);
  assert.match(await session(later, seen, { env: on }), /The `index_on_open` option asked /);
  assert.equal(later.adds().length, 1);

  // No answer, a rejected token, a rate limit and a failing server say nothing of the repository.
  const silent = checkout(t);
  const env = { LOOM_INDEX_ON_OPEN: "on", LOOM_CONFIG_FILE: path.join(silent.home, ".loom", "config.json") };
  for (const answer of [
    { status: 0, body: null, error: "timeout" },
    { status: 401 },
    { status: 429 },
    { status: 503 },
  ]) {
    const opts = {
      client: "claude-code",
      serverUrl: "http://loom.test",
      token: TOKEN,
      org: "o",
      env,
      post: async () => answer,
    };
    assert.equal(await firstUseLine(silent.dir, opts), "", `HTTP ${answer.status}`);
  }
  assert.equal(fs.existsSync(silent.offers), false);
});

test("the command registers the checkout's repository and says where to see progress", async (t) => {
  const loom = await fakeLoom({ add: REGISTERED });
  t.after(loom.close);
  const box = checkout(t, "https://user:secret-token@github.com/z/w.git");
  const { out, code } = await command(loom, box);
  assert.equal(
    out,
    `loom: asked ${loom.url} to index ${REMOTE}: registered as code-w (branch main), queued. The server clones it ` +
      "and builds the index in the background; run this again to see progress, and start a new session to use it\n",
  );
  assert.equal(code, 0);
  assert.deepEqual(
    loom.sent.map((s) => [s.op, s.body]),
    [
      ["code.repos", { consumer: "claude-code-index", repos: ["z/w"] }],
      ["code.repo.add", { org: "o", repo: REMOTE, branch: "" }],
    ],
  );
  assert.doesNotMatch(JSON.stringify(loom.sent), /secret-token/);
  // The session that follows does not offer what was just asked for.
  assert.equal(await session(loom, box), `${PLAIN}\n`);
});

test("the command says how far a listed repository's index is, and asks for nothing more", async (t) => {
  const row = { org: "o", namespace: "code-w", repo: "z/w", branch: "main", readable: true };
  const building = {
    ...row,
    stage: "indexing",
    stage_detail: JSON.stringify({ done: 800, total: 2000, eta: "~3 min" }),
  };
  const cases = [
    [
      building,
      /is building the index of z\/w @ main \(code-w\): indexing, 800 of 2000 files, ~3 min left\. Run this again/,
      0,
    ],
    [
      { ...row, stage: "ready", git_head: "0123456789abcdef" },
      /z\/w @ main is indexed on \S+ as code-w at commit 012345678; a new session uses it/,
      0,
    ],
    [
      { ...row, stage: "error", stage_detail: '{"reason":"clone timed out"}' },
      /the first index of z\/w @ main failed on \S+: clone timed out;/,
      1,
    ],
  ];
  for (const [listed, said, exit] of cases) {
    const loom = await fakeLoom({ repos: [listed] });
    t.after(loom.close);
    const { out, code } = await command(loom, checkout(t));
    assert.match(out, said);
    assert.equal(code, exit);
    assert.deepEqual(loom.adds(), []);
  }
});

test("the command says plainly why the server refused: no right to add, a remote it cannot read, no adding on request", async (t) => {
  const cases = [
    [
      refusal(
        403,
        "AUTH_INSUFFICIENT",
        "only platform admins add repositories or branches on this deployment; ask the operator",
      ),
      /^loom: this Loom token may not add a repository on \S+: only platform admins add repositories or branches on this deployment; ask the operator\n$/,
    ],
    [
      refusal(422, "REMOTE_REFUSED", "the remote did not answer: Repository not found."),
      /^loom: \S+ could not read https:\/\/github\.com\/z\/w\.git: the remote did not answer: Repository not found\. It reads the remote with no credential of yours: add a private repository at \S+\/ \(Repositories\) with an access token; a remote the server's network cannot reach cannot be indexed, since Loom indexes its own clone and not this checkout\n$/,
    ],
    [
      refusal(422, "SANDBOX_UNAVAILABLE", "adding repositories needs the repository-job sandbox; ask the operator"),
      /adds no repository on request: adding repositories needs the repository-job sandbox; ask the operator\. On a Loom you run yourself, list the repository in LOOM_CODE_REPOS_JSON and run the first index \(https:\/\/\S+\)\n$/,
    ],
    [
      refusal(422, "REPO_EXISTS", "z/w @ main is already indexed here; join it instead"),
      /already holds it: [^\n]*Join it or ask for access at /,
    ],
    [
      refusal(422, "REPO_QUOTA", "this org already holds 20 repository indexes"),
      /did not take it: this org already holds 20 repository indexes\n$/,
    ],
    // Answers that may differ later are said and not remembered.
    [{ status: 401, body: {} }, /rejected this Loom token; the status check says why\n$/, false],
    [{ status: 500, body: null }, /did not take it \(HTTP 500\)\n$/, false],
  ];
  for (const [add, said, remembered = true] of cases) {
    const loom = await fakeLoom({ add });
    t.after(loom.close);
    const box = checkout(t);
    const { out, code } = await command(loom, box);
    assert.match(out, said);
    assert.equal(code, 1);
    // A refusal is the user's to act on: the option does not ask again for it.
    if (remembered) assert.equal(saved(box)[`${loom.url} ${REMOTE}`].state, "refused");
    else assert.equal(fs.existsSync(box.offers), false);
  }
  assert.match(
    refusalText({ http: 404, code: "", message: "" }, { serverUrl: "http://l", remote: REMOTE }),
    /does not serve code\.repo\.add/,
  );
});

test("the command asks nothing in memory mode, outside a checkout, without a remote or without a token", async (t) => {
  const loom = await fakeLoom({ add: REGISTERED });
  t.after(loom.close);
  const box = checkout(t);
  const memory = await command(loom, box, { LOOM_MODE: "memory" });
  assert.deepEqual(
    [memory.out, memory.code],
    ["loom: this install runs in memory mode, which leaves Loom's code index out: nothing asked\n", 0],
  );
  const outside = await run(BIN, [], { url: loom.url, home: box.home, cwd: box.home });
  assert.deepEqual([outside.out, outside.code], ["loom: not inside a git checkout: nothing to index\n", 1]);
  const local = await command(loom, checkout(t, "/srv/git/app.git"));
  assert.match(local.out, /^loom: this checkout has no git remote a server could clone[^\n]*: nothing asked\n$/);
  const anonymous = await command(loom, checkout(t), { LOOM_API_KEY: "", LOOM_AUTO_SIGNUP: "off" });
  assert.match(anonymous.out, /^loom: no Loom token; /);
  assert.equal((await run(BIN, ["--now"], { url: loom.url, home: box.home, cwd: box.dir })).code, 2);
  assert.deepEqual(loom.sent, []);
});

test("the skill runs only when the user types it, and says what is sent", () => {
  const skill = fs.readFileSync(new URL("../skills/loom-index/SKILL.md", import.meta.url), "utf8");
  assert.match(skill.split("\n---\n")[0], /^disable-model-invocation: true$/m);
  assert.match(skill, /bin\/loom-index\.mjs/);
  assert.match(skill, /HTTPS address without credentials/);
  assert.match(skill, /No file, prompt or git credential leaves the machine/);
});
