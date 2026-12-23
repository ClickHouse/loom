// The shipped recall hooks, replayed over a 20-turn session in every mode and over labelled
// failed commands (replay/run.mjs): one test for each gate of the replay.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import http from "node:http";
import { fileURLToPath } from "node:url";
import { FAILURES, GATES, hasCloseNote, measure, replay, report, table } from "./replay/run.mjs";

const measured = measure();

for (const [gate, faultsIn] of Object.entries(GATES)) {
  test(gate, async () => assert.deepEqual(faultsIn(await measured), []));
}

test("the subagent's gate breaks when nothing was shown", () => {
  const [, faultsIn] = Object.entries(GATES).find(([gate]) => gate.startsWith("a subagent has its own list"));
  assert.deepEqual(faultsIn({ resumed: { subagentRecalls: 2, shown: [] } }), ["2 starts asked"]);
});

test("the replay prints what each mode asked and added, and what the failures brought", async (t) => {
  const printed = table(report(await measured));
  t.diagnostic(printed);
  assert.match(printed, /^topic, errors on +\d+ +\d+ +\d+ +\d+ +\d+$/m);
  assert.match(printed, /^failures with a fix that brought it: +\d+ of \d+ \(/m);
});

test("the labelled failures are of ten classes, and enough of them have a fix, none, or a wrong note close to them", () => {
  const without = FAILURES.filter(({ fix }) => !fix);
  const assertions = FAILURES.filter((row) => row.class === "assertion");
  assert.equal(new Set(FAILURES.map((row) => row.class)).size, 10);
  assert.ok(FAILURES.length - without.length >= 50, "with a fix");
  assert.ok(without.length >= 100, "without one");
  assert.ok(without.filter(hasCloseNote).length >= 40, "with a wrong note close to them");
  assert.ok(assertions.length >= 15 && assertions.every(({ fix }) => !fix), "plain assertion failures");
  for (const { command, note, shown, fix } of FAILURES) {
    assert.ok(shown === Boolean(fix) && (!fix || note), `${command}: a fix has a note, and is what is shown`);
  }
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
    [() => {}, /too late$/],
  ];
  await Promise.all(
    answers.map(async ([answer, said]) => {
      const upstream = await serverOf(t, answer);
      await assert.rejects(replay({ script, env: { LOOM_ERROR_RECALL: "on" }, server: { upstream } }), said);
    }),
  );
});

test("a run that is not valid exits 2 and prints no numbers", async (t) => {
  const claims = Buffer.from(JSON.stringify({ org: "acme" })).toString("base64url");
  const env = { ...process.env, LOOM_API_KEY: `e30.${claims}.sig` };
  const run = fileURLToPath(new URL("./replay/run.mjs", import.meta.url));
  const url = await serverOf(t, (res) => res.end('{"written": []}'));
  const runs = [
    [["--server", `${url}/`, "--seed"], /^not valid: recall-replay-\w+ holds 0 of \d+ notes \(200\)$/m],
    [["--seed"], /^not valid: --seed needs --server <url>$/m],
    [["--server", ""], /^not valid: --server names no URL$/m],
  ];
  for (const [args, said] of runs) {
    const { code, stdout, stderr } = await new Promise((resolve) => {
      execFile(process.execPath, [run, ...args], { env }, (e, stdout, stderr) =>
        resolve({ code: e?.code, stdout, stderr }),
      );
    });
    assert.deepEqual([code, stdout], [2, ""], args.join(" "));
    assert.match(stderr, said);
  }
});
