// The host's hook payload: read from stdin, normalized to Claude Code's field
// names, and the tool name and command text every client's shell call folds
// onto. No I/O but stdin and no import beyond `node:path`: the launcher
// (hooks/loom-record.mjs) reads a payload with this file alone, and
// lib/loom-client.mjs exports it to every other script.

import { basename } from "node:path";

// --- the host payload ------------------------------------------------------
// Claude Code's field names are canonical. Other clients spell a few of them
// differently (hooks.generic.json promises the scripts accept these), and a
// malformed client may send a number or an object where a string belongs.
// normalizePayload folds both onto the canonical names once, at the boundary.
const PAYLOAD_STRINGS = {
  hook_event_name: ["hook_event_name"],
  session_id: ["session_id", "sessionId"],
  transcript_path: ["transcript_path", "transcriptPath"],
  cwd: ["cwd"],
  prompt: ["prompt", "user_prompt"],
  tool_name: ["tool_name", "toolName", "tool"],
  last_assistant_message: ["last_assistant_message"],
  reason: ["reason"],
};
const PAYLOAD_VALUES = {
  tool_input: ["tool_input", "toolInput", "input"],
  tool_response: ["tool_response", "tool_result", "output"],
};

/** `raw` with every canonical string field a string (or absent) and the
 *  tool input/response under their canonical names. */
export function normalizePayload(raw) {
  const p = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  const out = { ...p };
  for (const [key, names] of Object.entries(PAYLOAD_STRINGS)) {
    let v;
    for (const n of names) {
      const x = p[n];
      if (typeof x === "string" && x) v = x;
      else if (typeof x === "number" && Number.isFinite(x)) v = String(x);
      if (v !== undefined) break;
    }
    if (v === undefined) delete out[key];
    else out[key] = v;
  }
  for (const [key, names] of Object.entries(PAYLOAD_VALUES)) {
    const n = names.find((k) => p[k] !== undefined && p[k] !== null);
    if (n !== undefined) out[key] = p[n];
  }
  return out;
}

const MAX_STDIN_CHARS = 32 * 1024 * 1024;

/** Stdin read to its end: "" when it is empty, cannot be read or holds more
 *  than MAX_STDIN_CHARS (an oversized payload is dropped, not parsed). Gives
 *  up waiting after a second with what arrived, so a host that never closes
 *  stdin cannot hold a hook open. */
export function readStdinText() {
  return new Promise((resolve) => {
    let raw = "";
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      resolve(raw);
    };
    try {
      process.stdin.setEncoding("utf8");
      process.stdin.on("data", (c) => {
        raw += c;
        if (raw.length > MAX_STDIN_CHARS) {
          raw = "";
          done();
          process.stdin.destroy();
        }
      });
      process.stdin.on("end", done);
      process.stdin.on("error", done);
    } catch {
      done();
    }
    setTimeout(done, 1000).unref();
  });
}

/** The host's hook payload in `raw` (JSON text), normalized: a plain object,
 *  {} for empty text, malformed JSON and any non-object value. */
export function parsePayload(raw) {
  try {
    return normalizePayload(raw.trim() ? JSON.parse(raw) : {});
  } catch {
    return {};
  }
}

// --- tool-name and tool-input shapes across clients --------------------------
// Claude Code names its tools Read / Grep / Bash / Edit / Write and gives a
// string `command`. Codex runs everything through a shell tool whose input
// may be an argv array (`["bash", "-lc", "cat x"]`) and edits files through
// `apply_patch`, whose input is the patch text. These helpers give the
// heuristics one shape to reason about.
const _SHELL_TOOLS = new Set(["shell", "exec_command", "local_shell", "container.exec", "shell_command"]);

/** A client's shell tool name folded onto "Bash"; other names pass through. */
export function normalizeToolName(name) {
  const n = String(name || "").trim();
  return _SHELL_TOOLS.has(n) ? "Bash" : n;
}

/** The shell command text of a tool input: a string as is; an argv array
 *  joined, with a leading `sh -c` / `bash -lc` wrapper stripped so the
 *  heuristics see the command the agent meant. "" when there is none. */
export function commandText(toolInput) {
  const ti = toolInput && typeof toolInput === "object" ? toolInput : {};
  const c = ti.command !== undefined ? ti.command : ti.cmd;
  if (typeof c === "string") return c;
  if (!Array.isArray(c)) return "";
  const parts = c.map((x) => String(x));
  if (parts.length >= 3 && /^(ba|z|da|)sh$/.test(basename(parts[0])) && /^-l?c$/.test(parts[1])) {
    return parts.slice(2).join(" ");
  }
  return parts.join(" ");
}
