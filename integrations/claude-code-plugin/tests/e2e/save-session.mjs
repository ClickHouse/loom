#!/usr/bin/env node
// One Claude Code session that types `loom: save`, played the way the host
// starts the prompt hook (hooks/loom-record.mjs), against a recorder that
// logs every request and forwards it to a real Loom server.
// tests/integration/test_session_save.py runs it and reads what was saved.
//
//   node save-session.mjs --server <url> --org <org> --namespace <ns>
//     --scenario save|review|off --report <file>
//
// LOOM_API_KEY holds the token. The checkout is on feat/save and its
// transcript holds 3 prompts and 3 replies, one of them a decision. Scenario
// `save` types `loom: save`, waits up to 150 s for the save's outcome in the
// session's notices file, then types a second prompt. `review` does the same
// with capture review on. `off` types `loom: off-record`, then `loom: save`,
// then the second prompt. The report is {session_id, save_id, outputs:
// {save, next}: the hook's parsed stdout, notices: the notices file's events,
// requests: [{at_ms, path, headers, body}] for the memory and brief posts}.
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import { readNotices } from "../../lib/save-report.mjs";
import { hostEnv } from "../host-env.mjs";
import { runHook, wired } from "../mode-session.mjs";

const CC = fileURLToPath(new URL("../..", import.meta.url));
const ORIGIN = "https://github.com/loom-e2e/save.git";
const SCENARIOS = ["save", "review", "off"];
const USAGE =
  "usage: save-session.mjs --server <url> --org <org> --namespace <ns> --scenario save|review|off --report <file>";
// The posts a test reads back; every other request is forwarded and not kept.
const KEPT_OPS = new Set(["/v1/memory.set_from_messages", "/v1/session.brief_save"]);
const OUTCOME_MS = 150_000;
// The session's turns: the person states one decision the save must keep.
const TURNS = [
  ["Which retry policy should the export job use?", "Exponential backoff or a fixed delay both fit the job."],
  [
    "We decided the export job retries with exponential backoff capped at five minutes.",
    "Noted: exponential backoff, capped at five minutes, for the export job.",
  ],
  ["Write that into the job's config next.", "I will set the retry policy in the export job's config."],
];

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 2) {
    const key = /^--([a-z]+)$/.exec(argv[i])?.[1];
    if (!key || argv[i + 1] === undefined) throw new Error(`bad argument ${argv[i]}`);
    out[key] = argv[i + 1];
  }
  if (!SCENARIOS.includes(out.scenario) || !out.server || !out.org || !out.namespace || !out.report) {
    throw new Error(USAGE);
  }
  return out;
}

/** Forwards each request to `target` unchanged and keeps the memory and brief posts. */
async function recorder(target) {
  const requests = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", async () => {
      const body = Buffer.concat(chunks);
      const headers = { ...req.headers };
      for (const h of ["host", "connection", "content-length", "transfer-encoding", "keep-alive"]) delete headers[h];
      if (KEPT_OPS.has(req.url)) {
        const { authorization: _, ...shown } = headers;
        requests.push({ at_ms: Date.now(), path: req.url, headers: shown, body: JSON.parse(body.toString("utf8")) });
      }
      try {
        const r = await fetch(new URL(req.url, target), {
          method: req.method,
          headers,
          body: ["GET", "HEAD"].includes(req.method) ? undefined : body,
        });
        res.writeHead(r.status, { "content-type": r.headers.get("content-type") || "application/json" });
        res.end(Buffer.from(await r.arrayBuffer()));
      } catch {
        res.writeHead(502);
        res.end();
      }
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    requests,
    close: () => {
      server.closeAllConnections();
      server.close();
    },
  };
}

/** A home, a temp directory and a checkout on feat/save whose origin is `ORIGIN`. */
function sandbox() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-save-")));
  const box = { dir, home: path.join(dir, "home"), tmp: path.join(dir, "tmp"), cwd: path.join(dir, "work") };
  for (const d of [path.join(box.home, ".loom"), box.tmp, box.cwd]) fs.mkdirSync(d, { recursive: true });
  fs.writeFileSync(path.join(box.cwd, "export.py"), "RETRIES = 3\n");
  const git = (...a) => execFileSync("git", a, { cwd: box.cwd, stdio: "ignore" });
  git("init", "-q", "-b", "main");
  git("remote", "add", "origin", ORIGIN);
  git("add", "-A");
  git("-c", "user.name=e2e", "-c", "user.email=e2e@example.com", "commit", "-q", "-m", "base");
  git("checkout", "-q", "-b", "feat/save");
  return { ...box, transcript: path.join(dir, "session.jsonl") };
}

/** Claude Code's transcript rows for `TURNS`, a second apart and ending a minute ago. */
function transcriptRows(sid) {
  const start = Date.now() - 60_000 - TURNS.length * 2000;
  return TURNS.flatMap(([ask, reply], i) => [
    {
      uuid: randomUUID(),
      timestamp: new Date(start + i * 2000).toISOString(),
      sessionId: sid,
      type: "user",
      message: { role: "user", content: ask },
    },
    {
      uuid: randomUUID(),
      timestamp: new Date(start + i * 2000 + 1000).toISOString(),
      sessionId: sid,
      type: "assistant",
      message: { id: `msg_${i}`, model: "claude-e2e", role: "assistant", content: [{ type: "text", text: reply }] },
    },
  ]);
}

/** The first outcome event of save `id` in the session's notices file, within `OUTCOME_MS`. */
async function outcome(sid, tmp, id) {
  const deadline = Date.now() + OUTCOME_MS;
  for (;;) {
    const ev = readNotices(sid, { tmp }).find((e) => e.id === id && ["done", "failed", "unknown"].includes(e.e));
    if (ev || Date.now() > deadline) return ev ?? null;
    await delay(500);
  }
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const manifest = JSON.parse(fs.readFileSync(path.join(CC, "hooks", "hooks.json"), "utf8"));
  const rec = await recorder(opts.server);
  const box = sandbox();
  const sid = `save-${opts.scenario}-${randomUUID()}`;
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: box.home,
    TMPDIR: box.tmp,
    LOOM_BASE_URL: rec.url,
    LOOM_API_KEY: process.env.LOOM_API_KEY || "",
    LOOM_ORG: opts.org,
    LOOM_NAMESPACE: opts.namespace,
    LOOM_AUTO_SIGNUP: "off",
    LOOM_HOOK_TIMEOUT_MS: "5000",
    LOOM_CAPTURE_REVIEW: opts.scenario === "review" ? "on" : "off",
    CLAUDE_PLUGIN_ROOT: CC,
    CLAUDE_PLUGIN_OPTION_SERVER_URL: `${rec.url}/mcp?toolset=coding&schema_profile=plugin`,
  });
  for (const row of transcriptRows(sid)) fs.appendFileSync(box.transcript, `${JSON.stringify(row)}\n`);
  const prompt = async (text) => {
    const stdin = JSON.stringify({
      hook_event_name: "UserPromptSubmit",
      session_id: sid,
      transcript_path: box.transcript,
      cwd: box.cwd,
      prompt: text,
    });
    const done = await Promise.all(wired(manifest, "UserPromptSubmit").map((h) => runHook(h, CC, env, box.cwd, stdin)));
    for (const d of done) {
      if (d.code !== 0 || d.stderr.trim()) throw new Error(`${d.script}: exit ${d.code} ${d.stderr}`);
    }
    const out = done
      .map((d) => d.stdout)
      .join("")
      .trim();
    return out ? JSON.parse(out) : {};
  };
  const outputs = {};
  let saveId = "";
  try {
    if (opts.scenario === "off") outputs.off = await prompt("loom: off-record");
    outputs.save = await prompt("loom: save");
    saveId = readNotices(sid, { tmp: box.tmp }).find((e) => e.e === "sent" && e.trigger === "save")?.id ?? "";
    if (saveId && !(await outcome(sid, box.tmp, saveId))) throw new Error(`save ${saveId} had no outcome`);
    outputs.next = await prompt("Set the retry policy in the config now.");
  } finally {
    rec.close();
    fs.writeFileSync(
      opts.report,
      JSON.stringify({
        session_id: sid,
        save_id: saveId,
        outputs,
        notices: readNotices(sid, { tmp: box.tmp }),
        requests: rec.requests,
      }),
    );
    fs.rmSync(box.dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }
}

main().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
