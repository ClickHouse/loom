// Getting a checkout's repository into Loom's code index.
//
// A repository is indexed once someone registers it with the server
// (`code.repo.add`): the server reads the remote, clones it, and its ingest
// worker builds the index. A session in a checkout no index holds says so in
// one line; the first such session of a repository on this machine also names
// the one step that indexes it (`firstUseLine`), and no later one does:
// `index-offers.json` beside ~/.loom/config.json remembers it.
//
// The step is `addRepo`. bin/loom-index.mjs runs it when the person types the
// command; the SessionStart hook runs it unasked only with the
// `index_on_open` option on.
//
// What the step sends, to the configured Loom server under the caller's own
// Loom token: the org and the remote's HTTPS address without credentials
// (`httpsRemote`). No file, no prompt and no git credential: the server
// clones with what it has, and a remote it cannot read is refused.
import { dirname, join } from "node:path";

import {
  agentMode,
  envSwitch,
  git,
  loomConfig,
  loomConfigPath,
  normalizeUrl,
  postBoundedResult,
  readConfigFile,
  redactSecrets,
  writePrivateFile,
} from "./loom-client.mjs";

/** Whether a session in a checkout no index holds asks the server to index
 *  it without the command: off unless LOOM_INDEX_ON_OPEN, else the
 *  `index_on_open` option, else `index_on_open` in ~/.loom/config.json (the
 *  one place a Codex user can set it) turns it on. */
export function indexOnOpen(env = process.env) {
  const saved = loomConfig().index_on_open === true;
  return envSwitch("LOOM_INDEX_ON_OPEN", envSwitch("CLAUDE_PLUGIN_OPTION_INDEX_ON_OPEN", saved, env), env);
}

/** A git remote as `https://<host>/<path>.git`, the one spelling sent to the
 *  server: scheme, user, password, port, query and fragment are dropped, so
 *  no credential a remote URL holds leaves the machine, and a public
 *  repository cloned over SSH is read without the server holding a key.
 *  "" for a local path, a `file://` remote and anything with no host and
 *  owner/name. */
export function httpsRemote(remoteUrl) {
  const raw = String(remoteUrl || "").trim();
  let host = "";
  let path = "";
  const scp = raw.match(/^[^@/\s]+@([^:/\s]+):(?!\/\/)(\S+)$/);
  if (scp) {
    [, host, path] = scp;
  } else {
    try {
      const url = new URL(raw);
      if (!["https:", "http:", "ssh:", "git+ssh:", "git:"].includes(url.protocol)) return "";
      host = url.hostname;
      path = url.pathname;
    } catch {
      return "";
    }
  }
  path = path
    .replace(/^\/+|\/+$/g, "")
    .replace(/\.git$/i, "")
    .replace(/\/+$/, "");
  return host && path.includes("/") ? `https://${host.toLowerCase()}/${path}.git` : "";
}

/** The URL of the checkout's `origin`, else of its first remote; "" with none. */
export function checkoutRemoteUrl(root) {
  for (const name of new Set(["origin", ...git(["remote"], root).split("\n").filter(Boolean)])) {
    const url = git(["config", "--get", `remote.${name}.url`], root);
    if (url) return url;
  }
  return "";
}

// --- what this machine has said or asked ---------------------------------------
// One file, 0600, beside the config: {"<server> <remote>": {state, at}} with
// state `offered` (the line was shown), `asked` (the server registered it) or
// `refused` (the server said no). Deleting an entry, or the file, starts over.

function offersPath(env) {
  return join(dirname(loomConfigPath(env)), "index-offers.json");
}

/** The key of one repository on one server. */
export function offerKey(serverUrl, remote) {
  return `${normalizeUrl(serverUrl)} ${String(remote).toLowerCase()}`;
}

/** What this machine recorded for `key`: `offered`, `asked`, `refused` or "". */
export function offerState(key, env = process.env) {
  return String(readConfigFile(offersPath(env))[key]?.state || "");
}

/** Record `state` for `key`; a write that fails leaves the next session to say it again. */
export function rememberOffer(key, state, env = process.env, now = new Date()) {
  try {
    const file = offersPath(env);
    const next = { ...readConfigFile(file), [key]: { state, at: now.toISOString() } };
    writePrivateFile(file, `${JSON.stringify(next, null, 2)}\n`);
  } catch {
    /* the home directory cannot be written */
  }
}

// --- the step --------------------------------------------------------------------

/** A status that says nothing about the repository or the caller's rights: a
 *  rejected or expired token, a timeout, a rate limit, a failing server. */
const transient = (http) => http === 401 || http === 408 || http === 429 || http >= 500;

/** Ask the server to register and index `remote` (`httpsRemote`) in `org`, on its
 *  default branch, with the caller's token. Never throws:
 *    { outcome: "registered", namespace, repo, branch, stage }
 *    { outcome: "refused", http, code, message, transient }   `message` is the
 *        server's own sentence, one line of at most 300 characters; `transient`
 *        when the same request may be taken later
 *    { outcome: "unanswered", error }              no token, a timeout or a network error */
export async function addRepo({ remote, org, token, serverUrl, timeoutMs, post = postBoundedResult }) {
  const res = await post(
    "code.repo.add",
    { org, repo: redactSecrets(remote, token), branch: "" },
    { token, serverUrl, timeoutMs },
  );
  const body = res.body && typeof res.body === "object" ? res.body : {};
  if (res.status >= 200 && res.status < 300 && body.namespace) {
    return {
      outcome: "registered",
      namespace: String(body.namespace),
      repo: String(body.repo || ""),
      branch: String(body.branch || ""),
      stage: String(body.index_stage || "queued"),
    };
  }
  if (!res.status) return { outcome: "unanswered", error: String(res.error || "") };
  const detail = body.detail && typeof body.detail === "object" && !Array.isArray(body.detail) ? body.detail : {};
  return {
    outcome: "refused",
    http: res.status,
    code: String(detail.code || ""),
    message: String(detail.message || "")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 300),
    transient: transient(res.status),
  };
}

/** Why the server refused, in one sentence, and what to do where its own
 *  message does not say: a member with no right to add a repository, a remote
 *  the server cannot read, a deployment that adds none on request. */
export function refusalText(result, { serverUrl, remote }) {
  const said = result.message ? `: ${result.message.replace(/[.\s]+$/, "")}` : "";
  const page = `${normalizeUrl(serverUrl)}/ (Repositories)`;
  if (result.http === 401) return `${serverUrl} rejected this Loom token; the status check says why`;
  if (result.http === 403) return `this Loom token may not add a repository on ${serverUrl}${said}`;
  if (result.http === 404)
    return `${serverUrl} does not serve code.repo.add (an older server, or one without the code index)`;
  if (result.code === "REMOTE_REFUSED") {
    return (
      `${serverUrl} could not read ${remote}${said}. It reads the remote with no credential of yours: ` +
      `add a private repository at ${page} with an access token; a remote the server's network cannot reach ` +
      "cannot be indexed, since Loom indexes its own clone and not this checkout"
    );
  }
  if (result.code === "SANDBOX_UNAVAILABLE") {
    return (
      `${serverUrl} adds no repository on request${said}. On a Loom you run yourself, list the repository in ` +
      "LOOM_CODE_REPOS_JSON and run the first index " +
      "(https://loom.clickhouse.com/docs/getting-started/quickstart/#optional-index-a-repository-on-the-released-stack)"
    );
  }
  if (result.code === "REPO_EXISTS")
    return `${serverUrl} already holds it${said}. Join it or ask for access at ${page}`;
  return `${serverUrl} did not take it${said || ` (HTTP ${result.http}${result.code ? `, ${result.code}` : ""})`}`;
}

/** The command a person types for the step, "" for a client that has none. */
export function indexCommand(client) {
  return { "claude-code": "/loom:loom-index", codex: "$loom-index" }[client] || "";
}

/**
 * What SessionStart adds to the line of a checkout no index holds, "" when
 * it adds nothing: for an agent (it has no person to tell and registers
 * nothing as a side effect), a client with no command, a checkout with no
 * remote a server could clone, and a repository this machine has already
 * said it about.
 *
 * With `index_on_open` off (the default) it sends nothing: the first session
 * names the command, once. With it on, the first session asks the server
 * itself, once, and says what came of it; a server that did not answer, or
 * whose answer may differ later (`transient`), is asked again by the next
 * session. A refusal is said in the plugin's words alone: the server's
 * sentence can quote what a remote host answered, which the command prints
 * and a session's context does not take.
 */
export async function firstUseLine(root, { client, serverUrl, token, org, env = process.env, post } = {}) {
  const run = indexCommand(client);
  const remote = root && run && !agentMode(env) ? httpsRemote(checkoutRemoteUrl(root)) : "";
  if (!remote) return "";
  const key = offerKey(serverUrl, remote);
  const seen = offerState(key, env);
  if (!indexOnOpen(env)) {
    if (seen) return "";
    rememberOffer(key, "offered", env);
    return (
      `Tell the user once: \`${run}\` asks ${serverUrl} to clone and index it, ` +
      "for code pointers with prompts and the code search tools."
    );
  }
  if (seen && seen !== "offered") return "";
  const result = await addRepo({ remote, org, token, serverUrl, post });
  if (result.outcome === "unanswered" || result.transient) return "";
  if (result.outcome === "refused") {
    rememberOffer(key, "refused", env);
    const why = refusalText({ ...result, message: "" }, { serverUrl, remote });
    return `Tell the user once: the \`index_on_open\` option asked for its index, and ${why}; \`${run}\` says more.`;
  }
  rememberOffer(key, "asked", env);
  return (
    `The \`index_on_open\` option asked ${serverUrl} to index it as ${result.namespace}; the code tools answer ` +
    `once the first index is built, and \`${run}\` shows how far it is.`
  );
}
