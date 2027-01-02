// One line at session start counts the person's rows kept in their own scope
// because they drew on items only some readers may open: in the notice the
// host shows the person, after any other, never inside the primer the host
// caches; nothing for none.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { keptLine, sessionStartOutput, startOutputWithKept, startPackBody } from "../lib/session-start.mjs";
import { hostEnv } from "./host-env.mjs";
import { switchesShown } from "./shown-notices.mjs";

const HOOK = fileURLToPath(new URL("../hooks/loom-session-start.mjs", import.meta.url));
const PLUGIN = { CLAUDE_PLUGIN_ROOT: fileURLToPath(new URL("..", import.meta.url)) };
const claims = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "ana", jti: "t1" })}.sig`;
const LINK = "https://loom.example.com/memories?namespace=dev&status=kept";
const SAID = "kept in your own scope because";

test("one line for one row and for many, 10,000+ once the count stopped, none for none", () => {
  assert.equal(
    keptLine({ count: 1, capped: false, link: LINK }),
    `1 memory is kept in your own scope because it drew on items only some readers may open: ${LINK}`,
  );
  assert.equal(
    keptLine({ count: 5000, capped: false, link: LINK }),
    `5,000 memories are kept in your own scope because they drew on items only some readers may open: ${LINK}`,
  );
  assert.match(keptLine({ count: 10000, capped: true, link: LINK }), /^10,000\+ memories are kept /);
  for (const none of [{ count: 0, capped: false, link: LINK }, null, undefined, {}, { count: "3" }, { count: -1 }]) {
    assert.equal(keptLine(none), "", JSON.stringify(none));
  }
  // A path is the dashboard's on the server; a link of another scheme is left out.
  assert.match(
    keptLine({ count: 2, link: "/memories" }, { serverUrl: "http://127.0.0.1:7777" }),
    /: http:\/\/127\.0\.0\.1:7777\/memories$/,
  );
  assert.match(keptLine({ count: 2, link: "javascript:alert(1)" }), /may open$/);
  // A session-start pack asks for the count; one asked again for another branch does not.
  const scope = { org: "o", namespace: "n", agent: "a", project: "p" };
  assert.equal(startPackBody(scope, {}, { env: {} }).kept_count, true);
  assert.ok(!("kept_count" in startPackBody(scope, {}, { env: {}, keptCount: false })));
});

test("rows in several namespaces say how many, and the link is the one that holds the most", () => {
  assert.equal(
    keptLine({ count: 12, capped: false, namespaces: 3, link: LINK }),
    `12 memories are kept in your own scope because they drew on items only some readers may open, in 3 namespaces; the one that holds the most: ${LINK}`,
  );
  // One namespace, or a server a release behind that sends no `namespaces`: no count of namespaces.
  for (const namespaces of [1, undefined, "3"]) {
    assert.equal(
      keptLine({ count: 2, namespaces, link: LINK }),
      `2 memories are kept in your own scope because they drew on items only some readers may open: ${LINK}`,
    );
  }
  assert.match(keptLine({ count: 2, namespaces: 2, link: "javascript:alert(1)" }), /may open, in 2 namespaces$/);
});

test("the line follows the other notices, and the primer is the same with it or without", () => {
  const primer = "## Loom memory\n- a pinned row\n";
  const line = keptLine({ count: 3, link: LINK });
  const shown = JSON.parse(startOutputWithKept(primer, "Another notice.", line, { systemMessage: true }));
  assert.deepEqual(shown.systemMessage.split("\n"), ["Another notice.", line]);
  assert.equal(shown.hookSpecificOutput.additionalContext, sessionStartOutput(primer));
  assert.equal(JSON.parse(startOutputWithKept(primer, "", line, { systemMessage: true })).systemMessage, line);
  // No line: the output as it was.
  assert.equal(startOutputWithKept(primer, "", "", { systemMessage: true }), sessionStartOutput(primer));
  // A host that shows no notice reads it as the last line, after the primer, for the agent to pass on.
  assert.equal(startOutputWithKept(primer, "", line), `${primer}Tell the user once: ${line}\n`);
  assert.equal(startOutputWithKept("", "", line), `Tell the user once: ${line}\n`);
});

/** A fake Loom whose context.pack answers `answer.kept` beside a fixed primer to a pack
 *  that sends `kept_count`, as the server does: null for an answer with none and a
 *  status for a failed pack. */
async function fakeLoom(answer) {
  const packs = [];
  const srv = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const op = req.url.replace(/^\/v1\//, "");
      const { kept } = answer;
      const pack = op === "context.pack" ? JSON.parse(raw) : null;
      if (pack) packs.push(pack);
      const failed = pack && typeof kept === "number";
      const body =
        pack && !failed
          ? { rendered: "<pinned>Deploys go out on Tuesdays.</pinned>", ...(kept && pack.kept_count && { kept }) }
          : {};
      res.writeHead(failed ? kept : 200, { "content-type": "application/json" });
      res.end(JSON.stringify(body));
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  return {
    url: `http://127.0.0.1:${srv.address().port}`,
    packs,
    close: () => {
      srv.closeAllConnections();
      srv.close();
    },
  };
}

/** A home and a folder in it, and a function that runs the session-start hook
 *  there against one fake Loom answering `kept`, for a session start of `source`:
 *  what it printed, and the packs it sent. Runs in one home differ only by what the
 *  server answered once a first run has said what a first session says. */
function home(t) {
  const base = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-kept-")));
  const cwd = path.join(base, "work");
  fs.mkdirSync(cwd, { recursive: true });
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  switchesShown(base);
  const answer = { kept: null };
  const served = fakeLoom(answer);
  t.after(async () => (await served).close());
  return async (kept, { client = "claude-code", env = PLUGIN, source = "startup" } = {}) => {
    const loom = await served;
    answer.kept = kept;
    const sent = loom.packs.length;
    const out = await new Promise((resolve) => {
      const child = spawn(process.execPath, [HOOK, "SessionStart", client], {
        cwd: base,
        env: hostEnv({
          PATH: process.env.PATH,
          HOME: base,
          TMPDIR: base,
          LOOM_BASE_URL: loom.url,
          LOOM_API_KEY: TOKEN,
          LOOM_SHUNT_REPORT: "off",
          ...env,
        }),
        stdio: ["pipe", "pipe", "ignore"],
      });
      let text = "";
      child.stdout.on("data", (c) => (text += c));
      child.on("close", () => resolve(text));
      child.stdin.end(JSON.stringify({ cwd, session_id: "s1", hook_event_name: "SessionStart", source }));
    });
    return { out, packs: loom.packs.slice(sent) };
  };
}

const parts = (out) =>
  out.startsWith("{")
    ? {
        notice: JSON.parse(out).systemMessage ?? "",
        primer: JSON.parse(out).hookSpecificOutput?.additionalContext ?? "",
      }
    : { notice: "", primer: out };

test("the session start asks for the count and says it in the notice, leaving the primer byte-equal", async (t) => {
  const start = home(t);
  await start(null);
  const counted = await start({ count: 5000, capped: false, link: LINK });
  assert.equal(counted.packs[0].kept_count, true);
  const without = await start(null);
  const a = parts(counted.out);
  const b = parts(without.out);
  assert.ok(a.primer.includes("Deploys go out on Tuesdays."), a.primer);
  assert.equal(a.primer, b.primer, "the cached primer does not change with the count");
  assert.equal(a.notice.split("\n").at(-1), keptLine({ count: 5000, link: LINK }));
  assert.ok(!b.notice.includes(SAID) && !b.primer.includes(SAID));
  // A count of 0 and a failed pack say nothing.
  for (const kept of [{ count: 0, capped: false, link: LINK }, 503]) {
    const { out } = await start(kept);
    assert.ok(!out.includes(SAID), out);
  }
});

test("a compaction's session start asks for no count and says no line: its conversation has had it", async (t) => {
  const start = home(t);
  await start(null);
  const { out, packs } = await start({ count: 3, capped: false, link: LINK }, { source: "compact" });
  assert.ok(packs.length, "the compaction's primer is packed");
  assert.ok(
    packs.every((p) => !("kept_count" in p)),
    JSON.stringify(packs),
  );
  assert.ok(out.includes("Deploys go out on Tuesdays.") && !out.includes(SAID), out);
});

test("a host that shows no notice prints the line last, after the primer, for the agent to pass on", async (t) => {
  const { out } = await home(t)({ count: 12, capped: false, link: LINK }, { client: "codex", env: {} });
  const lines = out.trimEnd().split("\n");
  assert.equal(lines.at(-1), `Tell the user once: ${keptLine({ count: 12, link: LINK })}`);
  assert.ok(out.indexOf("Deploys go out on Tuesdays.") < out.indexOf(SAID));
});

test("quiet_notices: the count is still said, it says who can read those rows", async (t) => {
  const start = home(t);
  const env = { ...PLUGIN, LOOM_QUIET_NOTICES: "on" };
  await start(null, { env });
  const { out } = await start({ count: 3, capped: false, link: LINK }, { env });
  assert.equal(parts(out).notice.split("\n").at(-1), keptLine({ count: 3, link: LINK }), out);
  const codex = await start(
    { count: 3, capped: false, link: LINK },
    { client: "codex", env: { LOOM_QUIET_NOTICES: "on" } },
  );
  assert.equal(codex.out.trimEnd().split("\n").at(-1), `Tell the user once: ${keptLine({ count: 3, link: LINK })}`);
});
