#!/usr/bin/env node
// The MCP entry's headers helper. It authenticates from the places the hooks
// do that reach it: LOOM_API_KEY; for an agent (LOOM_CLIENT_ID with a
// workload token) its exchanged token and nothing else; otherwise the file
// LOOM_API_KEY_FILE names, ~/.loom/config.json, then ~/.loom/token. Claude
// Code gives a plugin's helper neither the install option nor LOOM_API_KEY or
// LOOM_API_KEY_FILE, so there the token comes from the last two; the
// SessionStart hook saves it in the config.
//
// It also names the code namespace of the session's checkout. SessionStart
// publishes its structured cwd in private state; the helper finds only the
// state of its own live client ancestor. A bounded lookup miss leaves the
// connection without an implicit checkout scope, as an unindexed checkout does.
// Claude Code may continue connecting when a headers helper fails.
//
// For Claude Code's endpoint on the plugin profile (`schema_profile=plugin`) it
// also asks the server to load its tool schemas on demand:
// `X-Loom-Tool-Loading: on-demand`. Nothing asks every session for a Loom call
// (the instruction block names the search for code the agent's own search
// misses and for a task that names no file or symbol, or for one the prompt's
// pointers miss where they are on), and a schema loaded up front is read on
// every request of a session that may never call it; the tools stay listed
// for the client's tool search. The server then loads one schema up front,
// the pre-edit read the block names for two or more definitions, and only
// where this helper also names the checkout's repository: that needs the
// session context SessionStart published, and a checkout the index does not
// hold loads none. An endpoint in memory mode sends no such header: its
// listing holds no code tool and loads none up front.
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
  claudeEntryInUse,
  envNumber,
  envSwitch,
  gitToplevel,
  hookClient,
  loomConfigPath,
  planeEnabled,
  readConfigFile,
  resolveServerUrl,
  resolveToken,
} from "../lib/loom-client.mjs";
import { claudeEndpoint, claudeEndpointOrNull } from "../lib/mcp-endpoint.mjs";
import { entryIsFixed, sessionContextOn } from "../lib/plugin-options.mjs";
import { CONTEXT_WAIT_MS, projectReceiptKey, sessionProject } from "../lib/mcp-project.mjs";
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

/** `X-Loom-Tool-Loading: on-demand` for Claude Code's endpoint on the plugin
 *  profile, {} for another profile, memory mode or an invalid endpoint. Under
 *  it the server loads the pre-edit read alone up front, and only on a
 *  connection that carries the checkout's scope (`checkoutScope`). */
export function loadingHeader(env = process.env) {
  const endpoint = claudeEntryInUse(env) ? claudeEndpointOrNull(env) : null;
  return endpoint?.schemaProfile === "plugin" && endpoint.mode !== "memory"
    ? { "X-Loom-Tool-Loading": "on-demand" }
    : {};
}

/** The session's indexed repository for the project directory `dir`: the
 *  shared cache, else one bounded lookup (which also fills the cache, and
 *  which the session's first hook shares when it asks in the same instant).
 *  Outside a checkout the repository named by LOOM_CODE_REPO / `code_repo`
 *  stands in; null when there is neither, without a token, in memory mode,
 *  or when disabled. */
export async function checkoutScope(dir = process.cwd(), { env = process.env, token = "", post } = {}) {
  if (!planeEnabled("code", env) || !envSwitch("LOOM_MCP_CODE_SCOPE", true, env)) return null;
  // Only an absolute directory: git would read "" against the helper's own directory.
  const root = isAbsolute(dir) ? gitToplevel(dir) : "";
  const key = scopeKey(root, env);
  if (!key) return null;
  const opts = { env, token, timeoutMs: HELPER_LOOKUP_MS, consumer: "claude-code-mcp-headers" };
  if (post) opts.post = post;
  // The cached answer is the one this server gave this token.
  return token ? readCache(key, undefined, undefined, { token }) || (await resolveIndexedRepo(root, opts)) : null;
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

/** The session context SessionStart publishes, waited for up to
 *  LOOM_MCP_CONTEXT_WAIT_MS; null where none is published: waiting there only
 *  delays the connection. */
export async function helperProject({
  env = process.env,
  waitMs = envNumber("LOOM_MCP_CONTEXT_WAIT_MS", CONTEXT_WAIT_MS, { min: 0, env }),
  find = sessionProject,
} = {}) {
  return sessionContextOn(env) ? await find({ waitMs }) : null;
}

/** The token the SessionStart hook saves to ~/.loom/config.json. The helper
 *  may be given neither the install options nor LOOM_API_KEY, so with no
 *  token it waits for the hook instead of signing up beside a token it was
 *  not shown or against a guessed server. Under Codex's fixed entry it also
 *  adopts the URL the hook saved with the token; Claude Code's helper takes
 *  its server from the endpoint alone. */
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
      if (entryIsFixed() && cfg.url && !env.LOOM_BASE_URL) env.LOOM_BASE_URL = String(cfg.url);
      return token;
    }
    if (Date.now() >= deadline) return "";
    await new Promise((r) => setTimeout(r, pollMs));
  }
}

/** The scope this connection carries, noted under the session's receipt for
 *  the SessionStart hook. Without the session's context, no scope: a checkout
 *  or `code_repo` guessed here could bind the connection to another repository
 *  than the session's. Codex's fixed entry has no context: its checkout is the cwd. */
export async function connectionScope(project, { token, fixed = entryIsFixed(), env = process.env } = {}) {
  const scope = fixed || project ? await checkoutScope(fixed ? process.cwd() : project.cwd, { env, token }) : null;
  // Claude Code passes its helper the entry's URL alone, so this is the endpoint.
  if (project && scope) noteHeaderScope(projectReceiptKey(project, claudeEndpoint(env).url), scope);
  return scope;
}

async function main() {
  let token = "";
  let out = {};
  try {
    // An invalid endpoint throws here: the helper then sends no token.
    resolveServerUrl();
    const fixed = entryIsFixed();
    token = resolveToken() || (await hookToken()) || (await signedUpToken());
    const project = await helperProject();
    out = headersFor(token, await connectionScope(project, { token, fixed }));
  } catch {
    out = headersFor(token);
  }
  process.stdout.write(JSON.stringify({ ...out, ...loadingHeader(), ...TOOL_CALL_HEADERS }) + "\n");
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") main();
