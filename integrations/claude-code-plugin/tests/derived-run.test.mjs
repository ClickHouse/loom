// The run a hook write cites (`derived_from_run`), so the server labels the write
// from the session's reads, and a write refused for want of one: noted once in the
// session, never resent, and told once on the machine at the next prompt.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { hostEnv } from "./host-env.mjs";
import { rowPost } from "../lib/repo-row.mjs";
import {
  derivationNotice,
  derivationRefused,
  derivationRefusedIn,
  noteDerivationRefused,
  refusedForRun,
  runCitation,
  writeRunBegun,
} from "../lib/run-hook.mjs";
import { briefBody } from "../lib/session-brief.mjs";
import { scratchpadAppendBody, setBody } from "../lib/working-memory.mjs";

const scope = { org: "acme", namespace: "coding", agent: "claude-code", project: "loom" };
const ON = { LOOM_RUN_LEDGER: "on" };

/** A fresh temporary folder for one case's session state, and one for its durable markers. */
function dirs() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "loom-derived-run-"));
  const tmp = path.join(root, "tmp");
  const durable = path.join(root, "durable");
  fs.mkdirSync(tmp);
  return { tmp, durable };
}

/** A 422 refusal with `reason`, as the server answers it. */
const refusal = (reason, code = "VALIDATION_FAILED", status = 422) => ({
  status,
  body: { detail: { code, message: "m", reason } },
});

test("a Claude Code session whose run began cites cc-<session>", () => {
  const { tmp } = dirs();
  writeRunBegun("s1", "cc-s1", { tmp });
  assert.deepEqual(runCitation("s1", { tmp, client: "claude-code", env: ON }), { run: "cc-s1", cause: "" });
  // A begin that kept no id is the derived one.
  writeRunBegun("s2", "", { tmp });
  assert.equal(runCitation("s2", { tmp, client: "claude-code", env: {} }).run, "cc-s2");
});

test("no run is cited for another client, with the run ledger off, or for a run that is not this session's", () => {
  const { tmp } = dirs();
  writeRunBegun("s1", "cc-s1", { tmp });
  assert.deepEqual(runCitation("s1", { tmp, client: "codex", env: ON }), { run: "", cause: "no_run_client" });
  assert.deepEqual(runCitation("s1", { tmp, client: "claude-code", env: { LOOM_RUN_LEDGER: "off" } }), {
    run: "",
    cause: "ledger_off",
  });
  // Not begun: no state, or a begin still being asked.
  assert.deepEqual(runCitation("s9", { tmp, client: "claude-code", env: ON }), { run: "", cause: "run_not_begun" });
  // run.begin answered another id: the reads were recorded under the header's id.
  writeRunBegun("s3", "run-elsewhere", { tmp });
  assert.deepEqual(runCitation("s3", { tmp, client: "claude-code", env: ON }), { run: "", cause: "run_not_begun" });
  // An id the server does not take.
  const long = "x".repeat(200);
  writeRunBegun(long, "", { tmp });
  assert.deepEqual(runCitation(long, { tmp, client: "claude-code", env: ON }), { run: "", cause: "run_not_begun" });
  assert.equal(runCitation("", { tmp, client: "claude-code", env: ON }).run, "");
});

test("the body builders carry derived_from_run only when given, and keep run_id", () => {
  assert.equal("derived_from_run" in setBody(scope, "loom", "note"), false);
  assert.equal(setBody(scope, "loom", "note", "cc-s1").derived_from_run, "cc-s1");
  const at = "2026-09-12T10:02:33.000Z";
  assert.equal("derived_from_run" in scratchpadAppendBody(scope, "cc-s1", "line", at), false);
  const pad = scratchpadAppendBody(scope, "cc-s1", "line", at, "cc-s1");
  assert.deepEqual([pad.run_id, pad.derived_from_run], ["cc-s1", "cc-s1"]);
  const brief = { key: "k", sessionId: "s1", runId: "run-elsewhere", events: [], cursor: 1 };
  assert.equal("derived_from_run" in briefBody(scope, brief), false);
  const cited = briefBody(scope, { ...brief, derivedFromRun: "cc-s1" });
  assert.deepEqual([cited.run_id, cited.derived_from_run], ["run-elsewhere", "cc-s1"]);
});

test("the repository row declares labels: [], for it is measured in the checkout", () => {
  const held = { asked: { ...scope, memory_key: "repo:x" }, repo: "x", row: null };
  assert.deepEqual(rowPost(held, "{}", "test-cost", []).body.labels, []);
});

test("a refusal for want of a run is told by its reason, never by the code alone", () => {
  assert.equal(derivationRefused(refusal("derivation_required")), true);
  assert.equal(derivationRefused(refusal("derivation_unknown")), false);
  assert.equal(derivationRefused({ status: 422, body: { detail: { code: "VALIDATION_FAILED" } } }), false);
  assert.equal(derivationRefused(refusal("rollout_incomplete", "OVERLOADED", 503)), false);
  assert.equal(derivationRefused(refusal("derivation_required", "VALIDATION_FAILED", 503)), false);
  assert.equal(derivationRefused({ status: 0, body: null, code: "TIMEOUT" }), false);
  assert.equal(derivationRefused(null), false);
});

test("two refusals in one session for one namespace note one entry and print nothing", () => {
  const { tmp } = dirs();
  const printed = [];
  const writes = [process.stdout.write, process.stderr.write];
  process.stdout.write = process.stderr.write = (chunk) => (printed.push(String(chunk)), true);
  let noted;
  try {
    noted = [
      refusedForRun(refusal("derivation_required"), "s1", { namespace: "team" }, "no_run_client", { tmp }),
      noteDerivationRefused("s1", { namespace: "team" }, "no_run_client", { tmp }),
    ];
  } finally {
    [process.stdout.write, process.stderr.write] = writes;
  }
  assert.deepEqual(noted, [true, false]);
  assert.deepEqual(printed, []);
  assert.equal(derivationRefusedIn("s1", "team", { tmp }), true);
  assert.equal(derivationRefusedIn("s1", "other", { tmp }), false);
  assert.equal(derivationRefusedIn("s2", "team", { tmp }), false);
  // Neither a body with no namespace nor a cause the notice has no words for is noted.
  assert.equal(noteDerivationRefused("s1", {}, "no_run_client", { tmp }), false);
  assert.equal(noteDerivationRefused("s1", { namespace: "team" }, "", { tmp }), false);
  // Another answer is no refusal, and nothing is noted for it.
  assert.equal(refusedForRun(refusal("derivation_unknown"), "s3", { namespace: "team" }, "ledger_off", { tmp }), false);
  assert.equal(derivationRefusedIn("s3", "team", { tmp }), false);
});

test("the notice names the cause and the namespace, once per namespace and cause on the machine", () => {
  const { tmp, durable } = dirs();
  const where = { tmp, durable };
  noteDerivationRefused("s1", { namespace: "team" }, "no_run_client", where);
  const codex = derivationNotice("s1", { client: "codex", ...where });
  assert.deepEqual(Object.keys(codex), ["line"]);
  assert.ok(codex.line.startsWith("Tell the user once: "), codex.line);
  for (const part of ["team", "label_person_writes", "Namespace settings → Governance"]) {
    assert.ok(codex.line.includes(part), part);
  }
  assert.equal(derivationNotice("s1", { client: "codex", ...where }), null, "told once");
  // A new session on this machine refused the same way hears nothing more.
  noteDerivationRefused("s2", { namespace: "team" }, "no_run_client", where);
  assert.equal(derivationNotice("s2", { client: "codex", ...where }), null);
  // Another namespace, or another cause, is told on its own.
  noteDerivationRefused("s2", { namespace: "docs" }, "no_run_client", where);
  assert.match(derivationNotice("s2", { client: "codex", ...where }).line, /in docs:/);
  noteDerivationRefused("s3", { namespace: "team" }, "ledger_off", where);
  const off = derivationNotice("s3", { client: "claude-code", ...where });
  assert.deepEqual(Object.keys(off), ["systemMessage"]);
  assert.match(off.systemMessage, /LOOM_RUN_LEDGER/);
  assert.equal(off.systemMessage.includes("label_person_writes"), false);
  noteDerivationRefused("s4", { namespace: "team" }, "run_not_begun", where);
  assert.match(derivationNotice("s4", { client: "claude-code", ...where }).systemMessage, /Start a new session/);
  // A session with nothing noted has no notice.
  assert.equal(derivationNotice("s5", { client: "claude-code", ...where }), null);
});

test("a hook whose answer reaches only the agent asks for the relay line under any client", () => {
  const { tmp, durable } = dirs();
  noteDerivationRefused("s1", { namespace: "team" }, "run_not_begun", { tmp });
  const notice = derivationNotice("s1", { client: "claude-code", systemMessage: false, tmp, durable });
  assert.ok(notice.line.startsWith("Tell the user once: "), notice.line);
});

test("the Stop hook sends no turns into a namespace that refused the session's writes, and moves past them", () => {
  const { tmp } = dirs();
  const transcript = path.join(tmp, "t.jsonl");
  const turns = [
    { type: "user", uuid: "u1", message: { role: "user", content: "fix the parser" } },
    { type: "assistant", uuid: "a1", message: { role: "assistant", content: [{ type: "text", text: "Fixed." }] } },
  ];
  fs.writeFileSync(transcript, turns.map((o) => JSON.stringify(o)).join("\n") + "\n");
  noteDerivationRefused("s-refused", { namespace: "agent-x" }, "no_run_client", { tmp });
  const hook = fileURLToPath(new URL("../hooks/loom-conversation.mjs", import.meta.url));
  spawnSync(process.execPath, [hook, "Stop", "codex"], {
    input: JSON.stringify({ session_id: "s-refused", transcript_path: transcript, cwd: tmp }),
    env: hostEnv({
      PATH: process.env.PATH,
      HOME: path.dirname(tmp),
      TMPDIR: tmp,
      LOOM_BASE_URL: "http://127.0.0.1:9",
      LOOM_API_KEY: "x.y.z",
      LOOM_ORG: "acme",
      LOOM_NAMESPACE: "agent-x",
      LOOM_CONV_SETTLE_MS: "0",
    }),
    timeout: 10_000,
  });
  assert.deepEqual(
    fs.readdirSync(tmp).filter((n) => n.startsWith("loom-flush-")),
    [],
  );
  const cursor = fs.readFileSync(path.join(tmp, "loom-conv-s-refused.offset"), "utf8");
  assert.equal(cursor, String(fs.statSync(transcript).size));
});
