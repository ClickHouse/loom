#!/usr/bin/env node
// Asks the Loom server to index the repository of the checkout it is run
// from, or says how far that index is.
//
//   node loom-index.mjs
//
// It sends the server, under the caller's own Loom token, the checkout's
// remote names (`code.repos`, as every session's lookup does) and, when no
// index holds the repository, its org and the remote's HTTPS address without
// credentials (`code.repo.add`). The server clones the remote itself and its
// worker builds the index in the background; a run after that prints the
// stage. No file, prompt or git credential is sent. A server that cannot read
// the remote, or a caller it does not let add a repository, is said with what
// to do instead (lib/index-offer.mjs). Nothing is asked in memory mode.
import { setupMode } from "../lib/agent-instructions.mjs";
import { addRepo, checkoutRemoteUrl, httpsRemote, offerKey, refusalText, rememberOffer } from "../lib/index-offer.mjs";
import {
  git,
  gitToplevel,
  normalizeUrl,
  planeEnabled,
  postBoundedResult,
  resolveScope,
  resolveServerUrl,
  resolveToken,
} from "../lib/loom-client.mjs";
import { installMode, installServerUrl } from "../lib/plugin-options.mjs";
import { cachePathFor, candidateLookupOutcome, checkoutRemotes, scopeKey } from "../lib/repo-scope.mjs";
import { removeFile } from "../lib/tmp-state.mjs";

/** One request's bound: the server reads the remote before it answers. */
const TIMEOUT_MS = 30000;
const BUILDING = new Set(["queued", "cloning", "indexing", "embedding"]);

/** A `code.repos` row's first index, as one clause. */
function stageText(row) {
  let detail = {};
  try {
    detail = JSON.parse(row.stage_detail || "{}") || {};
  } catch {
    /* a detail that is not JSON says nothing */
  }
  if (row.stage === "indexing" && detail.total) {
    return `indexing, ${detail.done || 0} of ${detail.total} files${detail.eta ? `, ${detail.eta} left` : ""}`;
  }
  if (row.stage === "embedding") {
    return `indexed, ${Math.round(Number(row.embedding_coverage || 0) * 100)}% of it embedded for search by meaning`;
  }
  return row.stage;
}

/** What a run says about a repository the server lists. */
function listedText(row, serverUrl) {
  const name = `${row.repo} @ ${row.branch}`;
  if (row.stage === "error") {
    let reason = "";
    try {
      reason = String(JSON.parse(row.stage_detail || "{}").reason || "");
    } catch {
      /* no reason given */
    }
    return `the first index of ${name} failed on ${serverUrl}${reason ? `: ${reason}` : ""}; the server tries again on its next pass`;
  }
  if (BUILDING.has(row.stage)) {
    return `${serverUrl} is building the index of ${name} (${row.namespace}): ${stageText(row)}. Run this again to see progress`;
  }
  const at = row.git_head ? ` at commit ${String(row.git_head).slice(0, 9)}` : "";
  return `${name} is indexed on ${serverUrl} as ${row.namespace}${at}; a new session uses it`;
}

/** The run: {text, code}. `post` and the git reads are the only I/O. */
export async function indexCheckout({ cwd, serverUrl, token, org, post = postBoundedResult }) {
  const root = gitToplevel(cwd);
  if (!root) return { text: "not inside a git checkout: nothing to index", code: 1 };
  const remote = httpsRemote(checkoutRemoteUrl(root));
  if (!remote) {
    return {
      text: "this checkout has no git remote a server could clone, and Loom indexes a remote, not local files: nothing asked",
      code: 1,
    };
  }
  if (!token) return { text: "no Loom token; the status check says where one is read from", code: 1 };
  // The checkout's own remotes: a repository `code_repo` names is another one.
  const remotes = checkoutRemotes(root).filter((r) => r.via !== "configured");
  const listing = await post(
    "code.repos",
    { consumer: "claude-code-index", repos: remotes.map((r) => r.slug).filter((s) => s.includes("/")) },
    { token, serverUrl, timeoutMs: TIMEOUT_MS },
  );
  const listed = listing.status >= 200 && listing.status < 300 ? listing.body : null;
  const match = candidateLookupOutcome(listed, remotes, git(["rev-parse", "--abbrev-ref", "HEAD"], root));
  if (match.unresolved) {
    const why = listing.error || `HTTP ${listing.status}`;
    return { text: `${serverUrl} gave no repository listing (${why}): nothing asked`, code: 1 };
  }
  // The hooks' cached "not indexed" would outlive what this run finds or starts.
  const forget = () => removeFile(cachePathFor(scopeKey(root)));
  if (match.hit) {
    forget();
    return { text: listedText(match.hit, serverUrl), code: match.hit.stage === "error" ? 1 : 0 };
  }
  const result = await addRepo({ remote, org, token, serverUrl, timeoutMs: TIMEOUT_MS, post });
  if (result.outcome === "unanswered") {
    return { text: `${serverUrl} did not answer (${result.error || "no response"}); run this again`, code: 1 };
  }
  const key = offerKey(serverUrl, remote);
  if (result.outcome === "refused") {
    // A refusal is the person's to act on: `index_on_open` does not ask again.
    if (!result.transient) rememberOffer(key, "refused");
    return { text: refusalText(result, { serverUrl, remote }), code: 1 };
  }
  rememberOffer(key, "asked");
  forget();
  return {
    text:
      `asked ${serverUrl} to index ${remote}: registered as ${result.namespace} (branch ${result.branch}), ` +
      `${result.stage}. The server clones it and builds the index in the background; run this again to see ` +
      "progress, and start a new session to use it",
    code: 0,
  };
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") {
  if (process.argv.length > 2) {
    process.stderr.write("usage: loom-index.mjs\n");
    process.exitCode = 2;
  } else if (!planeEnabled("code", { LOOM_MODE: setupMode(process.env, installMode()) })) {
    process.stdout.write("loom: this install runs in memory mode, which leaves Loom's code index out: nothing asked\n");
  } else {
    // The hooks' server: the install option reaches hooks alone, so the one
    // the last SessionStart saved stands in for it, below the variable.
    const serverUrl = normalizeUrl(process.env.LOOM_BASE_URL) || installServerUrl() || resolveServerUrl();
    const { text, code } = await indexCheckout({
      cwd: process.cwd(),
      serverUrl,
      token: resolveToken(),
      org: resolveScope(process.cwd()).org,
    });
    process.stdout.write(`loom: ${text}\n`);
    process.exitCode = code;
  }
}
