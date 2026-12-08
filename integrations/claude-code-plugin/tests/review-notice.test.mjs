import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { REVIEW_NOTICE_INTERVAL_MS, reviewNotice } from "../lib/review-notice.mjs";

const HOOK = fileURLToPath(new URL("../hooks/loom-review-notice.mjs", import.meta.url));
const ROOT = fileURLToPath(new URL("../../../", import.meta.url));

test("reviewNotice is silent for empty, invalid, or unscoped results", () => {
  const base = { serverUrl: "https://loom.example", namespace: "team" };
  assert.equal(reviewNotice({ ...base, count: 0 }), null);
  assert.equal(reviewNotice({ ...base, count: "not a count" }), null);
  assert.equal(reviewNotice({ serverUrl: base.serverUrl, count: 2 }), null);
});

test("reviewNotice links to the namespace queue and calls the number conflicted rows", () => {
  const result = reviewNotice({
    count: 8,
    serverUrl: "https://loom.example/base/",
    namespace: "team space",
    now: 10_000,
  });
  assert.equal(
    result.message,
    "Loom memory review needed: 8 conflicted rows need attention. Review the namespace queue: https://loom.example/admin/review_queue?namespace=team+space",
  );
  assert.deepEqual(result.state, { count: 8, notified_at: 10_000 });
});

test("reviewNotice throttles an unchanged backlog and reports changed or stale counts", () => {
  const base = {
    count: 4,
    serverUrl: "https://loom.example",
    namespace: "team",
    previous: { count: 4, notified_at: 50_000 },
  };
  assert.equal(reviewNotice({ ...base, now: 50_001 }), null);
  assert.notEqual(reviewNotice({ ...base, count: 5, now: 50_001 }), null);
  assert.notEqual(reviewNotice({ ...base, now: 50_000 + REVIEW_NOTICE_INTERVAL_MS }), null);
});

test("SessionStart sends a scoped count and emits a throttled user-visible systemMessage", async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "loom-review-notice-"));
  let count = 3;
  let requests = 0;
  const server = http.createServer((req, res) => {
    requests += 1;
    let body = "";
    req.on("data", (part) => (body += part));
    req.on("end", () => {
      assert.equal(req.url, "/v1/conflicts.list");
      assert.equal(req.headers.authorization, `Bearer ${token}`);
      assert.deepEqual(JSON.parse(body), {
        org: "acme",
        namespace: "team",
        count_only: true,
      });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ total: count }));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  const token = `x.${Buffer.from(JSON.stringify({ org: "acme", namespaces: ["team"] })).toString("base64url")}.x`;
  const env = {
    ...process.env,
    HOME: home,
    USERPROFILE: home,
    TMPDIR: home,
    LOOM_API_KEY: token,
    LOOM_BASE_URL: baseUrl,
    LOOM_ORG: "acme",
    LOOM_NAMESPACE: "team",
    LOOM_HOOK_TIMEOUT_MS: "1500",
  };
  const invoke = () =>
    new Promise((resolve, reject) => {
      const child = spawn(process.execPath, [HOOK, "SessionStart"], { env, stdio: ["pipe", "pipe", "pipe"] });
      let stdout = "";
      let stderr = "";
      child.stdout.setEncoding("utf8").on("data", (part) => (stdout += part));
      child.stderr.setEncoding("utf8").on("data", (part) => (stderr += part));
      child.on("error", reject);
      child.on("close", (code) => (code === 0 ? resolve({ stdout, stderr }) : reject(new Error(stderr))));
      child.stdin.end(JSON.stringify({ cwd: ROOT }));
    });
  try {
    const first = await invoke();
    const output = JSON.parse(first.stdout);
    assert.match(output.systemMessage, /3 conflicted rows/);
    assert.match(output.systemMessage, /\/admin\/review_queue\?namespace=team/);
    assert.equal(output.hookSpecificOutput, undefined);

    const repeated = await invoke();
    assert.equal(repeated.stdout, "");
    count = 0;
    const cleared = await invoke();
    assert.equal(cleared.stdout, "");
    count = 3;
    const returned = await invoke();
    assert.match(JSON.parse(returned.stdout).systemMessage, /3 conflicted rows/);
    count = 4;
    const changed = await invoke();
    assert.match(JSON.parse(changed.stdout).systemMessage, /4 conflicted rows/);
    assert.equal(requests, 5);
  } finally {
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(home, { recursive: true, force: true });
  }
});
