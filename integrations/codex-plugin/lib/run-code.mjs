// The commits and pull requests a session's shell calls made, as run.progress
// and run.complete take them.
//
// A `git commit` that succeeded is read back from the checkout it ran in:
// HEAD's sha, branch, subject and time, never git's output, which abbreviates
// the sha and is translated. A `git push` sends the commits made since the run
// began (`start_head`, the HEAD its begin reported), which also catches what a
// rebase or a script committed out of the hooks' sight; SessionEnd sends the
// same range with the close. A commit is the run's only when the checkout's
// own committer made it after the run began, and after the session last came
// back on the record. A `gh pr create` sends the number of the pull request it
// printed, when that pull request is in the run's repository: the plugin
// reads no pull request's body.
//
// Whether a call made any of them is read from its command alone
// (`codeSignalOf`), on every tool call's host path; git runs only in the step
// that sends the report.

import path from "node:path";

import { isErrorEvent } from "./after-tool.mjs";
import { checkoutDir, git, realPath, redactHead, repoIdentity, resolveRemote } from "./loom-client.mjs";
import { exitCode } from "./run-checks.mjs";
import { COMMIT_ID } from "./run-hook.mjs";
import { commandText, gitCall, listParts, normalizeToolName, programWords } from "./shell-command.mjs";
import { visibleOutput } from "./test-report.mjs";

export const COMMITS_MAX = 50;
// What one git read of the checkout may take.
export const GIT_MS = 200;
// The bounds the server takes a branch, a commit's subject and a pull request
// number within.
export const BRANCH_MAX = 200;
const SUBJECT_MAX = 200;
const PR_NUMBER_MAX = 2_147_483_647;
// sha, committer time, committer address, ref names and subject, one commit a
// line, whatever the user's config sets: ref names short (`log.decorate=full`
// prints refs/heads/), and no signature checked (`log.showSignature` runs gpg
// on each commit).
const LOG = ["log", "--decorate=short", "--no-show-signature", "--format=%H%x1f%cI%x1f%ce%x1f%D%x1f%s"];
// A pull request's web address: host, owner, name and number.
const PR_URL = /https?:\/\/([^\s/"'<>]+)\/([^\s/"'<>]+)\/([^\s/"'<>]+)\/pull\/(\d+)/g;

/** Whether the words of a command part open a pull request (`gh pr create`,
 *  or its alias `gh pr new`). */
const opensPr = (words) =>
  path.basename(words[0] || "") === "gh" && words[1] === "pr" && (words[2] === "create" || words[2] === "new");

/** Whether the call failed, as far as its host tells: a failure event, or a
 *  non-zero exit status in its result. Codex tells neither, and a call sent
 *  to the background has no status yet, so both read as passed: what a
 *  commit read back sends is checked instead (`codeFields`). */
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

/** Whether the commit `c` was made at or after `since` (ms since the epoch, 0
 *  for any time), by its committer time, which counts whole seconds: a rebase
 *  or an amend makes a commit anew. */
const madeSince = (c, since) => !since || Date.parse(c.committed_at) >= Math.floor(since / 1000) * 1000;

/** The commits of a `git log` printed with LOG, each on the branch HEAD's ref
 *  names give, of those `by` committed (a lower-cased address; null for
 *  anyone) at or after `since` (madeSince): a line whose sha is not a full
 *  commit id is left out. */
function loggedCommits(out, { by = null, since = 0 } = {}) {
  const rows = String(out || "")
    .split("\n")
    .map((line) => line.split("\x1f"))
    .filter(([sha, , , , subject]) => COMMIT_ID.test(sha) && subject !== undefined);
  const branch = branchOf(rows.map(([, , , refs]) => refs).join(", "));
  return rows
    .filter(([, , email]) => by === null || email.toLowerCase() === by)
    .map(([sha, at, , , subject]) => {
      const ms = Date.parse(at);
      return {
        sha,
        branch,
        subject: redactHead(subject, SUBJECT_MAX).slice(0, SUBJECT_MAX),
        ...(Number.isFinite(ms) ? { committed_at: new Date(ms).toISOString() } : {}),
      };
    })
    .filter((c) => madeSince(c, since));
}

/** The address the checkout at `dir` commits under, as a `git commit` there
 *  takes it from git's config and the environment, lower-cased; "" when git
 *  cannot tell, which leaves every commit out. */
function committerOf(dir, timeoutMs) {
  const ident = git(["var", "GIT_COMMITTER_IDENT"], dir, { timeoutMs });
  return (/<([^<>]*)>/.exec(ident)?.[1] ?? "").toLowerCase();
}

/** HEAD of the checkout at `dir` as a commit run.progress takes, with the
 *  branch it is on; null when git cannot read it, or when it is not one `by`
 *  committed (null: anyone) at or after `since`. */
export function commitOf(dir, { by = null, since = 0, timeoutMs = GIT_MS } = {}) {
  const out = git([...LOG, "-1", "HEAD"], dir, { timeoutMs });
  return loggedCommits(out, { by, since })[0] ?? null;
}

/** The newest `max` commits HEAD of the checkout at `dir` holds that
 *  `startHead` does not, newest first, each on the branch HEAD is on, of those
 *  the checkout's committer (`by`, else committerOf) made at or after
 *  `since`; [] when `startHead` is no full commit id or git cannot read the
 *  range or the committer. A rebase that left `startHead` behind still lists
 *  HEAD's commits. Others' work that a rebase, a merge, a pull or a checkout
 *  brought in is left out: another person's commit, a commit made before
 *  `since`, and the trunk's commits (`origin/HEAD`) where the remote names its
 *  default branch. The reads share `timeoutMs`. */
export function commitsSince(dir, startHead, { since = 0, by, max = COMMITS_MAX, timeoutMs = GIT_MS } = {}) {
  if (typeof startHead !== "string" || !COMMIT_ID.test(startHead)) return [];
  const until = Date.now() + timeoutMs;
  const left = () => until - Date.now();
  const committer = by ?? committerOf(dir, timeoutMs);
  if (!committer || left() <= 0) return [];
  const range = [...LOG, `--max-count=${max}`, "HEAD", `^${startHead}`];
  let out = git([...range, "^refs/remotes/origin/HEAD"], dir, { timeoutMs: left(), fallback: null });
  // A checkout whose remote names no default branch: the range alone.
  if (out === null && left() > 0) out = git(range, dir, { timeoutMs: left() });
  return loggedCommits(out, { by: committer, since });
}

/** When a commit read back starts to be the run's (madeSince's `since`): the
 *  run's begin `at`, and once the session went off the record, the second
 *  after its last span closed, so that a `git commit` that made nothing does
 *  not send a HEAD made while it was off (committer time counts whole
 *  seconds, so one made in the second the span closed is left out too).
 *  Infinity, which no commit is made since, while a span is open or the
 *  record cannot be read. `view`: the session's offView. */
export function onRecordSince(view, at) {
  const ends = view.spans.map(([, e]) => e);
  if (view.unreadable || ends.includes(null) || (view.everOff && !ends.length)) return Infinity;
  return Math.max(at || 0, view.inheritedBeforeMs, ...ends.map((e) => Math.ceil(e / 1000) * 1000));
}

/** The number of the pull request the output of `gh pr create` names: the
 *  last pull request address in it, when its repository is `canonical`
 *  (`host/owner/name`, as repoIdentity folds it); 0 for none or one of
 *  another repository. The run's repository prefers an `upstream` remote
 *  (resolveRemote), so on a fork checkout one opened on the fork is
 *  another's. */
export function prNumberOf(output, canonical) {
  const last = [...String(output ?? "").matchAll(PR_URL)].at(-1);
  if (!last || !canonical) return 0;
  const n = Number(last[4]);
  const repo = repoIdentity(`${last[1]}/${last[2]}/${last[3]}`);
  return repo?.canonical === canonical && n >= 1 && n <= PR_NUMBER_MAX ? n : 0;
}

/** Whether `dir` is in a checkout of the run's repository: the session's own
 *  checkout (`root`), or another whose remote is the scope's repository (a
 *  linked worktree, a second clone). Each git read takes at most
 *  `timeoutMs`. */
function inRunRepository(dir, payload, { root, scope, timeoutMs }) {
  if (dir === path.resolve(checkoutDir(payload))) return true;
  const top = git(["rev-parse", "--show-toplevel"], dir, { timeoutMs });
  if (!top) return false;
  const real = realPath(top);
  if (real === root) return true;
  const repo = repoIdentity(resolveRemote(dir, { top: real, timeoutMs }));
  return Boolean(repo && repo.id === scope.repo?.id);
}

/**
 * What the shell call of `payload` adds to its run's report (`codeSignalOf`):
 * after a commit, HEAD as the commit with its branch and sha, unless the
 * checkout's committer did not make it, or made it before `began` (ms since
 * the epoch, onRecordSince): a commit that made nothing, which Codex does not
 * tell apart, leaves an older HEAD; after a push, the commits since the run's
 * start (`startHead`, commitsSince) too, where `ranges` allows a range (a
 * session that never went off the record); after a pull request opened in
 * the run's repository, its number with the branch. A commit or push in a
 * checkout of another repository adds nothing. `root`, `scope`: the
 * session's checkout (lookupCheckout).
 */
export function codeFields(
  event,
  payload,
  { root, scope, startHead = "", began = 0, ranges = true, timeoutMs = GIT_MS } = {},
) {
  const signal = codeSignalOf(event, payload);
  if (!signal) return {};
  const fields = {};
  const range = signal.push && ranges;
  if ((signal.commit || range) && inRunRepository(signal.dir, payload, { root, scope, timeoutMs })) {
    const by = committerOf(signal.dir, timeoutMs);
    const head = signal.commit && by ? commitOf(signal.dir, { by, since: began, timeoutMs }) : null;
    const pushed = range ? commitsSince(signal.dir, startHead, { since: began, by, timeoutMs }) : [];
    const commits = [...new Map([head, ...pushed].filter(Boolean).map((c) => [c.sha, c])).values()];
    if (commits.length) fields.commits = commits.slice(0, COMMITS_MAX);
    if (head) Object.assign(fields, { branch: head.branch, head_sha: head.sha });
  }
  const n = signal.pr ? prNumberOf(visibleOutput(payload), scope.repo?.canonical) : 0;
  if (n) {
    fields.pr_number = n;
    const head = "branch" in fields ? null : commitOf(signal.dir, { timeoutMs });
    if (head) fields.branch = head.branch;
  }
  return fields;
}
