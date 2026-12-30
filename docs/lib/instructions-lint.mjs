// Browser port of the path and symbol scan in
// server/code/app/index/instructions_lint.py. The strings below are that module's
// patterns; docs/lib/instructions-lint-fixture.json is generated from the Python
// functions and the test fails when the two disagree. This file adds the checks the
// page needs on top of that scan: line counts, repeated lines, and the GitHub fetch.

export const INSTRUCTION_FILE_PATTERNS = [
  String.raw`^CLAUDE\.md$`,
  String.raw`^AGENTS\.md$`,
  String.raw`^AGENTS\.override\.md$`,
  String.raw`^GEMINI\.md$`,
  String.raw`^\.cursorrules$`,
  String.raw`^\.github/copilot-instructions\.md$`,
  String.raw`^\.github/instructions/.*\.md$`,
  String.raw`^\.github/(agents|skills|prompts)/.*\.md$`,
  String.raw`^\.claude/.*\.md$`,
  String.raw`^\.cursor/rules/.*\.mdc?$`,
  String.raw`^\.agents?/.*\.md$`,
  String.raw`^skills/[^/]+/SKILL\.md$`,
];

export const PATH_RE_SOURCE = String.raw`(?<![\w/@:.-])(?:\./)?((?:[A-Za-z0-9_.][A-Za-z0-9_.-]*/)+[A-Za-z0-9_.][A-Za-z0-9_.-]*\.[A-Za-z0-9]{1,8})(?![\w/])`;

// Qualified names in backticks, such as `DB::IColumn::insert`.
export const SYMBOL_RE_SOURCE = "`((?:[A-Za-z_]\\w*::)+[A-Za-z_]\\w*)(?:\\([^)`]*\\))?`";

export const PLACEHOLDER_PARTS = [
  "bar",
  "baz",
  "example",
  "examples",
  "file",
  "foo",
  "module",
  "my",
  "n",
  "name",
  "nn",
  "path",
  "some",
  "to",
  "xxx",
  "your",
  "yyy",
];

export const PLACEHOLDER_CHARS_SOURCE = "[<>{}$*|]";
export const VERSIONISH_SOURCE = String.raw`^\d+(\.\d+)+$`;

// The index refuses a file over this size (code_ingest_max_file_bytes). A partial
// read would report a path the unread tail still names.
export const MAX_FILE_BYTES = 1_000_000;
export const MAX_INSTRUCTION_FILES = 20;
export const LINE_GUIDANCE = 200;
export const DUPLICATE_MIN_CHARS = 30;

const INSTRUCTION_RE = new RegExp(INSTRUCTION_FILE_PATTERNS.map((pattern) => `(?:${pattern})`).join("|"));
// Python 3's \w is a letter, a number, or an underscore. JavaScript's \w is ASCII,
// so the same pattern string would treat 见src/Missing.cpp as a path.
const PATH_RE = new RegExp(pythonWord(PATH_RE_SOURCE), "u");
const SYMBOL_RE = new RegExp(pythonWord(SYMBOL_RE_SOURCE), "u");
const PLACEHOLDER_PART_SET = new Set(PLACEHOLDER_PARTS);
const PLACEHOLDER_CHARS = new RegExp(PLACEHOLDER_CHARS_SOURCE);
const VERSIONISH = new RegExp(VERSIONISH_SOURCE);
const NAME = /^[A-Za-z0-9_.-]+$/;
const API = "https://api.github.com";
const RAW = "https://raw.githubusercontent.com";
const LINK_MODE = "120000";
const LESSON_URL = "https://loom.clickhouse.com/docs/use-cases/memory-linked-to-code?ref=agents-md-check";

const INPUT_MESSAGE = "Paste a public GitHub repository URL, or owner/name.";
const MISSING_REPO = "That repository is missing or private. This check reads a public GitHub repository.";
const TRUNCATED =
  "This repository is too big for the free check. GitHub cut off the file list, so a path could look missing only because the list dropped the file. ClickHouse Loom indexes the repository and checks the full tree.";

function compareText(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

function pythonWord(source) {
  let out = "";
  let inClass = false;
  for (let index = 0; index < source.length; index += 1) {
    const char = source[index];
    if (char === "\\" && source[index + 1] === "w") {
      out += inClass ? "\\p{L}\\p{N}_" : "[\\p{L}\\p{N}_]";
      index += 1;
      continue;
    }
    if (char === "\\") {
      out += char + (source[index + 1] ?? "");
      index += 1;
      continue;
    }
    if (char === "[") inClass = true;
    else if (char === "]") inClass = false;
    out += char;
  }
  return out;
}

function matches(pattern, text) {
  const flags = pattern.unicode ? "gu" : "g";
  return [...text.matchAll(new RegExp(pattern.source, flags))];
}

export function splitLines(text) {
  if (text === "") return [];
  const lines = text.split(/\r\n|\n|\r/);
  if (/(?:\r\n|\n|\r)$/.test(text)) lines.pop();
  return lines;
}

// posixpath.normpath for the relative paths the scan finds. A leading slash is kept
// only so a value the regex should already have rejected cannot escape the repo.
export function normPath(path) {
  const absolute = path.startsWith("/");
  const parts = [];
  for (const part of path.split("/")) {
    if (part === "" || part === ".") continue;
    if (part === "..") {
      if (parts.length > 0 && parts[parts.length - 1] !== "..") parts.pop();
      else if (!absolute) parts.push("..");
    } else parts.push(part);
  }
  const joined = parts.join("/");
  if (absolute) return joined ? `/${joined}` : "/";
  return joined || ".";
}

function isPlaceholder(path) {
  if (PLACEHOLDER_CHARS.test(path)) return true;
  const parts = path.toLowerCase().split("/");
  if (parts.slice(0, -1).some((part) => PLACEHOLDER_PART_SET.has(part))) return true;
  const file = parts[parts.length - 1];
  const dot = file.lastIndexOf(".");
  const stem = (dot === -1 ? file : file.slice(0, dot)).toLowerCase();
  return PLACEHOLDER_PART_SET.has(stem) || VERSIONISH.test(file);
}

export function isInstructionFile(path) {
  return INSTRUCTION_RE.test(path);
}

export function findInstructionFiles(tree) {
  return [...tree].filter(isInstructionFile).sort(compareText);
}

export function extractRefs(text, symbols = false) {
  const refs = [];
  const seen = new Set();
  let inBlock = false;
  const lines = splitLines(text);
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    if (line.trimStart().startsWith("```")) {
      inBlock = !inBlock;
      continue;
    }
    for (const match of matches(PATH_RE, line)) {
      const value = normPath(match[1]);
      if (value.startsWith("..") || isPlaceholder(value)) continue;
      const key = `path\0${value}`;
      if (seen.has(key)) continue;
      seen.add(key);
      refs.push({ kind: "path", value, line: index + 1, inCodeBlock: inBlock });
    }
    if (!symbols) continue;
    for (const match of matches(SYMBOL_RE, line)) {
      const value = match[1];
      const key = `symbol\0${value}`;
      if (seen.has(key)) continue;
      seen.add(key);
      refs.push({ kind: "symbol", value, line: index + 1, inCodeBlock: inBlock });
    }
  }
  return refs;
}

export function suggestPaths(missing, tree, limit = 3) {
  const base = missing.split("/").pop();
  const cands = [...tree].filter((path) => path.split("/").pop() === base).sort(compareText);
  if (cands.length > limit) {
    const want = missing.split("/");
    // A move can change the first directory and keep the rest, so a match
    // after a mismatch still counts.
    const shared = (path) => {
      const got = path.split("/");
      const length = Math.min(want.length, got.length);
      let count = 0;
      for (let index = 0; index < length; index += 1) {
        if (want[index] === got[index]) count += 1;
      }
      return count;
    };
    cands.sort((a, b) => shared(b) - shared(a) || compareText(a, b));
  }
  return cands.slice(0, limit);
}

function dirname(path) {
  const slash = path.lastIndexOf("/");
  return slash === -1 ? "" : path.slice(0, slash);
}

export function resolvePath(ref, tree, relativeTo = "") {
  if (tree.has(ref)) return ref;
  if (!relativeTo) return null;
  const dir = dirname(relativeTo);
  const joined = normPath(dir ? `${dir}/${ref}` : ref);
  return tree.has(joined) ? joined : null;
}

function topLevelDirs(tree) {
  const top = new Set();
  for (const path of tree) {
    const slash = path.indexOf("/");
    if (slash !== -1) top.add(path.slice(0, slash));
  }
  return top;
}

export function lintText(path, text, tree, symbolExists = null) {
  const paths = tree instanceof Set ? tree : new Set(tree);
  const refs = extractRefs(text, symbolExists != null);
  const top = topLevelDirs(paths);
  const here = dirname(path);
  const kept = [];
  const stale = [];
  for (const ref of refs) {
    if (ref.kind === "path") {
      const first = ref.value.split("/", 1)[0];
      let inRepo = top.has(first);
      if (!inRepo) {
        const local = `${here ? normPath(`${here}/${first}`) : first}/`;
        for (const candidate of paths) {
          if (candidate.startsWith(local)) {
            inRepo = true;
            break;
          }
        }
      }
      if (!inRepo) continue;
      kept.push(ref);
      if (resolvePath(ref.value, paths, path) != null) continue;
      stale.push({ ...ref, suggestions: suggestPaths(ref.value, paths) });
      continue;
    }
    kept.push(ref);
    if (symbolExists != null && Object.hasOwn(symbolExists, ref.value) && !symbolExists[ref.value]) {
      stale.push({ ...ref, suggestions: [] });
    }
  }
  return { path, refs: kept.length, stale };
}

function countPhrase(count, one, many) {
  return `${count} ${count === 1 ? one : many}`;
}

export function omittedLine(count) {
  const files = count === 1 ? "file was" : "files were";
  return `${count} more instruction ${files} not read. This check reads ${MAX_INSTRUCTION_FILES} files.`;
}

export function summaryLine(summary, pathsUnchecked = false) {
  const parts = [countPhrase(summary.files, "file", "files")];
  if (!pathsUnchecked) {
    parts.push(countPhrase(summary.missingPaths, "path that no longer exists", "paths that no longer exist"));
  }
  parts.push(
    countPhrase(summary.overLines, "file over 200 lines", "files over 200 lines"),
    countPhrase(summary.duplicatedLines, "duplicated line", "duplicated lines"),
  );
  return parts.join(", ");
}

export function isClaudeFile(path) {
  return path === "CLAUDE.md" || path.endsWith("/CLAUDE.md");
}

function normalizedLine(line) {
  const text = line.trim().toLowerCase();
  return text.length >= DUPLICATE_MIN_CHARS ? text : "";
}

export function duplicatedAcross(files) {
  const found = new Map();
  for (const file of files) {
    const seen = new Set();
    for (const line of splitLines(file.text)) {
      const key = normalizedLine(line);
      if (!key || seen.has(key)) continue;
      seen.add(key);
      const row = found.get(key) ?? { text: line.trim(), files: [] };
      row.files.push(file.path);
      found.set(key, row);
    }
  }
  return [...found.values()].filter((row) => row.files.length >= 2);
}

export function duplicatedWithin(text, path) {
  const found = new Map();
  for (const line of splitLines(text)) {
    const key = normalizedLine(line);
    if (!key) continue;
    const row = found.get(key) ?? { text: line.trim(), files: [path], count: 0 };
    row.count += 1;
    found.set(key, row);
  }
  return [...found.values()].filter((row) => row.count >= 2);
}

function analyze(path, text, tree) {
  const lines = splitLines(text);
  const report = lintText(path, text, tree);
  const stale = report.stale
    .filter((finding) => finding.kind === "path")
    .map((finding) => ({ ...finding, lineText: lines[finding.line - 1] ?? "" }));
  return {
    path,
    lines: lines.length,
    skipped: "",
    overGuidance: isClaudeFile(path) && lines.length > LINE_GUIDANCE,
    missing: stale,
    symbols: extractRefs(text, true).filter((ref) => ref.kind === "symbol").length,
  };
}

function emptySummary() {
  return { files: 0, missingPaths: 0, overLines: 0, duplicatedLines: 0 };
}

function summarize(files, duplicates) {
  return {
    files: files.length,
    missingPaths: files.reduce((sum, file) => sum + file.missing.length, 0),
    overLines: files.filter((file) => !file.skipped && file.lines > LINE_GUIDANCE).length,
    duplicatedLines: duplicates.length,
  };
}

export function checkPaste(text, fileName = "CLAUDE.md") {
  const path = fileName.trim() || "CLAUDE.md";
  const lines = splitLines(text);
  const duplicates = duplicatedWithin(text, path);
  const file = {
    path,
    lines: lines.length,
    skipped: "",
    overGuidance: isClaudeFile(path) && lines.length > LINE_GUIDANCE,
    missing: [],
    symbols: 0,
  };
  return {
    ok: true,
    report: {
      paste: true,
      pathsUnchecked: true,
      owner: "",
      repo: "",
      branch: "",
      defaultBranch: "",
      omitted: [],
      files: [file],
      duplicates,
      summary: summarize([file], duplicates),
    },
  };
}

export function reportMarkdown(report) {
  const heading = report.paste
    ? `Instruction file check: ${report.files[0]?.path || "pasted file"}`
    : `Instruction file check: ${report.owner}/${report.repo} at ${report.branch}`;
  const lines = [`# ${heading}`, "", summaryLine(report.summary, report.pathsUnchecked), ""];
  if (report.pathsUnchecked) {
    lines.push("Path checks need the repository tree. This file was checked on its own.", "");
  }
  if (report.omitted.length > 0) {
    lines.push(omittedLine(report.omitted.length), "");
  }
  for (const file of report.files) {
    lines.push(`## ${file.path}`, "");
    if (file.skipped) {
      lines.push(`Not read: ${file.skipped}.`, "");
      continue;
    }
    const guidance = file.overGuidance
      ? " Claude Code's docs say to target under 200 lines per CLAUDE.md (https://code.claude.com/docs/en/memory)."
      : file.lines > LINE_GUIDANCE
        ? " The 200 line guidance is for CLAUDE.md."
        : "";
    lines.push(`${file.lines} ${file.lines === 1 ? "line" : "lines"}.${guidance}`, "");
    if (!report.pathsUnchecked && file.missing.length === 0) lines.push("No path in this file is missing.", "");
    for (const finding of file.missing) {
      const block = finding.inCodeBlock ? " (in a code block)" : "";
      lines.push(`- Line ${finding.line}: \`${finding.value}\` no longer exists${block}`);
      if (finding.lineText?.trim()) lines.push(`  ${finding.lineText.trim()}`);
      if (finding.suggestions?.length) lines.push(`  Same name at ${finding.suggestions.join(", ")}`);
    }
    if (file.symbols > 0) {
      const noun = file.symbols === 1 ? "symbol" : "symbols";
      lines.push(
        "",
        `${file.symbols} ${noun} in backticks. These need a code index to check. ClickHouse Loom checks them against the indexed head.`,
      );
    }
    lines.push("");
  }
  if (report.duplicates.length > 0) {
    lines.push("## Duplicated lines", "");
    for (const row of report.duplicates) {
      const where = report.paste ? `repeated ${row.count} times in ${row.files[0]}` : row.files.join(", ");
      lines.push(`- ${row.text}`, `  ${where}`);
    }
    lines.push("");
  }
  lines.push(
    "ClickHouse Loom keeps a lesson tied to the code it names and flags that lesson when the code changes.",
    LESSON_URL,
    "",
  );
  return lines.join("\n");
}

function validName(name) {
  return NAME.test(name) && name !== "." && name !== "..";
}

export function parseRepoInput(raw) {
  const text = String(raw ?? "").trim();
  if (!text) return { error: INPUT_MESSAGE };
  let path = text;
  if (/^[a-z][a-z0-9+.-]*:/i.test(text)) {
    let url;
    try {
      url = new URL(text);
    } catch {
      return { error: INPUT_MESSAGE };
    }
    const host = url.hostname.toLowerCase();
    if (host !== "github.com" && host !== "www.github.com") {
      return { error: "This check only reads a public repository on GitHub." };
    }
    path = url.pathname;
  } else if (text.includes("://") || text.startsWith("git@")) {
    return { error: INPUT_MESSAGE };
  }
  let parts = path
    .replace(/^\/+|\/+$/g, "")
    .split("/")
    .filter(Boolean)
    .map((part) => {
      try {
        return decodeURIComponent(part);
      } catch {
        return part;
      }
    });
  if (parts[0]?.toLowerCase() === "github.com" || parts[0]?.toLowerCase() === "www.github.com") {
    parts = parts.slice(1);
  }
  if (parts.length < 2) return { error: INPUT_MESSAGE };
  const owner = parts[0];
  const repo = parts[1].replace(/\.git$/i, "");
  if (!validName(owner) || !validName(repo)) return { error: INPUT_MESSAGE };
  if (parts.length === 2) return { owner, repo, branch: "" };
  if (parts[2] !== "tree" || parts.length < 4) {
    return { error: "Paste the repository URL. A link to one file is not a repository." };
  }
  const branch = parts.slice(3).join("/");
  if (!branch || branch.split("/").some((part) => part === "" || part === "." || part === "..")) {
    return { error: INPUT_MESSAGE };
  }
  return { owner, repo, branch };
}

const TIMEOUT = { ok: false, kind: "timeout", message: "GitHub did not answer in time. Try again." };

function isAbortError(error) {
  return error?.name === "AbortError" || error?.name === "TimeoutError";
}

async function githubSend(fetchImpl, url, signal, headers) {
  const timeout = AbortSignal.timeout(20_000);
  const combined = signal ? AbortSignal.any([signal, timeout]) : timeout;
  try {
    return { response: await fetchImpl(url, { headers, signal: combined }) };
  } catch (error) {
    if (signal?.aborted) throw error;
    if (timeout.aborted) return { failure: TIMEOUT };
    return {
      failure: {
        ok: false,
        kind: "network",
        message: "The browser could not reach GitHub. Check the connection and try again.",
      },
    };
  }
}

function rateLimit(response) {
  const remaining = response.headers.get("x-ratelimit-remaining");
  if (response.status !== 403 && response.status !== 429) return null;
  if (remaining !== "0") return null;
  const reset = Number(response.headers.get("x-ratelimit-reset"));
  return {
    ok: false,
    kind: "rate_limit",
    message: "GitHub's unauthenticated limit is used up.",
    reset: Number.isFinite(reset) ? reset : null,
  };
}

async function githubJson(fetchImpl, url, signal) {
  const sent = await githubSend(fetchImpl, url, signal, {
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
  });
  if (sent.failure) return sent.failure;
  const limited = rateLimit(sent.response);
  if (limited) return limited;
  let body = null;
  try {
    body = await sent.response.json();
  } catch (error) {
    if (signal?.aborted) throw error;
    if (isAbortError(error)) return TIMEOUT;
    body = null;
  }
  if (!sent.response.ok) {
    const githubMessage = body && typeof body.message === "string" ? body.message : "";
    return {
      ok: false,
      kind: sent.response.status === 404 ? "missing" : "github",
      status: sent.response.status,
      message: githubMessage || `GitHub returned HTTP ${sent.response.status}.`,
    };
  }
  if (body == null || typeof body !== "object") {
    return { ok: false, kind: "github", message: "GitHub's reply could not be read. Try again." };
  }
  return { ok: true, body };
}

async function readCapped(response, maxBytes) {
  const declared = Number(response.headers.get("content-length"));
  if (Number.isFinite(declared) && declared > maxBytes) {
    await response.body?.cancel?.();
    return { tooBig: true };
  }
  if (!response.body?.getReader) {
    const text = await response.text();
    return new TextEncoder().encode(text).length > maxBytes ? { tooBig: true } : { text };
  }
  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      await reader.cancel();
      return { tooBig: true };
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { text: new TextDecoder("utf-8", { fatal: false }).decode(bytes) };
}

function pathInTree(entries, leftover) {
  const prefix = `${leftover}/`;
  return entries.some(
    (entry) => entry && typeof entry.path === "string" && (entry.path === leftover || entry.path.startsWith(prefix)),
  );
}

function rawUrl(owner, repo, branch, path) {
  const file = path.split("/").map(encodeURIComponent).join("/");
  return `${RAW}/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/${encodeURIComponent(branch)}/${file}`;
}

async function mapLimit(items, limit, fn) {
  const results = new Array(items.length);
  let cursor = 0;
  const worker = async () => {
    for (;;) {
      const index = cursor;
      cursor += 1;
      if (index >= items.length) return;
      results[index] = await fn(items[index]);
    }
  };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker));
  return results;
}

export async function checkRepository(input, options = {}) {
  const parsed = parseRepoInput(input);
  if (parsed.error) return { ok: false, kind: "input", message: parsed.error };
  const fetchImpl = options.fetch ?? globalThis.fetch;
  const { signal, onProgress, maxFiles = MAX_INSTRUCTION_FILES, maxBytes = MAX_FILE_BYTES } = options;
  onProgress?.("Reading the repository.");
  const repoUrl = `${API}/repos/${encodeURIComponent(parsed.owner)}/${encodeURIComponent(parsed.repo)}`;
  const repo = await githubJson(fetchImpl, repoUrl, signal);
  if (!repo.ok) {
    if (repo.kind === "missing") return { ok: false, kind: "missing", message: MISSING_REPO };
    return repo;
  }
  if (repo.body?.private) return { ok: false, kind: "missing", message: MISSING_REPO };
  const defaultBranch = repo.body?.default_branch;
  if (typeof defaultBranch !== "string" || defaultBranch === "") {
    return { ok: false, kind: "github", message: "GitHub did not name a branch for this repository." };
  }
  const branch = parsed.branch || defaultBranch;
  // /tree/main/docs is a branch plus a directory. A named ref is tried whole
  // first. The first ref that exists wins: if the rest of the URL is not in
  // that tree, a shorter branch is not used. GitHub would keep release/1.2
  // and ignore a shorter release.
  const segments = branch.split("/");
  let tree = null;
  let resolved = branch;
  for (let length = segments.length; length >= 1; length -= 1) {
    const candidate = segments.slice(0, length).join("/");
    const treeUrl = `${API}/repos/${encodeURIComponent(parsed.owner)}/${encodeURIComponent(parsed.repo)}/git/trees/${encodeURIComponent(candidate)}?recursive=1`;
    const attempt = await githubJson(fetchImpl, treeUrl, signal);
    if (attempt.ok) {
      if (attempt.body?.truncated) return { ok: false, kind: "truncated", message: TRUNCATED };
      const leftover = segments.slice(length).join("/");
      const entries = Array.isArray(attempt.body?.tree) ? attempt.body.tree : [];
      if (leftover && !pathInTree(entries, leftover)) {
        return {
          ok: false,
          kind: "missing",
          message: "That branch was found. The rest of the URL is not in its tree.",
        };
      }
      tree = attempt;
      resolved = candidate;
      break;
    }
    const peel = Boolean(parsed.branch) && attempt.kind === "missing" && length > 1;
    if (!peel) {
      if (attempt.kind === "missing") {
        return { ok: false, kind: "missing", message: "That branch was not found on this repository." };
      }
      return attempt;
    }
  }
  if (!tree) return { ok: false, kind: "missing", message: "That branch was not found on this repository." };
  const entries = Array.isArray(tree.body?.tree) ? tree.body.tree : [];
  const blobs = entries.filter((entry) => entry && entry.type === "blob" && typeof entry.path === "string");
  const paths = new Set(blobs.map((entry) => entry.path));
  const modes = new Map(blobs.map((entry) => [entry.path, String(entry.mode ?? "")]));
  const matched = findInstructionFiles(paths);
  // A root CLAUDE.md is the file a person came to check. Alphabetical order
  // would spend the cap on nested rules and never read it.
  const ordered = [...matched].sort((left, right) => {
    const depth = (path) => path.split("/").length;
    return depth(left) - depth(right) || (left < right ? -1 : left > right ? 1 : 0);
  });
  const chosen = ordered.slice(0, maxFiles);
  const omitted = ordered.slice(maxFiles);
  onProgress?.(chosen.length ? "Reading instruction files." : "No instruction file matched.");
  const fetched = await mapLimit(chosen, 6, async (path) => {
    if (modes.get(path) === LINK_MODE) return { path, skipped: "symbolic link", text: "" };
    const sent = await githubSend(fetchImpl, rawUrl(parsed.owner, parsed.repo, resolved, path), signal);
    if (sent.failure) return { path, failure: sent.failure };
    const limited = rateLimit(sent.response);
    if (limited) return { path, failure: limited };
    if (!sent.response.ok) {
      return { path, skipped: `GitHub returned HTTP ${sent.response.status}`, text: "" };
    }
    let read;
    try {
      read = await readCapped(sent.response, maxBytes);
    } catch (error) {
      if (signal?.aborted) throw error;
      if (isAbortError(error)) return { path, failure: TIMEOUT };
      throw error;
    }
    if (read.tooBig) return { path, skipped: `over ${MAX_FILE_BYTES.toLocaleString("en-US")} bytes`, text: "" };
    return { path, skipped: "", text: read.text };
  });
  const failed = fetched.find((file) => file.failure);
  if (failed) return failed.failure;
  const files = fetched.map((file) => {
    if (file.skipped) {
      return { path: file.path, lines: 0, skipped: file.skipped, overGuidance: false, missing: [], symbols: 0 };
    }
    return analyze(file.path, file.text, paths);
  });
  const duplicates = duplicatedAcross(
    fetched.filter((file) => !file.skipped).map((file) => ({ path: file.path, text: file.text })),
  );
  const summary = files.length ? summarize(files, duplicates) : emptySummary();
  return {
    ok: true,
    report: {
      paste: false,
      pathsUnchecked: false,
      owner: parsed.owner,
      repo: parsed.repo,
      branch: resolved,
      defaultBranch,
      omitted,
      files,
      duplicates,
      summary,
    },
  };
}
