// One session's hooks, started the way the client starts them: every hook that the plugin's
// own hooks/hooks.json wires for an event, as a process with the payload on stdin. A test
// over it fails when a shipped hook, or its wiring, breaks. The session has a home and a
// temp directory of its own, and none of the developer's own LOOM_* settings.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { repoIdentity } from "../lib/loom-client.mjs";
import { hostEnv } from "./host-env.mjs";
import { runHook, settled, wired } from "./mode-session.mjs";
import { switchesShown } from "./shown-notices.mjs";

/** The events whose hooks may print plain text as the context; the others answer in JSON. */
const PLAIN_TEXT = new Set(["SessionStart", "UserPromptSubmit"]);

/** The context a hook that ended adds to the session at `event`, "" for none. Throws for an
 *  answer the client would drop: a failed exit, broken JSON, plain text at another event. */
function contextOf(event, { script, code, stdout, stderr }) {
  const refuse = (what) => {
    throw new Error(`${script} ${event}: ${what} ${stderr}`.trim());
  };
  if (code !== 0) refuse(`exit ${code}`);
  const text = stdout.trim();
  if (!text.startsWith("{")) return text && !PLAIN_TEXT.has(event) ? refuse(`plain text: ${text}`) : text;
  try {
    return JSON.parse(text).hookSpecificOutput?.additionalContext ?? "";
  } catch {
    return refuse(`broken JSON: ${text}`);
  }
}

/** What `run` resolves to, once `clean` has run after it. When both fail, the fault is `run`'s,
 *  where a `finally` would throw `clean`'s. */
export async function cleanedUp(run, clean) {
  const [ran] = await Promise.allSettled([run()]);
  const [cleaned] = await Promise.allSettled([clean()]);
  for (const { status, reason } of [ran, cleaned]) if (status === "rejected") throw reason;
  return ran.value;
}

/** The directory of a plugin whose hooks at each event of `hooks` run the given scripts, until
 *  the test ends. */
export function scriptedPlugin(t, hooks) {
  const plugin = fs.mkdtempSync(path.join(os.tmpdir(), "loom-hook-session-"));
  t.after(() => fs.rmSync(plugin, { recursive: true, force: true }));
  fs.mkdirSync(path.join(plugin, "hooks"));
  const wired = {};
  for (const [event, scripts] of Object.entries(hooks)) {
    const names = scripts.map((code, i) => {
      const name = `${event}-${i}.mjs`;
      fs.writeFileSync(path.join(plugin, "hooks", name), code);
      return name;
    });
    const args = names.map((name) => [`\${CLAUDE_PLUGIN_ROOT}/hooks/${name}`]);
    wired[event] = [{ hooks: args.map((argv) => ({ type: "command", command: "node", args: argv })) }];
  }
  fs.writeFileSync(path.join(plugin, "hooks", "hooks.json"), JSON.stringify({ hooks: wired }));
  return plugin;
}

/** A session of the plugin in the directory `plugin`, in the checkout `cwd` (a new empty
 *  directory by default). `env` is added to its home, temp directory and PATH, so it names
 *  the server and the token. `requests`: how many requests the server has had. `origin`: the
 *  checkout's remote, for a session that starts: its start then asks the remote nothing and
 *  prints no one-time notice. `transcript` is the file the hooks read as the session's. */
export async function openSession({ plugin, cwd, env = {}, sessionId, origin = "", requests = () => 0 }) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-replay-")));
  const [home, tmp, work] = ["home", "tmp", "work"].map((name) => path.join(dir, name));
  for (const made of [path.join(home, ".loom"), tmp, work]) fs.mkdirSync(made, { recursive: true });
  const transcript = path.join(dir, "session.jsonl");
  fs.writeFileSync(transcript, "");
  if (origin) {
    const offers = { instructions_offer: { [repoIdentity(origin).id]: { off: true } } };
    fs.writeFileSync(path.join(home, ".loom", "config.json"), JSON.stringify(offers), { mode: 0o600 });
    switchesShown(home);
  }
  const manifest = JSON.parse(fs.readFileSync(path.join(plugin, "hooks", "hooks.json"), "utf8"));
  const at = cwd ?? work;
  const hookEnv = hostEnv({ PATH: process.env.PATH, HOME: home, TMPDIR: tmp, ...env });
  const session = {
    home,
    tmp,
    cwd: at,
    transcript,
    /** Run the hooks of `event`, side by side, for the call of `tool` with `input`, or for a
     *  start from the source `tool`: their contexts, in the order hooks.json lists them, and
     *  what each printed. `fields` are the payload's other fields. */
    async fire(event, fields = {}, { tool = "", input } = {}) {
      const call = event === "SessionStart" ? { source: tool } : tool && { tool_name: tool, tool_input: input };
      const ids = { session_id: sessionId, cwd: at, hook_event_name: event, transcript_path: transcript };
      const stdin = JSON.stringify({ ...ids, ...call, ...fields });
      const hooks = wired(manifest, event, tool, input);
      const outputs = await Promise.all(hooks.map((hook) => runHook(hook, plugin, hookEnv, at, stdin)));
      const contexts = outputs.map((output) => contextOf(event, output));
      return { context: contexts.filter(Boolean).join("\n"), outputs };
    },
    /** The detached processes the hooks left are done, and the server hears nothing more. */
    settled: () => settled(tmp, requests),
    // A process that never settled may still be writing.
    close: () =>
      cleanedUp(session.settled, () =>
        fs.promises.rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }),
      ),
  };
  return session;
}
