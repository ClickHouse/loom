import { execFileSync } from "node:child_process";

// The rules and refusal text of the code hook, which lib/code-policy.mjs
// applies to every client's calls. Pure functions of what the policy hands in
// (runLocalGrep, the one exception, takes its exec as a parameter), so every
// rule is unit-testable.
//
// An agent spends most of its tokens on reflexive I/O, whole-file reads and
// tree-wide greps, before it thinks. The index already holds every symbol
// with its path, line span, callers and as-of commit, so the shunt redirects
// the BULK reflex to it; anything targeted passes.
//
// A refusal costs the agent a request, so it must hand over what the call was
// after: a read is refused only with the declarations of the lines it asked
// for, a symbol grep only with the one definition the index holds. When the
// index did not answer in full, the call runs. The declarations are the kinds
// code.outline lists by default: functions, methods, classes, structs and the
// units of tests, build files and SQL. An interface, type alias, enum or
// constant is not among them, and the refusal says so.
//
// The index describes merged code at its as-of commit. A file the checkout
// modified or git does not track always passes: only the working tree can
// answer for it (blast radius covers the diff after an edit).
//
// Shell parsing lives in shell-command.mjs, accounting in shunt-ledger.mjs,
// which repository the checkout is in repo-scope.mjs, the closed sets the
// verdicts name in code-contract.mjs, the GitHub issue search in
// tracker-shunt.mjs.

export const DEFAULT_MAX_LINES = 800;

// Read-window cap. A RANGED read (offset/limit given) of an indexed,
// unmodified file whose span is longer than this many lines is refused with
// the declarations in its lines; 0 = off, the default until a bench sets one.
// The cap has a per-session, per-file budget so a model that insists is never
// denied the same file forever.
export const DEFAULT_READ_CAP = 0;
export const READ_CAP_DENIALS_PER_FILE = 2;

// The token budget of the code.outline call behind a read refusal: the
// refusal carries every declaration of the lines asked for, so a file whose
// outline does not fit is read, not refused. Measured on 301 files over 800
// lines of a large C++ repository, an outline costs a median 2.2 budgeted
// tokens per file line and its lines in the refusal 1.9 characters per
// budgeted token: 4000 held the outline of 62% of those files, and the
// longest refusal was 8,400 characters. That is a measurement, not a limit:
// the server counts an entry at a quarter of its JSON length, so long
// signatures make a longer refusal.
export const DEFAULT_OUTLINE_BUDGET = 4000;

const BINARY_EXT = new Set([
  ".png",
  ".jpg",
  ".jpeg",
  ".gif",
  ".webp",
  ".pdf",
  ".ico",
  ".zip",
  ".gz",
  ".tar",
  ".parquet",
  ".bin",
  ".so",
  ".dylib",
  ".a",
  ".o",
  ".wasm",
  ".woff",
  ".woff2",
  ".ttf",
]);

/** owner/name from any git remote URL shape, lower-cased, without a trailing
 *  `/` or `.git`; "" if unparseable. */
export function repoSlug(remoteUrl) {
  const u = String(remoteUrl || "")
    .trim()
    .replace(/\/+$/, "")
    .replace(/\.git$/, "");
  const m = u.match(/[:/]([^/:]+)\/([^/]+)$/);
  return m ? `${m[1]}/${m[2]}`.toLowerCase() : "";
}

/** Is `rel` inside (or an ancestor of) one of the indexed path prefixes? */
export function underPrefixes(rel, prefixes) {
  if (!prefixes || prefixes.length === 0) return true;
  if (rel === "" || rel === ".") return true; // repo root scope covers them all
  const p = rel.endsWith("/") ? rel : rel + "/";
  return prefixes.some((pre) => p.startsWith(pre) || pre.startsWith(p));
}

export function looksBinary(rel) {
  const dot = rel.lastIndexOf(".");
  return dot >= 0 && BINARY_EXT.has(rel.slice(dot).toLowerCase());
}

// A grep whose pattern names one symbol is a symbol lookup: the index is
// asked once per symbol per session, and the grep is denied with its answer.
export const SYMBOL_GREP_DENIALS_PER_SYMBOL = 1;

/** The symbol a grep pattern names, or "": a `Class::method` path, or a
 *  mixed-case / snake_case identifier of eight or more characters with a
 *  lowercase letter (an ALL_CAPS constant or a short word is a string, not a
 *  symbol). Anchors, `\\b`, quotes and a trailing `(` are stripped first. */
export function symbolInPattern(pattern) {
  let q = String(pattern || "").trim();
  q = q
    .replace(/^["']|["']$/g, "")
    .replace(/^\^/, "")
    .replace(/\$$/, "");
  q = q
    .replace(/^\\b/, "")
    .replace(/\\b$/, "")
    .replace(/\\?\($/, "")
    .trim();
  if (!/^[A-Za-z_][A-Za-z0-9_]*(?:::~?[A-Za-z_][A-Za-z0-9_]*)*$/.test(q)) return "";
  if (q.includes("::")) return q;
  if (q.length >= 8 && /[a-z]/.test(q) && (/[a-z][A-Z]/.test(q) || q.includes("_"))) return q;
  return "";
}

/** Has this session already denied `rel` READ_CAP_DENIALS_PER_FILE times?
 *  `counts` is the per-session map {rel: denials} the hook keeps on disk;
 *  anything unreadable counts as zero (fail-open). */
export function capBudgetSpent(counts, rel, perFile = READ_CAP_DENIALS_PER_FILE) {
  const n = Number(counts && typeof counts === "object" ? counts[rel] : 0);
  return Number.isFinite(n) && n >= perFile;
}

/** The counts map after one more denial of `rel` (a new object). */
export function spendCapBudget(counts, rel) {
  const base = counts && typeof counts === "object" ? counts : {};
  const n = Number(base[rel]);
  return { ...base, [rel]: (Number.isFinite(n) && n > 0 ? n : 0) + 1 };
}

/** The ranged-read verdict under the read-window cap, or null when the cap
 *  does not apply (off, whole-file read, span within the cap, unknown length).
 *  Rule order: a modified or untracked file is never capped — the index
 *  cannot describe it, so the read is the only way to the truth. */
function classifyRangedRead(ctx) {
  const cap = Number(ctx.readCap ?? DEFAULT_READ_CAP);
  if (!(cap > 0)) return null;
  const { rel, prefixes, modified } = ctx;
  if (looksBinary(rel) || !underPrefixes(rel, prefixes) || modified) return null;
  const span = readSpan(ctx);
  if (!span.start || span.end - span.start + 1 <= cap) return null;
  if (capBudgetSpent(ctx.capCounts, rel)) return { deny: null, reason: "cap_spent" };
  return { deny: denyCapText(ctx, span, cap), reason: "hit", capped: true };
}

/**
 * Classify a Read call. `ctx` = {rel, prefixes, lineCount, modified, offset, limit,
 * readCap, capCounts, declarations}. `declarations` are the index's, for the
 * lines asked for (declarationsInSpan); the denial text lists them. The hook
 * asks for them once the verdict is a hit and refuses only when it holds them.
 * `modified` may be a boolean or the git
 * status class ("modified" | "untracked"). Returns {deny, reason}: deny is the
 * denial text (null on a pass), reason is "hit" for a deny and one of
 * RAN_LOCALLY_REASONS (lib/code-contract.mjs) for a pass; a hit under the read-window cap also carries
 * `capped: true`. Rule ORDER is the attribution: a targeted read of a
 * modified file is targeted_span, a whole-file read of one is `modified`;
 * a ranged read over `readCap` lines of an indexed, unmodified file is a hit
 * until the file's denial budget is spent, then `cap_spent`.
 */
export function classifyRead(ctx, maxLines = DEFAULT_MAX_LINES) {
  const { rel, prefixes, lineCount, modified } = ctx;
  const pass = (reason) => ({ deny: null, reason });
  if (rel == null || rel === "") return pass("not_indexed");
  if (ctx.offset != null || ctx.limit != null) {
    // A ranged read has a window too. `capped: true` on the
    // verdict tells the hook to spend one of the file's denials.
    return classifyRangedRead(ctx) || pass("targeted_span");
  }
  if (looksBinary(rel)) return pass("binary");
  if (!underPrefixes(rel, prefixes)) return pass("not_indexed"); // nothing better to offer
  if (modified) return pass(modified === "untracked" ? "untracked" : "modified");
  if (!(lineCount > maxLines)) return pass("under_max_lines");
  return { deny: denyReadText(ctx), reason: "hit" };
}

/** The redirect names the repository's own namespace so the
 *  substituted call lands on THIS index, not the deployment default. */
function scopeSentence(ctx) {
  if (!ctx || !ctx.namespace) return "";
  return ` Pass namespace: "${ctx.namespace}" on that call — this checkout's index.`;
}

/** The outline entries a read of `span` would show: the declarations that
 *  overlap it, in source order. [] when `outline` (a code.outline answer) does
 *  not hold them all: nothing indexed for the file, or a list its budget cut
 *  at or before the span's last line. */
export function declarationsInSpan(outline, span) {
  const entries = (Array.isArray(outline?.entries) ? outline.entries : []).filter(
    (e) => e && e.qualified_name && e.start_line > 0,
  );
  if (!entries.length || !span?.start) return [];
  if (Number(outline.elided) > 0 && entries[entries.length - 1].start_line <= span.end) return [];
  return entries.filter((e) => e.start_line <= span.end && Math.max(e.end_line || 0, e.start_line) >= span.start);
}

/** One line per declaration: its lines, its qualified name, its header. */
function declarationLines(declarations) {
  return (Array.isArray(declarations) ? declarations : [])
    .map((e) => {
      const header = String(e.signature || "")
        .replace(/\s+/g, " ")
        .trim();
      return `${e.start_line}-${e.end_line || e.start_line} ${e.qualified_name}${header ? ` ${header}` : ""}`;
    })
    .join("\n");
}

// What a read refusal's list holds, said in the refusal: code.outline's default kinds.
const OUTLINE_COLUMNS =
  "(lines, qualified name, header; it lists functions, methods, classes and structs, " +
  "not interfaces, type aliases, enums or constants)";

const READ_DIRECTLY = "Uncommitted edits are invisible to the index: if you changed this file, read it directly.";

function denyCapText(ctx, span, cap) {
  const { rel } = ctx;
  const n = span.end - span.start + 1;
  return (
    `loom-code-shunt: Read of ${rel} lines ${span.start}-${span.end} is ${n} lines, over the ` +
    `${cap}-line read window, and the file is in loom's code index` +
    `${ctx.asOf ? ` (as of ${ctx.asOf.slice(0, 12)})` : ""}. The index's outline of those lines ` +
    `${OUTLINE_COLUMNS}:\n${declarationLines(ctx.declarations)}\n` +
    `Read the ones you need, at most ${cap} lines at a time, or call loom_code_symbol ` +
    `name=<qualified name> for one definition with its callers. ${READ_DIRECTLY}` +
    scopeSentence(ctx)
  );
}

function denyReadText(ctx) {
  const { rel, lineCount } = ctx;
  return (
    `loom-code-shunt: ${rel} is ${lineCount} lines and is in loom's code index` +
    `${ctx.asOf ? ` (as of ${ctx.asOf.slice(0, 12)})` : ""}. The index's outline of it ` +
    `${OUTLINE_COLUMNS}:\n${declarationLines(ctx.declarations)}\n` +
    `Read the lines you need (a ranged read passes this hook), or call loom_code_symbol ` +
    `name=<qualified name> for one definition with its callers. ${READ_DIRECTLY}` +
    scopeSentence(ctx)
  );
}

/**
 * Classify a Grep call. `ctx` = {rel (of the search root), isFile, prefixes, pattern,
 * symbol, symbolBudgetSpent, answer}. Returns {deny, reason} like classifyRead; a
 * root outside the repo is `not_indexed` (the hook does not log it — nothing
 * indexed was in play). A symbol hit names `symbol`; its text carries `answer`,
 * the index's definition (wholeSymbolAnswer), which the hook asks for and
 * without which it lets the grep run.
 */
export function classifyGrep(ctx) {
  const { rel, isFile, prefixes } = ctx;
  const pass = (reason) => ({ deny: null, reason });
  if (rel == null) return pass("not_indexed"); // outside the repo
  if (isFile) {
    if (ctx.modified) return pass(ctx.modified === "untracked" ? "untracked" : "modified");
    // A single-file grep for one symbol is a symbol lookup.
    if (ctx.symbol && underPrefixes(rel, prefixes)) {
      if (ctx.symbolBudgetSpent) return pass("symbol_grep_spent");
      return { deny: denySymbolGrepWithAnswer(ctx, ctx.answer || ""), reason: "hit", symbol: ctx.symbol };
    }
    return pass("single_file_grep");
  }
  if (!underPrefixes(rel, prefixes)) return pass("not_indexed");
  // A list of files or of counts is the cheap way to locate code.
  if (ctx.outputMode && ctx.outputMode !== "content") return pass("file_list_grep");
  // Matching lines pass too: measured in paired agent runs, a tree-wide content grep
  // returned a median ~500 tokens, and its redirect cost a turn plus a code.grep
  // answer about twice that size.
  return pass("tree_content_grep");
}

/** The local-first switch, OFF by default and
 *  the shunt's only opt-out short of LOOM_CODE_SHUNT=off.
 *  `LOOM_CODE_LOCAL_FIRST=on` (or the plugin's `local_first` option, which
 *  Claude Code exports as CLAUDE_PLUGIN_OPTION_LOCAL_FIRST) says "I work from
 *  my local tree": the shunt stands down entirely, whatever the commits. */
export function localFirstOn(env = process.env) {
  const v = String(env.LOOM_CODE_LOCAL_FIRST || env.CLAUDE_PLUGIN_OPTION_LOCAL_FIRST || "")
    .trim()
    .toLowerCase();
  return v === "on" || v === "true" || v === "1" || v === "yes";
}

/** The index's answer to "where is this symbol defined".
 *  `result` is a code.symbol response; `asOf` the indexed commit the
 *  session-start cache recorded (information, never a condition). "" when
 *  the index has no definition.
 *  `localGrep` / `dirtyFiles`: the caller's own lines from named files it has
 *  modified, the one thing the index cannot know. */
export function symbolAnswerText(result, { asOf = "", namespace = "", localGrep = "", dirtyFiles = [] } = {}) {
  const defs = Array.isArray(result?.definitions) ? result.definitions : [];
  const d = defs.find((x) => x && x.path && x.start_line);
  if (!d) return "";
  const at = String(asOf || "").slice(0, 9);
  const span = d.end_line && d.end_line !== d.start_line ? `${d.start_line}-${d.end_line}` : `${d.start_line}`;
  const where = [`${namespace || "index"}${at ? ` @ ${at}` : ""}`, d.tier ? `${d.tier} tier` : ""]
    .filter(Boolean)
    .join(", ");
  let text =
    `Index answer: ${d.symbol || "the symbol"} is defined at ${d.path}:${span} (${where})` +
    `${defs.length > 1 ? `; ${defs.length - 1} more definition(s) — call loom_code_symbol for all` : ""}.`;
  if (localGrep) {
    const changed = dirtyFiles.length ? dirtyFiles.join(", ") : "the files you named";
    text += ` You have local changes in ${changed}; your lines from there follow, so no grep is needed:\n${localGrep}`;
  }
  return text;
}

/** The symbol answer a refusal may carry, or "" when it is not whole: the
 *  index holds exactly one definition (several are a choice the caller's own
 *  grep settles), and the caller's lines from modified files all fit
 *  (`localGrep` is null when they do not). */
export function wholeSymbolAnswer(result, opts = {}) {
  const defs = Array.isArray(result?.definitions) ? result.definitions : [];
  return defs.length === 1 && opts.localGrep !== null ? symbolAnswerText(result, opts) : "";
}

/** The grep the model asked for, run by the hook over the named files the
 *  caller has modified. `files` are the paths the model named; `grep` runs
 *  directly, no shell, with the loom grep shim switched off so a shim on
 *  PATH cannot call back into Loom. Fixed-string match on the pattern; ""
 *  on no match, error or timeout. */
export function runLocalGrep(cwd, pattern, files, { exec = execFileSync, timeoutMs = 2000, env = process.env } = {}) {
  const names = (Array.isArray(files) ? files : []).map((f) => String(f || "")).filter(Boolean);
  if (!pattern || !names.length) return "";
  try {
    return String(
      exec("grep", ["-n", "-F", "--", String(pattern), ...names], {
        cwd,
        env: { ...env, LOOM_GREP_SHIM: "off" },
        encoding: "utf8",
        timeout: timeoutMs,
        maxBuffer: 256 * 1024,
        stdio: ["ignore", "pipe", "ignore"],
        windowsHide: true,
      }) || "",
    );
  } catch {
    return ""; // exit 1 = no match; anything else reads as no lines
  }
}

/** The local grep's lines with the command and HEAD named; "" for no lines,
 *  null when they exceed `maxLines` or `maxChars`: a cut list is not the
 *  grep's answer, so the caller lets the grep run. */
export function localGrepText(output, { pattern = "", files = [], head = "", maxLines = 12, maxChars = 1500 } = {}) {
  const lines = String(output || "")
    .split("\n")
    .filter(Boolean);
  if (!lines.length) return "";
  const body = lines.join("\n");
  if (lines.length > maxLines || body.length > maxChars) return null;
  const cmd = `grep -n ${JSON.stringify(String(pattern))} ${files.join(" ")}`.trim();
  return `${cmd}${head ? ` (HEAD ${String(head).slice(0, 9)})` : ""}:\n${body}`;
}

/** The symbol-grep denial: the index's answer first, the callers pointer,
 *  the scope — no round trip left for the model to make. */
export function denySymbolGrepWithAnswer(ctx, answer) {
  const { pattern, symbol } = ctx;
  return (
    `loom-code-shunt: ${JSON.stringify(String(pattern))} names a symbol. ${answer}${answer.includes("\n") ? "\n" : " "}` +
    `For its callers call loom_code_symbol name=${JSON.stringify(String(symbol))}: its lead counts the callers and lists the first three; loom_code_callers for all or more hops.` +
    scopeSentence(ctx)
  );
}

/** Claude Code's Read returns this many lines when `limit` is omitted. */
export const DEFAULT_READ_LIMIT = 2000;

/** The 1-based line span a Read covers: whole file when offset/limit are
 *  absent, else offset..offset+limit-1 clipped to the file (limit defaults to
 *  Claude Code's 2000). {start:0,end:0} when the file's length is unknown. */
export function readSpan({ lineCount, offset, limit }) {
  const n = Number(lineCount);
  if (!Number.isFinite(n) || n <= 0) return { start: 0, end: 0 };
  const start = Math.max(1, Math.floor(Number(offset) || 1));
  const want = limit != null && Number(limit) > 0 ? Math.floor(Number(limit)) : DEFAULT_READ_LIMIT;
  const end = Math.min(n, start + want - 1);
  return end >= start ? { start, end } : { start: 0, end: 0 };
}
