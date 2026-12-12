// Whether Codex runs the plugin's hooks. Codex runs a plugin hook only once
// the person trusts it (`/hooks`), and a plugin update may need that again;
// an untrusted prompt hook means a `loom:` switch is never applied. Each
// Codex hook touches one marker file per script and event
// (lib/durable-state.mjs, kind `hooks`), and the status check compares the
// markers of the scripts one event starts together: one that has not run
// since its neighbours did is not trusted. A script wired at two events has
// a marker for each, so a session that has not ended yet warns of nothing.

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { durablePath } from "./durable-state.mjs";
import { touchPrivateFile, writePrivateFile } from "./tmp-state.mjs";

const TOUCH_EVERY_MS = 10 * 60 * 1000;
const RECENT_MS = 7 * 24 * 3600 * 1000;
const SKEW_MS = 60 * 60 * 1000;
const CODEX_SCRIPT_RE = /hooks\/([\w-]+\.mjs)" (\w+) codex/;

const markerPath = (script, event, env) => durablePath("hooks", `codex-${script}-${event}`, { env });

/** Mark that Codex ran `script` (a file name: loom-run.mjs) for `event`, at
 *  most once every ten minutes; nothing for another client. */
export function noteHookRan(script, event, client, { env = process.env, now = Date.now() } = {}) {
  if (client !== "codex" || !script || !event) return;
  const file = markerPath(script, event, env);
  try {
    if (now - fs.statSync(file).mtimeMs <= TOUCH_EVERY_MS) return;
    touchPrivateFile(file);
  } catch {
    try {
      fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
      writePrivateFile(file, "");
    } catch {
      /* no marker: the status check cannot tell, and says nothing wrong */
    }
  }
}

const ranAt = (script, event, env) => {
  try {
    return fs.statSync(markerPath(script, event, env)).mtimeMs;
  } catch {
    return null;
  }
};

/**
 * The status check's `hooks` row under Codex, from its hooks.json (`wiring`):
 * WARN naming the scripts that have not run since the others of their event
 * did, or that no Loom hook ran at all; PASS when every one has; null when
 * the markers are too old to tell or this is not Codex.
 */
export function untrustedHooks({
  client,
  wiring,
  env = process.env,
  now = Date.now(),
  codexRoot = fs.existsSync(fileURLToPath(new URL("../.codex-plugin/plugin.json", import.meta.url))),
} = {}) {
  if (client !== "codex" || !wiring?.hooks) return null;
  const late = new Set();
  let any = false;
  let recent = false;
  for (const [event, groups] of Object.entries(wiring.hooks)) {
    const scripts = groups
      .filter((g) => !g.matcher || g.matcher === "*")
      .flatMap((g) => g.hooks || [])
      .map((h) => CODEX_SCRIPT_RE.exec(String(h.command || ""))?.[1])
      .filter(Boolean);
    const times = scripts.map((s) => ranAt(s, event, env));
    const newest = Math.max(...times.filter((t) => t !== null));
    if (!Number.isFinite(newest)) continue;
    any = true;
    if (now - newest > RECENT_MS) continue;
    recent = true;
    scripts.forEach((s, i) => {
      if (times[i] === null || times[i] < newest - SKEW_MS) late.add(s.replace(/\.mjs$/, ""));
    });
  }
  if (!any) {
    return codexRoot
      ? { grade: "WARN", detail: "no Loom hook has run under Codex on this machine; trust them in /hooks" }
      : null;
  }
  if (late.size) {
    const names = [...late].sort();
    return {
      grade: "WARN",
      detail: `Codex has not run ${names.length} Loom hook(s) here: ${names.join(", ")}. Trust them in /hooks; until then a loom: switch may not take effect.`,
    };
  }
  return recent ? { grade: "PASS", detail: "every wired Loom hook has run recently" } : null;
}
