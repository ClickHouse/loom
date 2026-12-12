// Helpers for the adapter tests: payload fixtures in each client's documented
// shape, and the code hook's entry run as its client starts it, either from
// the plugin or from a temp copy with some of its modules replaced (a crash or
// a stall injected).
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { hostEnv } from "./host-env.mjs";

export const PLUGIN = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const FIXTURES = path.join(PLUGIN, "tests", "fixtures", "hook-payloads");

/** The fixture `name` of `client`, its `{cwd}` placeholders set to `cwd`. */
export function payload(client, name, cwd) {
  const text = fs.readFileSync(path.join(FIXTURES, client, `${name}.json`), "utf8");
  return JSON.parse(text.replaceAll("{cwd}", cwd.replace(/\\/g, "/")));
}

/** A temp copy of the plugin's entry and library, with each file `replaced`
 *  names (relative to the plugin, as `lib/code-policy.mjs`) holding the text
 *  given. Returns the copy's entry path; `cleanup` removes the copy. */
export function pluginCopy(replaced = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-"));
  fs.mkdirSync(path.join(root, "hooks"));
  fs.copyFileSync(path.join(PLUGIN, "hooks", "loom-code-shunt.mjs"), path.join(root, "hooks", "loom-code-shunt.mjs"));
  fs.cpSync(path.join(PLUGIN, "lib"), path.join(root, "lib"), { recursive: true });
  for (const [rel, text] of Object.entries(replaced)) fs.writeFileSync(path.join(root, rel), text);
  return {
    entry: path.join(root, "hooks", "loom-code-shunt.mjs"),
    cleanup: () => fs.rmSync(root, { recursive: true }),
  };
}

/** A policy that answers every call at once with a refusal naming it. */
export const DENYING_POLICY =
  "export async function judge(call) {\n" +
  "  return { action: 'deny', text: `judged ${call.client} ${call.kind}`, events: [], scope: {} };\n" +
  "}\n";

/** A module that never finishes: it keeps the process alive and never settles. */
export const STALLING_MODULE =
  "setInterval(() => {}, 1000);\n" + "export async function judge() {\n" + "  await new Promise(() => {});\n" + "}\n";

/** Run `entry` with `args` after the script, `input` (an object, sent as
 *  JSON, or text) on stdin. Resolves to {status, stdout, stderr, ms}.
 *  `closeStdout` closes the hook's stdout before it can write. */
export function runEntry(entry, args, input, { env = {}, closeStdout = false } = {}) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-home-"));
  const started = Date.now();
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [entry, ...args], {
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: home,
        TMPDIR: home,
        LOOM_BASE_URL: "http://127.0.0.1:9",
        LOOM_API_KEY: "t",
        LOOM_SHUNT_REPORT: "off",
        ...env,
      }),
      stdio: ["pipe", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    if (closeStdout) child.stdout.destroy();
    else child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (status) => {
      fs.rmSync(home, { recursive: true, force: true });
      resolve({ status, stdout, stderr, ms: Date.now() - started });
    });
    child.stdin.on("error", () => {});
    child.stdin.end(typeof input === "string" ? input : JSON.stringify(input));
  });
}
