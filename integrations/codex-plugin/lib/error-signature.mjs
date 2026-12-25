// What a failed shell command failed with, read from the hook's payload alone: the program
// and subcommand that failed, the lines of its output that say what the environment lacks,
// and what those lines name (a port, a package, a variable, an error code).
// lib/error-recall.mjs searches memory with it and shows a record only when the record
// names one of these too. Nothing is sent, and no file is read but the saved token, which
// is redacted from the output.
//
// A failure that is no environment error (a failed assertion, an exit code alone) is
// nothing here: a stored fix for it would be a guess. Of the command itself only the
// program and its subcommand are read, never an operand.

import { createHash } from "node:crypto";
import { basename } from "node:path";
import { runsPluginListing } from "./after-tool.mjs";
import { withoutBodies, withoutComments } from "./command-flags.mjs";
import { redactTail } from "./loom-client.mjs";
import {
  commandText,
  gitCall,
  joinedLines,
  listParts,
  programWords,
  readsOnly,
  splitOutsideQuotes,
} from "./shell-command.mjs";
import { visibleOutput } from "./test-report.mjs";

/** The end of the output that is read, the search text and one line of it, in characters. */
export const OUTPUT_CHARS = 4000;
export const QUERY_CHARS = 400;
const LINE_CHARS = 300;
/** The lines of the output that go into the search text. */
const ERROR_LINES = 3;

const words = (s) => new Set(s.split(" "));
// What sets a command up or closes a shell block: never what failed.
const SETS_UP = words("cd export source . set echo true sleep mkdir exit for case fi done esac");
const SUBCOMMANDS = words(
  "make npm pnpm yarn bun docker podman kubectl helm cargo go pip pip3 uv poetry gh terraform gradle mvn just task " +
    "bundle rails composer dotnet alembic brew apt apt-get systemctl aws gcloud",
);
// Their `run <script>` is two words; another program's `run` is followed by an operand.
const RUN_NAMES = words("npm pnpm yarn bun composer");
const VALUE_FLAGS = words(
  "-C --prefix --cwd --dir --directory -F --filter -w --workspace -n --namespace -f --file --context --kubeconfig -p " +
    "--project --project-name --project-directory --manifest-path -c --config -H --host --profile --region -R --repo",
);
const SCRIPT = /^[\w./~@+-]+\.(?:sh|bash|py|[cm]?js|ts|rb|pl|php)$/;
// What stands before the program in one part of a command, and after its last word.
const PART_EDGES = /^(?:[({!\s]+|(?:if|then|else|do|while|until)\s+)+|[)}\s]+$/g;

/** `command` without its here-document bodies and comments, each substitution as `$`: what
 *  they hold would read as a program. "" for a command that is not read, such as one with
 *  an escaped quote or separator, which the parsers would take for a real one. */
function commandsAlone(command) {
  let text = withoutBodies(joinedLines(command));
  if (text === null) return "";
  text = withoutComments(text);
  for (let before = ""; before !== text; ) {
    before = text;
    text = text.replace(/\$\([^()]*\)|`[^`]*`/g, "$$");
  }
  return /\$\(|`|\\["';&|]/.test(text) ? "" : text;
}

/** `list` from the program that `sudo`, `env` or `timeout` starts, unless they have an option. */
function unwrapped(list) {
  const at = { sudo: 1, env: list.findIndex((w, i) => i && !/^\w+=/.test(w)), timeout: 2 }[list[0]];
  return at > 0 && list[at] && !list.slice(1, at + 1).some((w) => w.startsWith("-")) ? list.slice(at) : list;
}

/** The first word that is no option, assignment or option's value, and the words after it;
 *  "" after an option that may take the next word as its value. */
function firstWord(list) {
  for (let i = 0; i < list.length; i += 1) {
    // A job count may stand apart (`-j 4`) or be a substitution (`-j$(nproc)`).
    if (VALUE_FLAGS.has(list[i]) || (list[i] === "-j" && /^[\d$]/.test(list[i + 1]))) i += 1;
    else if (!/^\w+=|^--?[\w-]+=|^-j[\d$]*$/.test(list[i])) {
      return /^[a-z][\w:.-]{0,40}$/i.test(list[i]) ? [list[i], list.slice(i + 1)] : ["", []];
    }
  }
  return ["", []];
}

/** What one part of a command runs, `{ program, sub }`; null for set-up or a read. */
function runs(part) {
  const stage = splitOutsideQuotes(part.replace(PART_EDGES, ""), ["|"]).find((s) => s.trim() && !readsOnly(s));
  let [program = "", ...rest] = stage ? unwrapped(programWords(stage)) : [];
  program = basename(program);
  if (!/^[\w.+-]{1,40}$/.test(program) || SETS_UP.has(program)) return null;
  if (/^python[\d.]*$/.test(program) && rest[0] === "-m" && /^[\w.]+$/.test(rest[1] || "")) [, program, ...rest] = rest;
  if (/^(?:node|bash|sh|zsh|ruby|python[\d.]*)$/.test(program)) {
    const script = rest.find((w) => !w.startsWith("-")) || "";
    return { program: SCRIPT.test(script) ? basename(script) : program, sub: "" };
  }
  if (program === "git") return { program, sub: /^[a-z][\w-]{0,40}$/.exec(gitCall(stage)?.sub ?? "")?.[0] || "" };
  if (program === "docker" && rest[0] === "compose") [program, rest] = ["docker compose", rest.slice(1)];
  else if (!SUBCOMMANDS.has(program)) return { program, sub: "" };
  const [sub, after] = firstWord(rest);
  if (sub !== "run" && sub !== "exec") return { program, sub };
  const script = sub === "run" && RUN_NAMES.has(program) ? firstWord(after)[0] : "";
  return { program, sub: script && `run ${script}` };
}

/** What each part of `command` runs, `{ program, sub }`, in their order. */
export const commandsRun = (command) =>
  listParts(commandsAlone(command))
    .map(({ part }) => runs(part))
    .filter(Boolean);

// A program that takes a subcommand, named in prose, and the words after it: `make test` of
// "run make test, then push".
const NAMED = new RegExp(
  String.raw`(?<![\w./@-])(${[...SUBCOMMANDS, "git"].join("|")})(?=((?: (?:[\w@%+=:/~$-]|\.(?=\w))+){1,8}))`,
  "g",
);

/** The commands that `text` names, in its prose or its code, as commandsRun answers them. */
export const commandsNamed = (text) =>
  [...text.matchAll(NAMED)].map(([, program, rest]) => runs(program + rest)).filter(Boolean);

/** Whether `line` names the program and the last word of its subcommand. */
const tells = (line, { program, sub }) => {
  const named = line.split(/[^\w.-]+/);
  return [...program.split(" "), sub.split(" ").at(-1)].every((w) => !w || named.includes(w));
};

/** What failed, `{ program, sub }`, each "" where it is not known: of a command's list the
 *  part after the last `;`, `||` or line end; of parts joined by `&&` the one that a line of
 *  the output names, else only the program they share. */
export function failedCommand(command, lines = []) {
  let chain = [];
  let cut = false;
  for (const { part, sep } of listParts(commandsAlone(command))) {
    cut ||= sep !== "" && sep !== "&&";
    const found = runs(part);
    if (!found) continue;
    chain = cut ? [found] : [...chain, found];
    cut = false;
  }
  if (chain.length < 2) return chain[0] || { program: "", sub: "" };
  const named = chain.filter((c) => lines.some((line) => tells(line, c)));
  if (named.length === 1) return named[0];
  return { program: chain.every((c) => c.program === chain[0].program) ? chain[0].program : "", sub: "" };
}

// The `E1102 10:11:02` that opens a klog line is a day, no code.
const CODE = /\b(?:TS|E|F|P|ORA-)\d{4,5}\b(?! \d\d:)|\bCode: \d{2,4}\b|(?<=\bSQLSTATE\W{1,2})[0-9A-Z]{5}\b/;
// The kinds of environment error, the most telling first; no other failure is looked up.
const KINDS = [
  /address already in use|EADDRINUSE|port (?:\d{2,5} )?is (?:already )?(?:in use|allocated)/i,
  /connection refused|ECONNREFUSED|(?:could|can) ?not connect|failed to connect/i,
  /command not found|is not recognized as|executable file not found|: not found$|no such command|unknown (?:sub)?command/i,
  /ModuleNotFoundError|No module named|Cannot find (?:module|package)|unresolved import|no required module provides/i,
  /unbound variable|KeyError: '[A-Z][A-Z0-9_]+'|\b(?!ERR_)[A-Z][A-Z0-9]*_[A-Z0-9_]+\b.{0,40}(?:not set|unset|missing|required|undefined)|[Mm]issing (?:required )?environment variable/,
  /permission denied|EACCES|operation not permitted/i,
  /requires? (?:a (?:different )?)?(?:python|node|version)|unsupported engine|version .{0,40}(?:mismatch|not supported|too old)|incompatible (?:architecture|version|with(?! supertype))/i,
  /no such file or directory|ENOENT/i,
  CODE,
];
const SOURCE_FILE =
  "c|cc|cpp|cs|cxx|dart|exs?|go|h|hh|hpp|java|[cm]?[jt]sx?|kts?|lua|php|py|rb|rs|scala|sh|sql|svelte|swift|vue|ya?ml";
// `port 9000`, Python's `('127.0.0.1', 9000)` or `:9000`, but no line or column of a file
// (`app.py:1204`, `a.css:1:48213`), and in brackets no process id, date or part of an address
// (`[1234:1234:1102/…]`, `[2001:db8::1234]`). `::1:9000` is an address with its port.
const PORT = new RegExp(
  String.raw`\bport[ :=]+(\d{2,5})\b|\(['"][\w.:-]*['"], (\d{2,5})\b|` +
    String.raw`(?<!\.(?:${SOURCE_FILE})|\.[a-z]\w*:\d+|\[\d[\da-f:]*):(\d{4,5})\b`,
  "gi",
);
// What an error line names, by kind. A name before `: not found` holds a letter (no `404`),
// and in zsh's `command not found: x` it is the word after. Node's `ERR_…` names the class
// of an error, no variable.
const NAMES = [
  ["port", PORT],
  [
    "package",
    /(?:No module named|Cannot find (?:module|package)|unresolved import|no required module provides package)[ :=]*['"`]?(@?\w[\w./@:-]*)/gi,
  ],
  [
    "package",
    /(?:^|[\s:])(\d*[a-z][\w.-]*): (?:command )?not found\b(?!: )|command not found: ([\w.-]+)|"([\w.-]+)": executable file not found|'([\w.-]+)' is not recognized as/gim,
  ],
  ["error code", new RegExp(CODE, "g")],
  ["variable", /\b(?!ERR_)[A-Z][A-Z0-9]*_[A-Z0-9_]*[A-Z0-9]\b/g],
];
const ANSI = /\u001b\[[0-9;?]*[ -/]*[@-~]/g;

/** `line` without what differs between two runs of one failure: ids, paths and numbers. */
export const shape = (line) =>
  line
    .toLowerCase()
    .replace(/\b[0-9a-f]{8}-[0-9a-f-]{27}\b|\b(?=[0-9a-f]*\d)[0-9a-f]{7,64}\b/g, "#")
    .replace(/(?:[a-z]:)?(?:[\w.@~+-]*[\\/])+[\w.@+-]*/g, "/")
    .replace(/\d+/g, "#")
    .replace(/\s+/g, " ")
    .slice(0, 200);

/** What the error `lines` of the command `what` name, `{ kind, text }` each, the most
 *  specific first. The code beside a package (`TS2307`, `E0432`) names the class of the
 *  error, which every missing package has, and is left out. Lines that name nothing leave
 *  the command, with the kind of `error` they are: every note about `make test` names that
 *  command, and few are about this failure. A program alone (`pytest`) names too much: a
 *  `command` is a program with its subcommand, or a script. */
function tokensOf({ program, sub }, lines, error) {
  const text = lines.join("\n");
  const found = new Map();
  for (const [kind, names] of NAMES) {
    for (const m of text.matchAll(names)) {
      const name = (m.slice(1).find(Boolean) ?? m[0]).replace(/[.,:]+$/, "");
      found.set(`${kind} ${name}`, { kind, text: name });
    }
  }
  const named = [...found.values()];
  if (named.some((t) => t.kind === "package")) return named.filter((t) => t.kind !== "error code");
  if (named.length) return named;
  return sub || SCRIPT.test(program)
    ? [{ kind: "command", text: [program, sub].filter(Boolean).join(" "), error }]
    : [];
}

/** What to ask memory about the failed shell call of `payload`: `signature`, the same for
 *  the same failure at other lines, paths and ids, and another one for another port or
 *  name; `query`, the search text; `cause`, the program and its subcommand; and `tokens`,
 *  what a record has to name one of. null for a call that is not looked up: interrupted,
 *  one that only reads, no environment error, or one that names nothing. */
export function errorAsk(payload) {
  const command = commandText(payload.tool_input);
  if (!command || payload.is_interrupt || readsOnly(command) || runsPluginListing(payload.tool_input)) return null;
  // redactTail returns a text within its margin whole: the slice sets the bound.
  const output = redactTail(visibleOutput(payload), OUTPUT_CHARS).slice(-OUTPUT_CHARS).replace(ANSI, "");
  const lines = output
    .split(/\r?\n/)
    .map((line) => line.trim().slice(0, LINE_CHARS))
    .filter((line) => line && !/^Exit code \d+$/i.test(line));
  const kind = KINDS.find((k) => lines.some((line) => k.test(line)));
  if (!kind) return null;
  const errors = [...new Set(lines.filter((line) => kind.test(line)))].slice(0, ERROR_LINES);
  const what = failedCommand(command, lines);
  const tokens = tokensOf(what, errors, kind);
  if (!tokens.length) return null;
  const cause = [what.program, what.sub].filter(Boolean).join(" ").slice(0, 80);
  const query = [cause, ...errors].filter(Boolean).join("\n").slice(0, QUERY_CHARS);
  const signature = createHash("sha1")
    .update([cause, shape(errors[0]), ...tokens.map((t) => `${t.kind} ${t.text}`)].join("\n"))
    .digest("hex")
    .slice(0, 12);
  return { signature, query, cause, tokens };
}

// How a note says where a missing package comes from. One that only uses the package's name
// is about something else.
const SUPPLIES =
  /\b(?:install|sync|fetch|download|publish|private|extras?\b|depend|missing|virtualenv|venv\b|rebuild)|\b(?:npm|pnpm|yarn|bun|uv|poetry|cargo|go) (?:add|ci|get|i)\b|\bPATH\b|not found|no module/i;

/** Whether `text` names `token` as a word of its own, a package with where it comes from
 *  (SUPPLIES) and a command with the same kind of error. A number of two or three digits,
 *  or one that reads as a year, is a port only where the text says so; a package whose name
 *  is a plain word (`click`) is one only in quotes or after an install verb. */
export function namesToken(text, { kind, text: word, error }) {
  if ((kind === "package" && !SUPPLIES.test(text)) || (error && !error.test(text))) return false;
  let lead = kind === "package" ? "(?<![\\p{L}\\p{N}_./-])" : "(?<![\\p{L}\\p{N}_-])";
  if (kind === "port" && word.length < 4) lead = "\\bport[ :=]+";
  else if (kind === "port" && /^(?:19|20)\d\d$/.test(word)) lead = "(?:\\bport[ :=]+|:)";
  else if (kind === "package" && /^[a-z]+$/i.test(word)) {
    const verbs = "install|import|require|package|module|npm i|(?:uv|poetry|yarn|pnpm|bun|cargo) add";
    lead = `(?:[\`'"]|\\b(?:${verbs}) (?:-\\S+ )*)`;
  }
  const name = word.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  // `vite.config.ts` and `make test:unit` name something else.
  const goesOn = kind === "package" ? "[.:/]" : ":";
  return new RegExp(`${lead}${name}(?![\\p{L}\\p{N}_-]|${goesOn}[\\p{L}\\p{N}])`, "iu").test(text);
}
