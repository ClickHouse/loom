// Fewer tool descriptions in a session's requests. Claude Code only, and off
// unless the `tool_trim` option or LOOM_TOOL_TRIM turns it on.
//
// A session's first model request carries the description of every built-in
// tool the client lists, and each later request reads them again. A bare tool
// name in `permissions.deny` of the project's `.claude/settings.local.json`
// takes that tool's description out of the sessions started there afterwards
// (measured on Claude Code 2.1.332: the first request of a bare session is
// 17,093 tokens, and 8,234 with the twelve CANDIDATES denied). Loom names
// there the candidates that the repository's last SESSIONS sessions did not
// call. It takes a name out again when a later session calls the tool, when
// the first requests do not get smaller, and when the option goes off, and
// it never adds again a name the person removed.
//
// Everything here is local: the Stop recorder (hooks/loom-tool-trim.mjs)
// reads the transcript from the offset it kept, and one file under
// ~/.loom/state/ holds what the repositories' sessions called and which
// names Loom added where. No request is sent.

import fs from "node:fs";
import path from "node:path";
import { durableStateDir } from "./attention.mjs";
import { envSwitch, git, isDirectory, readConfigFile, realPath, writePrivateFile } from "./loom-client.mjs";
import { readSessionState, writeSessionState } from "./tmp-state.mjs";
import { MAX_WHOLE_BYTES, parseLines, readLinesFrom, TAIL_BYTES } from "./transcript.mjs";

/** The built-in tools a name in the deny list can leave out: the ones many
 *  coding sessions never call. A name the running client does not list is
 *  harmless there (measured on Claude Code 2.1.332). */
export const CANDIDATES = [
  "Workflow",
  "SendMessage",
  "Agent",
  "CronCreate",
  "CronDelete",
  "CronList",
  "EnterWorktree",
  "ExitWorktree",
  "ReportFindings",
  "ListAgents",
  "Skill",
  "NotebookEdit",
];
/** How many of a repository's sessions decide: the last ones that called a tool. */
export const SESSIONS = 5;
/** How many sessions that started with Loom's names in place the saving is read from. */
const CHECKED = 3;
/** The fewest tokens their first request must be smaller by. */
const MIN_SAVING = 1000;

const KIND = "tool-trim";
/** The project's local settings file, as git names it from the project directory. */
const SETTINGS = ".claude/settings.local.json";
const settingsFile = (dir) => path.join(dir, SETTINGS);

const record = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v : {});
const list = (v) => (Array.isArray(v) ? v : []);
const count = (v) => (Number.isFinite(v) && v > 0 ? v : 0);

/** Whether Loom edits the deny list: LOOM_TOOL_TRIM, else the `tool_trim`
 *  option, else off. */
export function toolTrimOn(env = process.env) {
  return envSwitch("LOOM_TOOL_TRIM", envSwitch("CLAUDE_PLUGIN_OPTION_TOOL_TRIM", false, env), env);
}

/** The directory whose `.claude/settings.local.json` the session read: the
 *  one the client names, else the payload's; "" with neither. The file is
 *  per checkout, so a new worktree starts without it. */
export function projectDir(payload, env = process.env) {
  const dir = env.CLAUDE_PROJECT_DIR || payload.cwd || "";
  return dir ? realPath(dir) : "";
}

// --- what a session called ------------------------------------------------------

/**
 * The session's record `kept` with what the transcript lines `objs` add:
 * `called`, the candidates named by a `tool_use` block of a main-thread
 * assistant line (a subagent's calls are its own transcript's); `any`,
 * whether one named any tool; `first`, the size in tokens of the request
 * behind the first such line that carries usage; `version`, the client
 * version the last line names.
 */
export function collect(objs, kept = {}) {
  const called = new Set(list(kept.called));
  let { any = false, first = 0, version = "" } = kept;
  for (const o of objs || []) {
    if (!o || typeof o !== "object") continue;
    if (typeof o.version === "string" && o.version) version = o.version;
    if (o.type !== "assistant" || o.isSidechain) continue;
    const usage = record(o.message?.usage);
    first ||=
      count(usage.input_tokens) + count(usage.cache_creation_input_tokens) + count(usage.cache_read_input_tokens);
    for (const block of list(o.message?.content)) {
      if (block?.type !== "tool_use") continue;
      any = true;
      // The subagent tool's name in older transcripts.
      const name = block.name === "Task" ? "Agent" : block.name;
      if (CANDIDATES.includes(name)) called.add(name);
    }
  }
  return { ...kept, called: [...called], any, first, version };
}

/** The session's record after the transcript's new lines: read from the byte
 *  offset the last Stop kept, never the whole file again, and at most
 *  MAX_WHOLE_BYTES at one Stop (the next one reads on). */
export function readSession(transcript, sessionId, { tmp } = {}) {
  let session = collect([], readSessionState(KIND, sessionId, { tmp }));
  let offset = Number.isInteger(session.offset) ? session.offset : 0;
  for (let read = 0; read < MAX_WHOLE_BYTES; read += TAIL_BYTES) {
    const { lines, next } = readLinesFrom(transcript, offset, TAIL_BYTES);
    if (next === offset) break;
    session = collect(parseLines(lines.map((line) => line.text).join("\n")), session);
    offset = next;
  }
  session = { ...session, offset };
  writeSessionState(KIND, sessionId, session, { tmp });
  return session;
}

// --- what the deny list should hold ---------------------------------------------

/** The repository's record with the session in it, the newest last: the last
 *  SESSIONS sessions that called a tool. A session that called none says
 *  nothing about which tools the repository's work needs. */
export function noteSession(repo, sessionId, session) {
  const sessions = list(repo.sessions);
  if (!session.any) return { ...repo, sessions };
  const { called, first, version, trimmed } = session;
  const row = { id: sessionId, called, first, version, ...(typeof trimmed === "boolean" ? { trimmed } : {}) };
  return { ...repo, sessions: [...sessions.filter((s) => s.id !== sessionId), row].slice(-SESSIONS) };
}

/** The candidates none of the repository's sessions called; none before
 *  SESSIONS sessions are recorded. */
export function denyFor(sessions) {
  if (sessions.length < SESSIONS) return [];
  const called = new Set(sessions.flatMap((s) => list(s.called)));
  return CANDIDATES.filter((name) => !called.has(name));
}

const median = (values) => {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
};

/**
 * Whether the names do not pay for themselves in this repository: CHECKED
 * sessions of client `version` started with them in place, and the median
 * size of their first request is not MIN_SAVING tokens below that of the
 * recorded sessions that started without them. The tool set and its
 * descriptions change with the client, so the saving is read, not assumed.
 * A session whose start was not seen counts on neither side.
 */
export function savingMissing(sessions, version) {
  const sized = sessions.filter((s) => s.first > 0);
  const trimmed = sized.filter((s) => s.trimmed === true && s.version === version).map((s) => s.first);
  // ponytail: the comparison reads the sessions the record still holds. Once
  // SESSIONS sessions in a row started with the names, none without them is
  // left and nothing is compared; keep a baseline size in the repository's
  // record if a later client version has to be checked again.
  const whole = sized.filter((s) => s.trimmed === false).map((s) => s.first);
  return trimmed.length >= CHECKED && whole.length > 0 && median(whole) - median(trimmed) < MIN_SAVING;
}

/**
 * What the file's deny list `deny` becomes when Loom wants `want` denied, and
 * the project's record after it: `{ deny, added, taken }`.
 *
 * `added` are the names Loom put there and `taken` the ones the person took
 * back: a recorded name the list no longer holds, which is never added
 * again. Loom removes only names it added, when `want` no longer holds them.
 * An entry the person wrote stays, and so does a name of theirs that `want`
 * holds, which is not recorded as Loom's.
 */
export function merge(deny, want, project) {
  const has = new Set(deny);
  const added = list(project.added);
  const mine = added.filter((name) => has.has(name));
  const taken = [...new Set([...list(project.taken), ...added.filter((name) => !has.has(name))])];
  let keep = want.filter((name) => !taken.includes(name));
  // Denying `Skill` while `Workflow` stays listed makes the request larger:
  // the `Workflow` description then carries its authoring reference (measured
  // on Claude Code 2.1.332). So `Skill` is denied only in a list that holds
  // `Workflow`, Loom's or the person's.
  const workflowStays = keep.includes("Workflow") || (has.has("Workflow") && !mine.includes("Workflow"));
  if (!workflowStays) keep = keep.filter((name) => name !== "Skill");
  const add = keep.filter((name) => !has.has(name));
  const drop = mine.filter((name) => !keep.includes(name));
  return {
    deny: [...deny.filter((entry) => !drop.includes(entry)), ...add],
    added: [...mine.filter((name) => keep.includes(name)), ...add],
    taken,
  };
}

// --- the project's settings file --------------------------------------------------

/** Whether git leaves the settings file of the project at `dir` out of the
 *  work tree's status: `dir` is in no work tree, the path is ignored, or its
 *  line was appended to the repository's `info/exclude` here. Git says where
 *  that file is: a linked worktree's is in the common directory. */
function excluded(dir) {
  if (git(["rev-parse", "--is-inside-work-tree"], dir) !== "true") return true;
  if (git(["check-ignore", SETTINGS], dir)) return true;
  const found = git(["rev-parse", "--git-path", "info/exclude"], dir);
  if (!found) return false;
  const file = path.resolve(dir, found);
  // A pattern there is read from the work tree's root.
  const line = `/${git(["rev-parse", "--show-prefix"], dir)}${SETTINGS}`;
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const text = fs.existsSync(file) ? fs.readFileSync(file, "utf8") : "";
    fs.appendFileSync(file, `${text && !text.endsWith("\n") ? "\n" : ""}${line}\n`);
    return true;
  } catch {
    return false; // the file would show as untracked: it is not written
  }
}

/**
 * Make the deny list of the project at `dir` hold `want` of Loom's names
 * (`merge`), keeping every other key and entry of the file. Returns the
 * project's record as it then is, and the record given, with the file left
 * alone, when the directory is gone, when the file is a symlink, cannot be
 * read, is not a JSON object with an object `permissions` and a list `deny`,
 * is tracked by git (the repository's file, not this checkout's), or cannot
 * be kept out of git's status before a name is added.
 */
export function applyDeny(dir, want, project) {
  // A Stop recorded after its checkout was removed does not bring the folder back.
  if (!isDirectory(dir)) return project;
  const file = settingsFile(dir);
  let settings = {};
  let kept = project;
  let mode = 0;
  try {
    // Replacing a symlink would cut it from the file it names.
    const stat = fs.lstatSync(file);
    if (!stat.isFile()) return project;
    mode = stat.mode & 0o777;
    settings = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (e) {
    if (e?.code !== "ENOENT") return project;
    // The names went with the file: nobody took one back.
    kept = { ...project, added: [] };
  }
  const permissions = record(settings).permissions ?? {};
  const deny = record(permissions).deny ?? [];
  if (settings !== record(settings) || permissions !== record(permissions) || !Array.isArray(deny)) return project;
  const next = merge(deny, want, kept);
  const after = { added: next.added, taken: next.taken };
  if (next.deny.length === deny.length && next.deny.every((entry, i) => entry === deny[i])) return after;
  if (git(["ls-files", "--", SETTINGS], dir)) return project;
  if (next.deny.some((entry) => !deny.includes(entry)) && !excluded(dir)) return project;
  try {
    // ponytail: the file is written before the record. A record that then
    // fails to save leaves names here that read as the person's; saving the
    // record first would make a failed write here read as names taken back.
    const text = JSON.stringify({ ...settings, permissions: { ...permissions, deny: next.deny } }, null, 2);
    writePrivateFile(file, `${text}\n`);
    // The person's file keeps the mode it had; a new one stays private.
    if (mode) fs.chmodSync(file, mode);
  } catch {
    return project; // not written: the next Stop tries again
  }
  return after;
}

// --- the record under ~/.loom/state/ ----------------------------------------------

/** One file for every repository and project of this user:
 *  `{ repos: { <key>: { sessions, failed } }, projects: { <dir>: { added, taken } } }`.
 *  ponytail: no lock. Of two Stops that end together the later write stands,
 *  and the other session's row comes back at its next Stop; an entry stays
 *  after its checkout is removed. */
const statePath = () => path.join(durableStateDir(), `${KIND}.json`);

function readState(file) {
  const kept = readConfigFile(file);
  return { repos: record(kept.repos), projects: record(kept.projects) };
}

function saveState(file, state) {
  try {
    writePrivateFile(file, JSON.stringify(state));
  } catch {
    /* not kept: a hook never fails the session, and the next Stop writes it again */
  }
}

function setProject(state, dir, { added = [], taken = [] }) {
  if (added.length || taken.length) state.projects[dir] = { added, taken };
  else delete state.projects[dir];
}

/**
 * One Stop of `session` (`readSession`) with the option on, in the project
 * at `dir` of the repository `repoKey`: the session joins the repository's
 * record, and the project's deny list follows what its sessions called. Once
 * the saving is missing (`savingMissing`) Loom's names leave every project
 * of the repository, and none is added until a transcript names another
 * client version.
 */
export function trimAtStop(dir, repoKey, sessionId, session, { file = statePath() } = {}) {
  const state = readState(file);
  const before = JSON.stringify(state);
  const repo = noteSession(record(state.repos[repoKey]), sessionId, session);
  if (!repo.sessions.length) return;
  if (repo.failed && session.version && repo.failed !== session.version) delete repo.failed;
  if (!repo.failed && savingMissing(repo.sessions, session.version)) repo.failed = session.version || "unknown";
  state.repos[repoKey] = repo;
  const want = repo.failed ? [] : denyFor(repo.sessions);
  const project = record(state.projects[dir]);
  if (want.length || list(project.added).length) setProject(state, dir, applyDeny(dir, want, project));
  if (JSON.stringify(state) !== before) saveState(file, state);
}

/** One Stop with the option off: the names Loom added leave the project's
 *  deny list and its record, whether or not the file could be edited. The
 *  names the person took back stay recorded. Nothing else in the file is
 *  removed. */
export function withdraw(dir, { file = statePath() } = {}) {
  const state = readState(file);
  const project = record(state.projects[dir]);
  if (!list(project.added).length) return;
  setProject(state, dir, { taken: applyDeny(dir, [], project).taken });
  saveState(file, state);
}

// --- the session's start ----------------------------------------------------------

/**
 * The names Loom added that the deny list of the session's project holds.
 * For a session the host names `startup`, where the option is on or a name
 * is in place, it also keeps whether the session started with them, for the
 * saving the Stop recorder reads: a resumed or cleared session's first
 * request may be older than the file.
 */
export function trimAtStart(payload, { env = process.env, file = statePath(), tmp } = {}) {
  const dir = projectDir(payload, env);
  if (!dir) return [];
  const added = list(record(readState(file).projects[dir]).added);
  const deny = added.length ? record(readConfigFile(settingsFile(dir)).permissions).deny : [];
  const names = added.filter((name) => list(deny).includes(name));
  if (payload.source === "startup" && payload.session_id && (names.length || toolTrimOn(env))) {
    writeSessionState(KIND, payload.session_id, { trimmed: names.length > 0 }, { tmp });
  }
  return names;
}

/** The session-start line for the names in place, "" for none. One line: the
 *  host reads the session-start text again on every request. */
export function trimLine(names) {
  if (!names.length) return "";
  return (
    `Loom: sessions started here leave out the tools ${names.join(", ")}, which this repository's recent sessions ` +
    "did not call. Turning `tool_trim` off, or removing a name from `permissions.deny` in " +
    "`.claude/settings.local.json`, brings one back from the next session."
  );
}
