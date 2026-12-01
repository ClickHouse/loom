// SessionStart knows the checkout; headersHelper runs in the plugin directory.
// Match their common process ancestor by PID and creation time, never shell text.
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { readJsonFile, removeFile, tmpStatePath, touchPrivateFile, writeJsonFile } from "./tmp-state.mjs";

const CHECK_AFTER_MS = 12 * 60 * 60 * 1000;

const SHELLS = new Set(["sh", "dash", "bash", "zsh", "busybox", "cmd.exe", "powershell.exe", "pwsh.exe", "pwsh"]);
const MAX_ANCESTORS = 3;
const LOOKUP_MS = 1500;

/** One bounded OS query. An unavailable identity supplies no implicit scope. */
export function processIdentity(
  pid,
  { platform = process.platform, run = execFileSync, read = fs.readFileSync, env = process.env } = {},
) {
  if (!Number.isSafeInteger(pid) || pid < 2) return null;
  try {
    if (platform === "linux") {
      const stat = read(`/proc/${pid}/stat`, "utf8");
      const fields = stat
        .slice(stat.lastIndexOf(") ") + 2)
        .trim()
        .split(/\s+/);
      const boot = read("/proc/sys/kernel/random/boot_id", "utf8").trim();
      if (!/^\d+$/.test(fields[1] || "") || !/^\d+$/.test(fields[19] || "") || !boot) return null;
      return {
        pid,
        parent: Number(fields[1]),
        born: `${boot}:${fields[19]}`,
        name: stat.slice(stat.indexOf("(") + 1, stat.lastIndexOf(") ")),
      };
    }
    const opts = {
      encoding: "utf8",
      timeout: 1000,
      windowsHide: true,
      maxBuffer: 16384,
      env: { ...env, LC_ALL: "C", TZ: "UTC" },
    };
    if (platform === "darwin") {
      const output = run("ps", ["-p", String(pid), "-o", "ppid=", "-o", "lstart=", "-o", "ucomm="], opts).trim();
      const match = /^(\d+)\s+(\w{3}\s+\w{3}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+(\S+)$/.exec(output);
      return match ? { pid, parent: Number(match[1]), born: match[2], name: match[3] } : null;
    }
    if (platform === "win32") {
      if (pid > 4294967295) return null;
      const root = env.SystemRoot;
      if (typeof root !== "string" || !/^[A-Za-z]:[\\/]/.test(root)) return null;
      const host = path.win32.join(root, "System32", "cscript.exe");
      const helper = fileURLToPath(new URL("../assets/mcp-project-win32.js", import.meta.url));
      const output = run(host, ["//nologo", "//E:JScript", "//B", helper, String(pid)], opts);
      const match = /^((?:[A-Za-z0-9_.!~*'()-]|%[0-9A-F]{2})+)\t(0|[1-9][0-9]{0,9})\t([1-9][0-9]{0,19})\r?\n?$/.exec(
        output,
      );
      if (!match || match[0] !== output) return null;
      const parent = Number(match[2]);
      if (!Number.isSafeInteger(parent) || parent > 4294967295) return null;
      const name = decodeURIComponent(match[1]);
      return name ? { pid, parent, born: match[3], name } : null;
    }
  } catch {
    // Missing OS tooling or an exited process must not select another session.
  }
  return null;
}

/** Whether the OS answers that `pid` runs no process: Linux has no /proc
 *  entry, macOS `ps` exits 1 with no output, the Windows helper exits 2. A
 *  query that fails any other way (a timeout, missing tooling) is no answer. */
export function processGone(
  pid,
  { platform = process.platform, run = execFileSync, exists = fs.existsSync, env = process.env } = {},
) {
  if (!Number.isSafeInteger(pid) || pid < 2) return false;
  if (platform === "linux") return !exists(`/proc/${pid}`);
  const opts = { encoding: "utf8", timeout: 1000, windowsHide: true, maxBuffer: 16384, env: { ...env, LC_ALL: "C" } };
  try {
    if (platform === "darwin") run("ps", ["-p", String(pid), "-o", "pid="], opts);
    else if (platform === "win32") {
      const root = env.SystemRoot;
      if (typeof root !== "string" || !/^[A-Za-z]:[\\/]/.test(root)) return false;
      const helper = fileURLToPath(new URL("../assets/mcp-project-win32.js", import.meta.url));
      run(
        path.win32.join(root, "System32", "cscript.exe"),
        ["//nologo", "//E:JScript", "//B", helper, String(pid)],
        opts,
      );
    }
    return false;
  } catch (error) {
    if (platform === "darwin") return error?.status === 1 && !String(error.stdout || "").trim();
    return platform === "win32" && error?.status === 2;
  }
}

function contextPath(identity, tmp) {
  const owner = typeof process.getuid === "function" ? process.getuid() : os.homedir();
  return tmpStatePath("mcp-project", `${owner}|${identity.pid}|${identity.born}`, { tmp });
}

export function projectReceiptKey(project, endpoint) {
  if (!project?.identity || !project.session || !endpoint) return null;
  return JSON.stringify([project.identity.pid, project.identity.born, project.session, endpoint]);
}

/** Remove the context files whose client has exited. The stale-state sweep
 *  leaves these alone: a session can keep one MCP connection, and so never
 *  rerun its headers helper, for longer than the sweep's age. A file costs a
 *  process query only once it is older than CHECK_AFTER_MS, and a live one's
 *  time is then refreshed, so each is queried at most twice a day; one call
 *  queries at most `limit` files and leaves the rest to the next. */
export function removeExitedProjects({
  tmp = os.tmpdir(),
  identity = processIdentity,
  gone = processGone,
  now = Date.now(),
  limit = 3,
} = {}) {
  let names = [];
  try {
    names = fs.readdirSync(tmp);
  } catch {
    return;
  }
  for (const name of names) {
    if (!/^loom-mcp-project-[0-9a-f]{12}\.json$/.test(name)) continue;
    const file = path.join(tmp, name);
    try {
      const st = fs.lstatSync(file);
      if (typeof process.getuid === "function" && st.uid !== process.getuid()) continue;
      if (now - st.mtimeMs < CHECK_AFTER_MS) continue;
    } catch {
      continue;
    }
    if (limit-- <= 0) return;
    const client = readJsonFile(file, null)?.identity;
    if (!Number.isSafeInteger(client?.pid) || !client.born) {
      removeFile(file);
      continue;
    }
    const answer = identity(client.pid);
    if (answer?.born === client.born) touchPrivateFile(file);
    // A process that answers with another creation marker reused the PID, and
    // `processGone` is the OS saying none runs. A query that fails otherwise (a
    // `ps` or WMI timeout) leaves the file for the next start.
    else if (answer || gone(client.pid)) removeFile(file);
  }
}

/** The hook is a direct child of the client. Written before any network work. */
export function publishProject(payload, { pid = process.ppid, identity = processIdentity, tmp } = {}) {
  const parent = identity(pid);
  if (!parent?.born || !path.isAbsolute(String(payload.cwd || "")) || !payload.session_id) return null;
  const project = { identity: parent, cwd: payload.cwd, session: payload.session_id };
  return writeJsonFile(contextPath(parent, tmp), project) ? project : null;
}

/** A helper may sit below a shell. Only the nearest client above known shells can match.
 *  Lookup misses keep the existing behavior: no implicit checkout scope. A match
 *  refreshes the file's time, which puts off `removeExitedProjects`' check of
 *  its client. */
export async function sessionProject({ pid = process.ppid, identity = processIdentity, tmp, waitMs = LOOKUP_MS } = {}) {
  const deadline = Date.now() + waitMs;
  let client = null;
  for (let n = 0; n < MAX_ANCESTORS && pid > 1; n++) {
    const current = identity(pid);
    if (!current?.born || !Number.isSafeInteger(current.parent) || current.parent === current.pid) break;
    if (!SHELLS.has(String(current.name || "").toLowerCase())) {
      client = current;
      break;
    }
    pid = current.parent;
    if (waitMs > 0 && Date.now() >= deadline) break;
  }
  if (!client) return null;
  const file = contextPath(client, tmp);
  do {
    const context = readJsonFile(file, null);
    if (
      context?.identity?.born === client.born &&
      context.identity.pid === client.pid &&
      path.isAbsolute(String(context.cwd || "")) &&
      context.session
    ) {
      touchPrivateFile(file);
      return context;
    }
    if (Date.now() >= deadline) return null;
    await new Promise((resolve) => setTimeout(resolve, Math.min(25, deadline - Date.now())));
  } while (true);
}
