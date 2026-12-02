#!/usr/bin/env node
// The MCP entry's headers helper. It authenticates from the places the hooks
// do that reach it: LOOM_API_KEY; for an agent (LOOM_CLIENT_ID with a
// workload token) its exchanged token and nothing else; otherwise the file
// LOOM_API_KEY_FILE names, ~/.loom/config.json, then ~/.loom/token. Claude
// Code gives a plugin's helper neither the install option nor LOOM_API_KEY or
// LOOM_API_KEY_FILE, so there the token comes from the last two; the
// SessionStart hook saves it in the config.
//
// It also names the code namespace of the session's checkout. Claude Code
// starts a plugin's helper in the plugin root, so the plugin's entry carries
// the project directory as its URL's fragment (`#${CLAUDE_PROJECT_DIR}`),
// which Claude Code hands the helper in CLAUDE_CODE_MCP_SERVER_URL and never
// sends to the server; no shell reads the path. A fragment that is not an
// absolute path names no checkout (LOOM_CODE_REPO / `code_repo` still name a
// repository). A URL without one (the Codex entry) leaves the directory the
// helper runs in. The resolved repository (the cache the shunt and the
// primer share, else one bounded lookup) becomes `X-Loom-Code-Scope:
// org/namespace`, which the server applies to every loom_code_* call that
// names no namespace. LOOM_MCP_CODE_SCOPE=off disables. An entry in memory
// mode (`?mode=memory` on its URL, which is where the helper can read the
// plugin's `mode` option) names no repository and looks none up.
//
// For Claude Code's plugin entry (its URL names `schema_profile=plugin`) it
// also asks the server to load its tool schemas on demand:
// `X-Loom-Tool-Loading: on-demand`. Nothing asks every session for a Loom call
// (the instruction block names the search for code the agent's own search
// misses and for a task that names no file or symbol, or for one the prompt's
// pointers miss where they are on), and a schema loaded up front is read on
// every request of a session that may never call it; the tools stay listed
// for the client's tool search. The server then loads one schema up front,
// the pre-edit read the block names for two or more definitions, and only
// where this helper also names the checkout's repository: a checkout the
// index does not hold loads none. An entry in memory mode sends no such
// header: its listing holds no code tool and loads none up front.
//
// No token and not an agent → the helper waits for the SessionStart hook,
// which Claude Code runs while it connects the MCP entry and which holds the
// session's token and server, to save that token or the first-session
// credential; only then does it sign up itself, through the same locked
// path, so one account results.
// Sign-up off, refused or unreachable → no bearer: the server then answers 401
// and Claude Code shows the connection as failed, which is the honest state.
// Stdout is exactly one JSON object; nothing else is written.
import { isAbsolute } from "node:path";
import { ensureCredential } from "../lib/first-session.mjs";
import {
  agentMode,
  envNumber,
  envSwitch,
  gitToplevel,
  hookClient,
  loomConfigPath,
  pluginMode,
  readConfigFile,
  resolveServerUrl,
  resolveToken,
} from "../lib/loom-client.mjs";
import { noteHeaderScope, readCache, resolveIndexedRepo, scopeHeader, scopeKey } from "../lib/repo-scope.mjs";

/** Bound for the helper's own lookup when the cache is empty: Claude Code
 *  waits on this process for the headers, so it is shorter than the shunt's.
 *  A miss costs only the header — the primer's scope line and the
 *  next shunt decision still carry the namespace. */
export const HELPER_LOOKUP_MS = 2500;

/** The entry's calls are the agent's own tool calls, with or without a token. */
export const TOOL_CALL_HEADERS = { "X-Loom-Call-Origin": "tool", "X-Loom-Caller-Type": "agent" };

export function headersFor(token, scope = null) {
  const t = String(token || "").trim();
  const out = t ? { Authorization: `Bearer ${t}` } : {};
  return { ...out, ...scopeHeader(scope) };
}

/** The session's project directory: the fragment of the entry's URL as
 *  Claude Code substituted it, else the directory the helper runs in. */
export function projectDir(env = process.env) {
  const url = String(env.CLAUDE_CODE_MCP_SERVER_URL || "");
  const at = url.indexOf("#");
  return at >= 0 ? url.slice(at + 1) : process.cwd();
}

/** The entry's mode: the `mode` of its URL as Claude Code substituted it,
 *  else the hooks' own setting (a URL without one: the Codex entry). */
export function entryMode(env = process.env) {
  const named = String(env.CLAUDE_CODE_MCP_SERVER_URL || "")
    .split("#")[0]
    .match(/[?&]mode=([^&]*)/);
  return pluginMode(named ? { CLAUDE_PLUGIN_OPTION_MODE: named[1] } : env);
}

/** `X-Loom-Tool-Loading: on-demand` for Claude Code's plugin entry, {} for
 *  an entry on another profile (Codex's, a hand-wired one) or in memory mode.
 *  Under it the server loads the pre-edit read alone up front, and only on a
 *  connection that carries the checkout's scope (`checkoutScope`). */
export function loadingHeader(env = process.env) {
  const url = String(env.CLAUDE_CODE_MCP_SERVER_URL || "").split("#")[0];
  const plugin = /[?&]schema_profile=plugin(?:&|$)/.test(url) && entryMode(env) !== "memory";
  return plugin ? { "X-Loom-Tool-Loading": "on-demand" } : {};
}

/** The session's indexed repository for the project directory `dir`: the
 *  shared cache, else one bounded lookup (which also fills the cache, and
 *  which the session's first hook shares when it asks in the same instant).
 *  What it answers is noted for the SessionStart hook, which tells its
 *  session the namespace unless the note says the connection carries it.
 *  Outside a checkout the repository named by LOOM_CODE_REPO / `code_repo`
 *  stands in; null when there is neither, without a token, in memory mode,
 *  or when disabled. */
export async function checkoutScope(dir = process.cwd(), { env = process.env, token = "", post } = {}) {
  if (entryMode(env) === "memory" || !envSwitch("LOOM_MCP_CODE_SCOPE", true, env)) return null;
  // Only an absolute directory: git would read "" or a relative one (an
  // unsubstituted `${CLAUDE_PROJECT_DIR}`) against the helper's own directory.
  const root = isAbsolute(dir) ? gitToplevel(dir) : "";
  const key = scopeKey(root, env);
  if (!key) return null;
  const opts = { env, token, timeoutMs: HELPER_LOOKUP_MS, consumer: "claude-code-mcp-headers" };
  if (post) opts.post = post;
  // The cached answer is the one this server gave this token.
  const entry = token
    ? readCache(key, undefined, undefined, { token }) || (await resolveIndexedRepo(root, opts))
    : null;
  noteHeaderScope(key, entry);
  return entry;
}

/** The token of a first-session sign-up, "" when none happened. */
export async function signedUpToken(opts = {}) {
  const r = await ensureCredential({
    hasToken: false,
    client: hookClient(),
    serverUrl: resolveServerUrl(),
    ...opts,
  });
  return r.status === "created" ? r.token : "";
}

/** Bound for waiting on the token the SessionStart hook saves
 *  (LOOM_MCP_HOOK_WAIT_MS overrides). */
export const HOOK_TOKEN_WAIT_MS = 5000;

/** The token the SessionStart hook saves to ~/.loom/config.json. The helper
 *  may be given neither the install options nor LOOM_API_KEY, so with no
 *  token it waits for the hook instead of signing up beside a token it was
 *  not shown or against a guessed server, and adopts the URL the hook saved
 *  with the token. */
export async function hookToken({
  env = process.env,
  waitMs = envNumber("LOOM_MCP_HOOK_WAIT_MS", HOOK_TOKEN_WAIT_MS, { min: 0 }),
  pollMs = 200,
  read = () => readConfigFile(loomConfigPath(env)),
} = {}) {
  if (agentMode(env)) return ""; // an agent never takes the person's saved token
  const deadline = Date.now() + waitMs;
  for (;;) {
    const cfg = read();
    const token = String(cfg.token || "").trim();
    if (token) {
      if (cfg.url && !env.LOOM_BASE_URL) env.LOOM_BASE_URL = String(cfg.url);
      return token;
    }
    if (Date.now() >= deadline) return "";
    await new Promise((r) => setTimeout(r, pollMs));
  }
}

async function main() {
  let token = "";
  let out = {};
  try {
    token = resolveToken() || (await hookToken()) || (await signedUpToken());
    out = headersFor(token, await checkoutScope(projectDir(), { token }));
  } catch {
    out = headersFor(token);
  }
  process.stdout.write(JSON.stringify({ ...out, ...loadingHeader(), ...TOOL_CALL_HEADERS }) + "\n");
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") main();
