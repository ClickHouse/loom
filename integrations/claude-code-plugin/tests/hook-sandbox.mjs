import fs from "node:fs";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { cachePathFor } from "../lib/repo-scope.mjs";

// A flusher job, or a payload handed to the recording launcher.
const JOB_RE = /^loom-(?:flush|record-[A-Za-z]+)-\d+-\d+\.json$/;

/** Remove `dir`, which a detached child of a hook may still have as its working
 *  directory: Windows refuses that (EBUSY) until the child exits, so the removal
 *  is tried again for 20 s. Such a child may also write a file while the removal
 *  runs: each try here lists the directory again, where `rmSync` retries only the
 *  last `rmdir` and fails. It never blocks the event loop, where a test's server
 *  answers that child. */
export const removeDir = (dir) =>
  fs.promises.rm(dir, { recursive: true, force: true, maxRetries: 20, retryDelay: 100 });

export async function removeSandbox(box, { timeoutMs = 45000 } = {}) {
  const deadline = performance.now() + timeoutMs;
  // The flusher removes its job only after its last cursor/recording write,
  // and the launcher's copy only when its scripts have returned.
  while (fs.readdirSync(box.tmp).some((name) => JOB_RE.test(name))) {
    if (performance.now() >= deadline) {
      const jobs = fs.readdirSync(box.tmp).filter((name) => JOB_RE.test(name));
      const pending = jobs.slice(0, 8).map((name) => ({
        name,
        bytes: fs.statSync(path.join(box.tmp, name), { throwIfNoEntry: false })?.size ?? null,
      }));
      throw new Error(
        `unfinished detached jobs in hook sandbox: ${JSON.stringify({ count: jobs.length, jobs: pending })}`,
      );
    }
    await delay(10);
  }
  await removeDir(box.dir);
}

/** The variable that gives a hook's processes 20 times their time limits (unhurried.cjs). */
export const UNHURRIED = { NODE_OPTIONS: `--require ${fileURLToPath(new URL("unhurried.cjs", import.meta.url))}` };

/** What a hook that had nothing to add leaves: no output, and no error. */
export const QUIET = { code: 0, stdout: "", stderr: "" };

/** The install's endpoint in memory mode, as the plugin's `server_url` names it. */
export const memoryMode = (server) => ({
  CLAUDE_PLUGIN_OPTION_SERVER_URL: `${server.url}/mcp?toolset=coding&schema_profile=plugin&mode=memory`,
});

/** Have the last lookup of `box`'s checkout, asked of `server` with the
 *  sandbox's token `t`, say no index holds it. */
export function unindexed(box, server) {
  fs.writeFileSync(
    cachePathFor(box.cwd, box.tmp, { serverUrl: server.url, token: "t" }),
    JSON.stringify({ ts: Date.now(), indexed: false }),
  );
}
