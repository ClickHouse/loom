import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { hostEnv } from "./host-env.mjs";

const client = new URL("../lib/loom-client.mjs", import.meta.url).href;

async function exercise({ detached, explicit, replyAfter, read = false, readReplyAfter, exitMs } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-write-timeout-"));
  const sockets = new Set();
  const timers = new Set();
  let writeArrived;
  let writeClosed;
  const server = http.createServer((req, res) => {
    if (req.url === "/v1/write") {
      writeArrived = Date.now();
      res.on("close", () => {
        writeClosed = Date.now();
      });
      if (replyAfter !== undefined) {
        const timer = setTimeout(() => {
          timers.delete(timer);
          res.end("{}");
        }, replyAfter);
        timers.add(timer);
      }
    }
    // A read answered after its own bound: a read given the write's longer bound would
    // see this answer instead of the timeout's status 0.
    if (req.url === "/v1/read" && readReplyAfter !== undefined) {
      const timer = setTimeout(() => {
        timers.delete(timer);
        res.end("{}");
      }, readReplyAfter);
      timers.add(timer);
    }
  });
  server.on("connection", (socket) => {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const url = `http://127.0.0.1:${server.address().port}`;
  const hook = path.join(dir, "hook.mjs");
  const driver = path.join(dir, "driver.mjs");
  fs.writeFileSync(
    hook,
    `import { runHookMain, postFireAndForget, postBoundedResult } from ${JSON.stringify(client)};
    runHookMain(async () => {
      postFireAndForget("write", {}, { token: "test", serverUrl: ${JSON.stringify(url)}, timeoutMs: ${JSON.stringify(explicit)} });
      ${read ? `const r = await postBoundedResult("read", {}, { token: "test", serverUrl: ${JSON.stringify(url)} }); console.log(r.status);` : ""}
    });\n`,
  );
  fs.writeFileSync(
    driver,
    `import { runHooksTogether } from ${JSON.stringify(client)};
    await runHooksTogether("{}", [${JSON.stringify(pathToFileURL(hook).href)}], undefined, undefined, { detached: ${!!detached} });\n`,
  );
  const started = Date.now();
  try {
    const child = spawn(process.execPath, [driver], {
      timeout: 22000,
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: dir,
        TMPDIR: dir,
        LOOM_HOOK_TIMEOUT_MS: "250",
        ...(exitMs ? { LOOM_HOOK_EXIT_MS: String(exitMs) } : {}),
      }),
    });
    let out = "";
    let err = "";
    child.stdout.on("data", (data) => {
      out += data;
    });
    child.stderr.on("data", (data) => {
      err += data;
    });
    const code = await new Promise((resolve, reject) => {
      child.on("error", reject);
      child.on("close", resolve);
    });
    const elapsed = Date.now() - started;
    // The server can observe the socket closing after the child has exited.
    const closeDeadline = Date.now() + 1000;
    while (!writeClosed && Date.now() < closeDeadline) await new Promise((resolve) => setTimeout(resolve, 10));
    // How long the write was held open, from its arrival: process start does not count.
    const writeHeld = writeArrived && writeClosed ? writeClosed - writeArrived : undefined;
    return { code, out, err, elapsed, writeHeld };
  } finally {
    for (const timer of timers) clearTimeout(timer);
    for (const socket of sockets) socket.destroy();
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("detached writes outlive the read timeout without extending reads", async () => {
  const result = await exercise({ detached: true, read: true, replyAfter: 1000, readReplyAfter: 1000 });
  assert.equal(result.code, 0);
  assert.equal(result.out.trim(), "0", "the read kept its 250 ms bound and did not wait for the answer");
  assert.equal(result.err, "");
  assert.ok(result.writeHeld >= 900, JSON.stringify(result));
});

test("foreground writes and a positive exit grace stay short", async () => {
  for (const options of [{ detached: false }, { detached: false, explicit: 2000 }, { detached: true, exitMs: 250 }]) {
    const result = await exercise(options);
    assert.equal(result.code, 0);
    assert.ok(result.elapsed < 2000, JSON.stringify(result));
    // Cut by the 250 ms request bound or exit grace, long before the 15 s allowance.
    assert.ok(result.writeHeld !== undefined && result.writeHeld < 1500, JSON.stringify(result));
  }
});

test("a caller's tighter bound does not cut a detached write", async () => {
  // The usage and working-memory scripts cap a write at 1500 ms for a host's sake; the
  // detached recorder they run in at Stop has no host waiting.
  for (const explicit of [250, 1500]) {
    const result = await exercise({ detached: true, explicit, replyAfter: 2000 });
    assert.equal(result.code, 0);
    assert.ok(result.writeHeld >= 1900, `${explicit}: ${JSON.stringify(result)}`);
  }
});

test("a LOOM_HOOK_EXIT_MS that is not a positive number leaves detached writes their allowance", async () => {
  // An ignored value leaves an exit grace of at most 3 s; a write answered at 3.5 s
  // survives only on the detached allowance.
  for (const exitMs of ["abc", "0"]) {
    const result = await exercise({ detached: true, exitMs, replyAfter: 3500 });
    assert.equal(result.code, 0);
    assert.ok(result.writeHeld >= 3400, `${exitMs}: ${JSON.stringify(result)}`);
  }
});

test("a hung detached write exits within its 15 second allowance", async () => {
  const result = await exercise({ detached: true });
  assert.equal(result.code, 0);
  assert.ok(result.elapsed >= 14000 && result.elapsed < 19000, JSON.stringify(result));
});
