// The commits and pull requests a session's shell calls made, as run.progress
// and run.complete take them.
//
// A `git commit` that succeeded is read back from the checkout it ran in:
// HEAD's sha, branch, subject and time, never git's output, which abbreviates
// the sha and is translated. A `git push` sends the commits made since the run
// began (`start_head`, the HEAD its begin reported), which also catches what a
// rebase or a script committed out of the hooks' sight; SessionEnd sends the
// same range with the close. A `gh pr create` sends the number of the pull
// request it printed, when that pull request is in the run's repository: the
// plugin reads no pull request's body.
//
// Whether a call made any of them is read from its command alone
// (`codeSignalOf`), on every tool call's host path; git runs only in the step
// that sends the report.

import path from "node:path";

import { isErrorEvent } from "./after-tool.mjs";
import { checkoutDir, git, gitToplevel, redactHead, repoIdentity, resolveRemote } from "./loom-client.mjs";
import { exitCode } from "./run-checks.mjs";
import { COMMIT_ID } from "./run-hook.mjs";
import { commandText, listParts, normalizeToolName, programWords } from "./shell-command.mjs";
import { visibleOutput } from "./test-report.mjs";

export const COMMITS_MAX = 50;
// What one git read of the checkout may take.
export const GIT_MS = 200;
// The bounds the server takes a branch, a commit's subject and a pull request
// number within.
export const BRANCH_MAX = 200;
const SUBJECT_MAX = 200;
const PR_NUMBER_MAX = 2_147_483_647;
// sha, committer time, ref names and subject, one commit a line.
const LOG_FORMAT = "--format=%H%x1f%cI%x1f%D%x1f%s";
// git's options before a subcommand that take the next word as their value.
const GIT_VALUE_OPTIONS = new Set(["-C", "-c", "--namespace", "--config-env"]);
// The options that name the repository apart from the directory a call runs in.
const ELSEWHERE = /^--(?:git-dir|work-tree)(?:=|$)/;
// A pull request's web address: host, owner, name and number.
const PR_URL = /https?:\/\/([^\s/"'<>]+)\/([^\s/"'<>]+)\/([^\s/"'<>]+)\/pull\/(\d+)/g;

/** The subcommand of the git call the command part `part` runs, and the
 *  directory `-C` names ("" for none; each later relative one under the one
 *  before, as git reads them); null for a part that runs no git, or names its
 *  repository apart from a directory (`--git-dir`, `--work-tree`). */
export function gitCall(part) {
  const words = programWords(part);
  if (path.basename(words[0] || "") !== "git") return null;
  let dir = "";
  for (let i = 1; i < words.length; i += 1) {
    const word = words[i];
    if (!word.startsWith("-")) return { sub: word, dir };
    if (ELSEWHERE.test(word)) return null;
    if (!GIT_VALUE_OPTIONS.has(word)) continue;
    const value = words[(i += 1)];
    if (value === undefined) return null;
    if (word === "-C" && value) dir = dir && !path.isAbsolute(value) ? path.join(dir, value) : value;
  }
  return null;
}

/** Whether the words of a command part open a pull request (`gh pr create`,
 *  or its alias `gh pr new`). */
const opensPr = (words) =>
  path.basename(words[0] || "") === "gh" && words[1] === "pr" && (words[2] === "create" || words[2] === "new");

/** Whether the call failed, as far as its host tells: a failure event, or a
 *  non-zero exit status in its result. Codex tells neither, so its calls read
 *  as passed, and what a commit read back sends is checked (`codeFields`). */
const failed = (event, payload) => {
  const status = exitCode(payload);
  return isErrorEvent(event, payload) || (status !== null && Number(status) !== 0);
};

/**
 * What the shell call of `payload` did that its run's report carries at once:
 * a `git commit`, a `git push`, a `gh pr create`, and the directory the last
 * commit or push ran in (else the pull request's), as the command's `cd`
 * parts, git's `-C` and Codex's `workdir` place it. Null for a failed call,
 * another tool, or a command that did none of them. A git call after a `cd`
 * whose directory the shell would expand (`cd ~/x`, `cd "$DIR"`, `cd -`) is
 * not read. Read from the payload alone: it runs on every tool call's host
 * path.
 */
export function codeSignalOf(event, payload) {
  if (normalizeToolName(payload.tool_name || "") !== "Bash" || failed(event, payload)) return null;
  const input = payload.tool_input && typeof payload.tool_input === "object" ? payload.tool_input : {};
  let dir = path.resolve(checkoutDir(payload), typeof input.workdir === "string" ? input.workdir : "");
  const signal = { commit: false, push: false, pr: false, dir: "" };
  for (const { part } of listParts(commandText(input))) {
    const words = programWords(part);
    if (words[0] === "cd") {
      dir = dir !== null && words.length === 2 && !/^[~$`-]/.test(words[1]) ? path.resolve(dir, words[1]) : null;
      continue;
    }
    if (dir === null) continue;
    const call = gitCall(part);
    if (call?.sub === "commit" || call?.sub === "push") {
      signal[call.sub] = true;
      signal.dir = path.resolve(dir, call.dir);
    } else if (opensPr(words)) {
      signal.pr = true;
      signal.dir ||= dir;
    }
  }
  return signal.commit || signal.push || signal.pr ? signal : null;
}

/** The branch a `%D` list of ref names checks out (`HEAD -> fix/parser`), ""
 *  for a detached HEAD. */
const branchOf = (refs) => (/(?:^|, )HEAD -> ([^,]+)/.exec(refs)?.[1] ?? "").slice(0, BRANCH_MAX);

/** The commits of a `git log` printed with LOG_FORMAT, each on the branch
 *  HEAD's ref names give: a line whose sha is not a full commit id is left
 *  out. */
function loggedCommits(out) {
  const rows = String(out || "")
    .split("\n")
    .map((line) => line.split("\x1f"))
    .filter(([sha, , , subject]) => COMMIT_ID.test(sha) && subject !== undefined);
  const branch = branchOf(rows.map(([, , refs]) => refs).join(", "));
  return rows.map(([sha, at, , subject]) => {
    const ms = Date.parse(at);
    return {
      sha,
      branch,
      subject: redactHead(subject, SUBJECT_MAX).slice(0, SUBJECT_MAX),
      ...(Number.isFinite(ms) ? { committed_at: new Date(ms).toISOString() } : {}),
    };
  });
}

/** HEAD of the checkout at `dir` as a commit run.progress takes, with the
 *  branch it is on; null when git cannot read it. */
export function commitOf(dir, { timeoutMs = GIT_MS } = {}) {
  const out = git(["log", "-1", LOG_FORMAT, "HEAD"], dir, { timeoutMs });
  return loggedCommits(out)[0] ?? null;
}

/** Whether the commit `c` was made at or after `since` (ms since the epoch, 0
 *  for any time), by its committer time, which counts whole seconds: a rebase
 *  or an amend makes a commit anew. */
const madeSince = (c, since) => !since || Date.parse(c.committed_at) >= Math.floor(since / 1000) * 1000;

/** The newest `max` commits HEAD of the checkout at `dir` holds that
 *  `startHead` does not, newest first, each on the branch HEAD is on, of those
 *  made at or after `since`; [] when `startHead` is no full commit id or git
 *  cannot read the range. A rebase that left `startHead` behind still lists
 *  HEAD's commits. The trunk's commits (`origin/HEAD`), others' work that a
 *  rebase or merge brought in, are left out where the remote names its default
 *  branch, and so is a commit made before `since`, such as another person's on
 *  a branch the session checked out. Both reads share `timeoutMs`. */
export function commitsSince(dir, startHead, { since = 0, max = COMMITS_MAX, timeoutMs = GIT_MS } = {}) {
  if (typeof startHead !== "string" || !COMMIT_ID.test(startHead)) return [];
  const until = Date.now() + timeoutMs;
  const range = ["log", `--max-count=${max}`, LOG_FORMAT, "HEAD", `^${startHead}`];
  let out = git([...range, "^refs/remotes/origin/HEAD"], dir, { timeoutMs, fallback: null });
  // A checkout whose remote names no default branch: the range alone.
  if (out === null && until - Date.now() > 0) out = git(range, dir, { timeoutMs: until - Date.now() });
  return loggedCommits(out).filter((c) => madeSince(c, since));
}

/** The number of the pull request the output of `gh pr create` names: the
 *  last pull request address in it, when its repository is `canonical`
 *  (`host/owner/name`, as repoIdentity folds it); 0 for none or one of
 *  another repository, such as a fork's upstream. */
export function prNumberOf(output, canonical) {
  const last = [...String(output ?? "").matchAll(PR_URL)].at(-1);
  if (!last || !canonical) return 0;
  const n = Number(last[4]);
  const repo = repoIdentity(`${last[1]}/${last[2]}/${last[3]}`);
  return repo?.canonical === canonical && n >= 1 && n <= PR_NUMBER_MAX ? n : 0;
}

/** Whether `dir` is in a checkout of the run's repository: the session's own
 *  checkout (`root`), or another whose remote is the scope's repository (a
 *  linked worktree, a second clone). */
function inRunRepository(dir, payload, { root, scope }) {
  if (dir === path.resolve(checkoutDir(payload))) return true;
  const top = gitToplevel(dir);
  if (!top) return false;
  if (top === root) return true;
  const repo = repoIdentity(resolveRemote(dir, { top }));
  return Boolean(repo && repo.id === scope.repo?.id);
}

/**
 * What the shell call of `payload` adds to its run's report (`codeSignalOf`):
 * after a commit, HEAD as the commit with its branch and sha, unless it was
 * made before the run began (`began`, ms since the epoch): a commit that made
 * nothing, which Codex does not tell apart, leaves an older HEAD; after a
 * push, the commits since the run's start (`startHead`, commitsSince) too,
 * where `ranges` allows a range (a session that never went off the record);
 * after a pull request opened in the run's repository, its number with the
 * branch. A commit or push in a checkout of another repository adds nothing.
 * `root`, `scope`: the session's checkout (lookupCheckout).
 */
export function codeFields(
  event,
  payload,
  { root, scope, startHead = "", began = 0, ranges = true, timeoutMs = GIT_MS } = {},
) {
  const signal = codeSignalOf(event, payload);
  if (!signal) return {};
  const fields = {};
  if ((signal.commit || signal.push) && inRunRepository(signal.dir, payload, { root, scope })) {
    const head = signal.commit ? commitOf(signal.dir, { timeoutMs }) : null;
    const made = head && madeSince(head, began) ? [head] : [];
    const pushed = signal.push && ranges ? commitsSince(signal.dir, startHead, { since: began, timeoutMs }) : [];
    const commits = [...new Map([...made, ...pushed].map((c) => [c.sha, c])).values()];
    if (commits.length) fields.commits = commits.slice(0, COMMITS_MAX);
    if (made.length) Object.assign(fields, { branch: head.branch, head_sha: head.sha });
  }
  const n = signal.pr ? prNumberOf(visibleOutput(payload), scope.repo?.canonical) : 0;
  if (n) {
    fields.pr_number = n;
    const head = "branch" in fields ? null : commitOf(signal.dir, { timeoutMs });
    if (head) fields.branch = head.branch;
  }
  return fields;
}
