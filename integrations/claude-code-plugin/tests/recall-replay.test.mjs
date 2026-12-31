// The shipped recall hooks, replayed over a 20-turn session in every mode (replay/run.mjs):
// one test for each gate of the sessions, and what makes a replay not valid. The labelled
// failed commands are in replay/failures.test.mjs, which one CI job runs.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import http from "node:http";
import { fileURLToPath } from "node:url";
import { scriptedPlugin } from "./hook-session.mjs";
import { FAILURES, SESSION_GATES, replay, replaySessions, sessionNumbers, sessionTable } from "./replay/run.mjs";

// A replay starts a hook process per event. Leave the local server time to answer each one.
const measured = replaySessions({ atOnce: 3 });

for (const [gate, faultsIn] of Object.entries(SESSION_GATES)) {
  test(gate, async () => assert.deepEqual(faultsIn(await measured), []));
}

test("the subagent's gate breaks when nothing was shown", () => {
  const [, faultsIn] = Object.entries(SESSION_GATES).find(([gate]) => gate.startsWith("a subagent has its own list"));
  assert.deepEqual(faultsIn({ resumed: { subagentRecalls: 2, shown: [] } }), ["2 starts asked"]);
});

test("the replay prints what each mode asked and added", async (t) => {
  const printed = sessionTable(sessionNumbers(await measured));
  t.diagnostic(printed);
  assert.match(printed, /^topic, errors on +\d+ +\d+ +\d+ +\d+ +\d+$/m);
});

/** The URL of a server that gives every request to `answer`, until the test ends. */
async function serverOf(t, answer) {
  const server = http.createServer((req, res) => {
    req.resume();
    answer(res);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  return `http://127.0.0.1:${server.address().port}`;
}

test("a recall that the server cuts short, refuses or never answers is no silence of the hook's", async (t) => {
  const { command, output } = FAILURES.find(({ fix }) => fix);
  const script = [{ event: "PostToolUseFailure", tool: "Bash", input: { command }, fields: { error: output } }];
  const answers = [
    [(res) => res.end('{"coverage": {"complete": false, "summary": "Out of time."}}'), /in part: Out of time\.$/],
    [(res) => res.writeHead(503).end('{"error": "busy"}'), /with 503: {"error":"busy"}$/],
    // The launcher can stop waiting for this hook before the hook records its own timeout.
    [() => {}, /(?:too late|loom-error-recall\.mjs: Error: no answer within 2000 ms)$/],
  ];
  for (const [answer, said] of answers) {
    let reached = false;
    const upstream = await serverOf(t, (res) => {
      reached = true;
      answer(res);
    });
    await assert.rejects(replay({ script, env: { LOOM_ERROR_RECALL: "on" }, server: { upstream } }), said);
    assert.ok(reached, "the recall reached the server");
  }
});

test("a recall whose trigger no count holds is no silence of the hook's", async (t) => {
  const ask = (headers) => `await fetch(process.env.LOOM_BASE_URL + "/v1/context.pack", {
    method: "POST", headers: ${JSON.stringify(headers)}, body: '{"query": "x", "namespace": "acme"}' });`;
  const script = [{ event: "Stop", fields: {} }];
  for (const [headers, named] of [
    [{}, "undefined"],
    [{ "x-loom-recall-trigger": "stop" }, "stop"],
  ]) {
    const plugin = scriptedPlugin(t, { Stop: [ask(headers)] });
    await assert.rejects(replay({ script, plugin }), new RegExp(`names the trigger ${named}, which no count holds$`));
  }
});

test("a run that is not valid exits 2 and prints no numbers", async (t) => {
  const claims = Buffer.from(JSON.stringify({ org: "acme" })).toString("base64url");
  const env = { ...process.env, LOOM_API_KEY: `e30.${claims}.sig` };
  const run = fileURLToPath(new URL("./replay/run.mjs", import.meta.url));
  const missing = `${run}.missing`;
  const url = await serverOf(t, (res) => res.end('{"written": []}'));
  const runs = [
    [["--server", `${url}/`, "--seed"], /^not valid: recall-replay-\w+ holds 0 of \d+ notes \(200\)$/m],
    [["--seed"], /^not valid: --seed needs --server <url>$/m],
    [["--server", ""], /^not valid: --server names no URL$/m],
    // No session opens, and the stub of each still closes.
    [[], /^not valid: ENOENT/m, { TMPDIR: missing, TEMP: missing, TMP: missing }],
  ];
  for (const [args, said, more] of runs) {
    const { code, stdout, stderr } = await new Promise((resolve) => {
      execFile(process.execPath, [run, ...args], { env: { ...env, ...more } }, (e, stdout, stderr) =>
        resolve({ code: e?.code, stdout, stderr }),
      );
    });
    assert.deepEqual([code, stdout], [2, ""], args.join(" "));
    assert.match(stderr, said);
  }
});
