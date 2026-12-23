// Replays recall through the plugin's shipped hooks: two scripted sessions by mode, and the
// labelled failed commands of ../fixtures/error-recall.json, each a session of its own. The
// measures are the packs asked for, the characters and records added, and whether a failure
// brought its stored fix. Over the stub server, ../recall-replay.test.mjs asserts SESSION_GATES
// and failures.test.mjs FAILURE_GATES.
//
//   node tests/replay/run.mjs
//   LOOM_API_KEY=<token> node tests/replay/run.mjs --server <url> [--seed]
//
// With `--server` that server answers each recall, else the stub. The stub answers a failure
// without a fix at full confidence, so the hook's rule alone keeps a wrong note out. It ranks
// the stored fixes by shared words and can abstain, so a missed fix can be the stub's own.
// `--seed` first saves the notes in two new namespaces, whose names it prints and which it
// leaves on the server; without it LOOM_NAMESPACE names the first of an earlier run. Prints
// one JSON object on stdout and a table on stderr. Exits 0 when every gate holds, 1 when one
// does not, and 2, with no numbers, when the run is not valid: a hook failed, or the server
// refused a recall, answered it in part or answered too late.
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";

import { errorAsk } from "../../lib/error-signature.mjs";
import { decodeTokenClaims, okBody, postBoundedResult } from "../../lib/loom-client.mjs";
import { recallCounts } from "../../lib/recall-gate.mjs";
import { readLog } from "../../lib/session-log.mjs";
import { cleanedUp, openSession } from "../hook-session.mjs";
import { withTmpdir } from "../host-env.mjs";
import { recalledKeys } from "../recalled-block.mjs";
import { score } from "../topic-score.mjs";
import { startStub } from "./stub.mjs";

const PLUGIN = fileURLToPath(new URL("../..", import.meta.url));
const read = (name) => JSON.parse(fs.readFileSync(new URL(name, import.meta.url), "utf8"));
const NOTES = read("./notes.json");
const SESSION = read("./session-20.json");
const NINE_TOPICS = read("./session-9-topics.json");
export const FAILURES = read("../fixtures/error-recall.json");

/** The modes of prompt recall a session is replayed in. */
const MODES = {
  off: { LOOM_PROMPT_RECALL: "off" },
  first: { LOOM_PROMPT_RECALL: "first" },
  on: { LOOM_PROMPT_RECALL: "on" },
  topic: { LOOM_PROMPT_RECALL: "topic" },
  pointers: { LOOM_PROMPT_RECALL: "topic", LOOM_PROMPT_RECALL_FORMAT: "pointers" },
};
const ERROR_ON = { LOOM_ERROR_RECALL: "on" };
/** The sessions that run at once: a hook that waits for a processor misses its deadline. */
const AT_ONCE = Math.min(8, os.cpus().length);

/** What the trigger of a request for memory counts as. */
const COUNTED_AS = {
  first_prompt: "packs",
  prompt: "packs",
  topic: "packs",
  compaction: "packs",
  error: "errorRecalls",
  subagent: "subagentRecalls",
};
// A recall in a hook's context: its first line, its block, and the line that closes pointers.
const RECALL =
  /^Loom recall for this (prompt|error):[^]*?^<\/loom-recalled-data[^\n]*(?:\nRead one in full with [^\n]*)?/gm;
/** The lines of a recall before its records: its first line, the block's tag and its guard. */
const FRAME_LINES = 3;

/** The recalls in `context`: what each answers, its records' keys, the characters it adds and
 *  those of its records, with the line that closes pointers. */
function recallsIn(context) {
  return [...context.matchAll(RECALL)].map(([text, kind]) => {
    const held = text.split("\n").slice(FRAME_LINES);
    const records = held.filter((line) => !line.startsWith("</")).join("\n");
    return { kind, keys: recalledKeys(text), chars: text.length, recordChars: records.length };
  });
}

/** The parent's transcript line of an Agent call, from which a subagent's start reads its task. */
const agentCall = (input) =>
  `${JSON.stringify({ message: { content: [{ type: "tool_use", id: "toolu_1", name: "Agent", input }] } })}\n`;

/** Play `script`, steps of {event, fields, tool, input}, in `session`, whose hooks ask
 *  `stub`: what replay resolves to. Throws when a hook failed or a recall was cut short. */
async function play(script, { session, sessionId, stub }) {
  const shown = [];
  let turn = 0;
  let compactions = 0;
  for (const { event, fields, tool, input } of script) {
    if (event === "UserPromptSubmit") turn += 1;
    if (event === "SubagentStart") fs.appendFileSync(session.transcript, agentCall(input));
    const { context, outputs } = await session.fire(event, fields, { tool, input });
    const failed = outputs.find(({ stderr }) => stderr);
    if (failed) throw new Error(`${event}: ${failed.stderr.trim()}`);
    if (event === "PreCompact") {
      await session.settled();
      compactions += 1;
    }
    const agent = fields.agent_id ?? "";
    for (const recall of recallsIn(context)) {
      const kind = event === "SubagentStart" ? "subagent" : recall.kind;
      shown.push({ turn, compactions, agent, ...recall, kind });
    }
  }
  const packs = stub.requests.filter(({ op }) => op === "context.pack");
  const [silent, calls] = withTmpdir(session.tmp, () => [
    recallCounts(sessionId).silent,
    readLog("recall-gate", sessionId).filter(({ e }) => e === "call"),
  ]);
  // A recall that was cut short adds nothing, which says nothing about the hook's own rule.
  if (calls.some(({ a }) => !a)) throw new Error("the server answered a recall too late");
  const asked = { packs: 0, errorRecalls: 0, subagentRecalls: 0 };
  for (const { status, answer, headers } of packs) {
    if (status !== 200) throw new Error(`the server answered a recall with ${status}: ${JSON.stringify(answer)}`);
    // Past its own deadline, or with a search that failed, the server answers with what it has.
    if (answer.coverage?.complete === false)
      throw new Error(`the server answered a recall in part: ${answer.coverage.summary}`);
    const trigger = headers["x-loom-recall-trigger"];
    // Left out of the counts, it would pass for a hook that asked nothing.
    if (!COUNTED_AS[trigger]) throw new Error(`a recall names the trigger ${trigger}, which no count holds`);
    asked[COUNTED_AS[trigger]] += 1;
  }
  const chars = { prompt: 0, error: 0, subagent: 0 };
  for (const recall of shown) chars[recall.kind] += recall.chars;
  return { ...asked, chars, shown, silent };
}

/** Play `script` as one session of its own, of the plugin in the directory `plugin`. `own`,
 *  `confident` and `server` are startStub's `own`, `confident` and {upstream, env}. Resolves
 *  to the requests for memory by what started them (`packs`, `errorRecalls`,
 *  `subagentRecalls`), the characters added by kind, what each recall `shown` added, at which
 *  turn and after how many compactions, and the prompts that got nothing (`silent`), by
 *  reason. */
export async function replay({ script, own, confident, env, server = {}, plugin = PLUGIN }) {
  const stub = await startStub({ notes: NOTES, own, confident, upstream: server.upstream });
  try {
    const sessionId = randomUUID();
    const session = await openSession({
      plugin,
      env: {
        LOOM_API_KEY: "test-token",
        LOOM_NAMESPACE: "acme",
        // A script that threw, or that its launcher no longer waited for, says so on stderr.
        LOOM_HOOK_DEBUG: "on",
        ...server.env,
        ...env,
        LOOM_BASE_URL: stub.url,
      },
      sessionId,
      requests: () => stub.requests.length,
    });
    return await cleanedUp(() => play(script, { session, sessionId, stub }), session.close);
  } finally {
    // Open, the stub holds the process.
    await stub.close();
  }
}

/** `run` over `items`, `atOnce` of them at a time, in their order. After a fault no other starts. */
async function inTurns(items, run, { atOnce = AT_ONCE }) {
  const out = [];
  let next = 0;
  const worker = async () => {
    while (next < items.length) {
      const i = next++;
      try {
        out[i] = await run(items[i], i);
      } catch (e) {
        next = items.length;
        throw e;
      }
    }
  };
  await Promise.all(Array.from({ length: atOnce }, worker));
  return out;
}

const failureStep = ({ command, output, is_interrupt }, fields = {}) => ({
  event: "PostToolUseFailure",
  tool: "Bash",
  input: { command },
  fields: { error: `Exit code 1\n${output}`, is_interrupt, ...fields },
});
/** The stored note of the failure `row`, the `i`th: its fix, or a wrong one. */
const noteOf = ({ note, fix }, i) => note && { key: fix ?? `wrong/${i}`, text: note, by: "dana", date: "2026-11-20" };
/** The stored notes by key. */
const TEXTS = new Map([...NOTES, ...FAILURES.map(noteOf)].filter(Boolean).map(({ key, text }) => [key, text]));
/** Whether the note of a failure is close to it: it holds the name of the command that failed,
 *  or the number or word of the error's port, package or variable, whatever it says of it.
 *  Never for an interrupted command, which asks nothing. */
export function hasCloseNote({ command, output, is_interrupt, note = "" }) {
  const payload = { tool_name: "Bash", tool_input: { command }, error: output, is_interrupt };
  const { cause, tokens } = errorAsk(payload) ?? { tokens: [] };
  const named = [cause, ...tokens.map(({ text }) => text)].filter(Boolean);
  return named.some((word) => note.toLowerCase().includes(word.toLowerCase()));
}

/** Every labelled failure with how often it `asked` memory and the `key` it was shown. */
const replayEach = (server) =>
  inTurns(
    FAILURES,
    async (row, i) => {
      const { errorRecalls, shown } = await replay({
        script: [failureStep(row)],
        own: noteOf(row, i),
        confident: !row.fix,
        env: ERROR_ON,
        server: row.fix ? server.fixes : server.notes,
      });
      return { ...row, asked: errorRecalls, key: shown[0]?.keys[0] ?? "" };
    },
    server,
  );

/** The first of `rows`, failures that brought their fix, twice in a session: in the main
 *  thread (`twice`), in a subagent and then in the main thread (`subagent`), and on both sides
 *  of a compaction (`compacted`); and up to six of them in one session (`six`, with how many
 *  `failed`). The stub gives the first of the six a note longer than a record may be, which a
 *  real server does not hold. */
async function replayRepeats(rows, server) {
  const own = noteOf(rows[0]);
  const steps = rows.slice(0, 6).map((row) => failureStep(row));
  const [main] = steps;
  const compaction = { event: "PreCompact", fields: { trigger: "auto" } };
  const cases = {
    twice: { script: [main, main], own },
    subagent: { script: [failureStep(rows[0], { agent_id: "a1", agent_type: "Explore" }), main], own },
    compacted: { script: [main, compaction, main], own },
    six: { script: steps, own: { ...own, text: `${own.text} ${"Its log says when it is ready. ".repeat(40)}` } },
  };
  const results = await inTurns(
    Object.values(cases),
    (session) => replay({ ...session, confident: true, env: ERROR_ON, server: server.fixes }),
    server,
  );
  const repeats = Object.fromEntries(Object.keys(cases).map((name, i) => [name, results[i]]));
  return { ...repeats, six: { ...repeats.six, failed: steps.length } };
}

/** The scripted sessions, for SESSION_GATES. `server`: what answers them and the failures
 *  without a fix (`notes`), and the failures with one (`fixes`), and how many sessions it takes
 *  `atOnce`; the stub by default. */
export async function replaySessions(server = {}) {
  const cases = Object.keys(MODES).flatMap((mode) => ["off", "on"].map((error) => ({ mode, error, script: SESSION })));
  cases.push({ mode: "topic", error: "off", script: NINE_TOPICS });
  const first = SESSION.find(({ event }) => event === "UserPromptSubmit");
  const start = SESSION.find(({ event }) => event === "SubagentStart");
  // The client starts a subagent again when it goes on with it.
  const task = { ...first, fields: { prompt: start.input.prompt } };
  cases.push({ mode: "first", error: "off", script: [task, start, start] });
  const played = async ({ mode, error, script }) => {
    const env = { ...MODES[mode], LOOM_ERROR_RECALL: error };
    return { mode, error, ...(await replay({ script, env, server: server.notes })) };
  };
  const results = await inTurns(cases, played, server);
  const [nineTopics, resumed] = results.slice(-2);
  const sessions = results.slice(0, -2);
  if (!sessions.some(({ packs }) => packs)) throw new Error("no prompt asked for a recall");
  return { sessions, nineTopics, resumed };
}

/** The labelled failures, for FAILURE_GATES. `server` is replaySessions's. */
export async function replayFailures(server = {}) {
  const failures = await replayEach(server);
  const fixed = failures.filter(({ fix, key }) => fix && key === fix);
  if (!fixed.length) throw new Error("no failure brought its fix");
  return { failures, repeats: await replayRepeats(fixed, server) };
}

/** What the failures brought: those without a fix, those of them with a close and wrong note
 *  (hasCloseNote), and those with a fix. */
function rates(failures) {
  const share = (rows, holds) => ({ of: rows.length, n: rows.filter(holds).length });
  const none = failures.filter(({ fix }) => !fix);
  const stored = failures.filter(({ fix }) => fix);
  return {
    noFix: share(none, ({ key }) => key),
    closeNote: share(none.filter(hasCloseNote), ({ key }) => key),
    fix: share(stored, ({ fix, key }) => key === fix),
    wrong: stored.filter(({ fix, key }) => key && key !== fix),
  };
}

const nameOf = ({ mode, error }) => `${mode}, error recall ${error}`;

/** The records of a session that an agent was given again before a compaction. An error may
 *  bring one that a prompt or a start gave, once. */
function givenAgain({ shown }) {
  const had = new Set();
  const again = [];
  for (const { agent, compactions, kind, keys } of shown) {
    for (const key of keys) {
      const place = `${agent} ${compactions} ${key}`;
      if (had.has(kind === "error" ? `${place} error` : place)) again.push(key);
      had.add(place).add(`${place} ${kind}`);
    }
  }
  return again;
}

/** The recalls of a session that add more than their kind may. */
const tooLong = (session) =>
  session.shown
    .filter(({ kind, chars, recordChars }) =>
      kind === "error" ? recordChars > 800 : chars > 1600 || (session.mode === "pointers" && recordChars > 700),
    )
    .map(
      ({ kind, chars, recordChars }) => `${nameOf(session)}: ${kind}, ${chars} characters, ${recordChars} of records`,
    );

const lookups = ({ errorRecalls, shown }) => `${errorRecalls} lookups, ${shown.length} records`;

/** What the scripted sessions hold, by name: each gate gives the faults it finds in the result
 *  of replaySessions. */
export const SESSION_GATES = {
  "topic adds at most four packs to first, and one for each compaction": ({ sessions }) => {
    const packsOf = (mode) => sessions.find((s) => s.mode === mode && s.error === "off").packs;
    const compactions = SESSION.filter(({ event }) => event === "PreCompact").length;
    const [first, topic] = [packsOf("first"), packsOf("topic")];
    return topic > first && topic <= first + 4 + compactions ? [] : [`first ${first}, topic ${topic}`];
  },
  "past four topics more, a session is silent": ({ nineTopics: { packs, silent } }) =>
    packs === 5 && silent.limit === 4 ? [] : [`${packs} packs, silent ${JSON.stringify(silent)}`],
  "a pack is at most 1,600 characters, pointers 700, an error's record 800": ({ sessions }) =>
    sessions.flatMap(tooLong),
  "no record is given twice between two compactions, except once by an error": ({ sessions }) =>
    sessions.flatMap((session) => givenAgain(session).map((key) => `${nameOf(session)}: ${key}`)),
  "after a compaction a record may come again": ({ sessions }) => {
    const { shown } = sessions.find(({ mode }) => mode === "topic");
    const keysAfter = (n) => shown.filter(({ compactions }) => compactions === n).flatMap(({ keys }) => keys);
    return keysAfter(1).some((key) => keysAfter(0).includes(key)) ? [] : ["none came again"];
  },
  "with recall off nothing is asked for a prompt, a subagent or an error": ({ sessions }) => {
    const { packs, errorRecalls, subagentRecalls } = sessions.find(
      ({ mode, error }) => mode === "off" && error === "off",
    );
    return packs || errorRecalls || subagentRecalls
      ? [`${packs} packs, ${errorRecalls} errors, ${subagentRecalls} starts`]
      : [];
  },
  "a subagent has its own list: it gets what the main thread has, and nothing twice": ({ resumed }) => {
    const { subagentRecalls, shown } = resumed;
    const [main, start] = shown;
    const kinds = shown.map(({ kind }) => kind).join();
    const own = kinds === "prompt,subagent" && start.keys.some((key) => main.keys.includes(key));
    return own && subagentRecalls === 2
      ? []
      : [`${subagentRecalls} starts asked`, ...shown.map(({ kind, keys }) => `${kind}: ${keys}`)];
  },
};

/** What the labelled failures hold, as SESSION_GATES, over the result of replayFailures. */
export const FAILURE_GATES = {
  "the plain assertion failures send nothing, nor does an interrupted command": ({ failures }) =>
    failures
      .filter((row) => row.asked && (row.class === "assertion" || row.is_interrupt))
      .map(({ command }) => command),
  "a failure without a fix stays silent": ({ failures }) => {
    const { noFix } = rates(failures);
    const shown = failures.filter(({ fix, key }) => !fix && key);
    return noFix.n <= noFix.of * 0.02 ? [] : shown.map(({ command, key }) => `${command}: ${key} ${TEXTS.get(key)}`);
  },
  "a failure with a fix brings it": ({ failures }) => {
    const { fix } = rates(failures);
    const missed = failures.filter((row) => row.fix && row.key !== row.fix);
    return fix.n >= fix.of * 0.7 ? [] : missed.map(({ command, key }) => `${command}: ${key || "nothing"}`);
  },
  "failures in a row bring records of at most 800 characters": ({ repeats: { six } }) =>
    tooLong({ mode: "six failures", error: "on", ...six }),
  "an agent looks up five failures of a session at most": ({ repeats: { six } }) =>
    six.errorRecalls === Math.min(5, six.failed) ? [] : [`${six.errorRecalls} lookups of ${six.failed} failures`],
  "a failure is looked up once": ({ repeats: { twice } }) =>
    twice.errorRecalls === 1 && twice.shown.length === 1 ? [] : [lookups(twice)],
  "a subagent's lookup leaves the main thread its own": ({ repeats: { subagent } }) =>
    subagent.errorRecalls === 2 && subagent.shown.length === 2 ? [] : [lookups(subagent)],
  "after a compaction a signature is asked again": ({ repeats: { compacted } }) =>
    compacted.errorRecalls === 2 && compacted.shown.length === 2 ? [] : [lookups(compacted)],
};

/** The gates that what was `measured` does not hold, each with its faults. */
const broken = (measured) =>
  Object.entries({ ...SESSION_GATES, ...FAILURE_GATES })
    .map(([gate, faultsIn]) => ({ gate, faults: faultsIn(measured) }))
    .filter(({ faults }) => faults.length);

/** The topic gate over the held-out labelled prompts. */
function topicGate() {
  const { sessions } = read("../fixtures/topic-shift.json");
  const { misses, ...measured } = score(sessions.filter((session) => session.held_out));
  return measured;
}

/** What a run prints as JSON of the sessions: the shown records by number. */
export const sessionNumbers = ({ sessions }) =>
  sessions.map(({ mode, error, packs, errorRecalls, subagentRecalls, chars, shown, silent }) => ({
    mode,
    error_recall: error,
    packs,
    error_recalls: errorRecalls,
    subagent_recalls: subagentRecalls,
    records: shown.reduce((sum, { keys }) => sum + keys.length, 0),
    chars,
    silent,
  }));

/** What a run prints as JSON of the failures. */
export function failureNumbers({ failures }) {
  const { noFix, closeNote, fix, wrong } = rates(failures);
  return {
    no_fix: noFix,
    close_note: closeNote,
    fix,
    wrong: wrong.map(({ command, fix, key }) => ({ command, fix, key })),
  };
}

/** The numbers of sessionNumbers as a table. */
export function sessionTable(sessions) {
  const row = (cells) => cells.map((cell, i) => (i ? String(cell).padStart(9) : String(cell).padEnd(24))).join("");
  return [
    row(["20 turns", "packs", "errors", "starts", "records", "chars"]),
    ...sessions.map((s) =>
      row([
        `${s.mode}, errors ${s.error_recall}`,
        s.packs,
        s.error_recalls,
        s.subagent_recalls,
        s.records,
        s.chars.prompt + s.chars.error + s.chars.subagent,
      ]),
    ),
  ].join("\n");
}

/** The numbers of failureNumbers as lines. */
export function failureTable({ no_fix: noFix, close_note: closeNote, fix, wrong }) {
  const percent = ({ n, of }) => `${n} of ${of} (${((100 * n) / of).toFixed(1)}%)`;
  return [
    `failures without a fix that brought a note: ${percent(noFix)}`,
    `  those with a close and wrong note:        ${percent(closeNote)}`,
    `failures with a fix that brought it:        ${percent(fix)}`,
    ...wrong.map(({ command, fix, key }) => `  wrong: ${command}: ${key}, not ${fix}`),
  ].join("\n");
}

/** What a run printed as JSON, as a table. */
function table({ topic_gate: { precision, recall, quiet }, sessions, failures, broken }) {
  // Three digits: with two, a share just under its limit prints as the limit.
  const [p, r, q] = [precision, recall, quiet].map((x) => x.toFixed(3));
  return [
    `topic gate, held-out prompts: precision ${p}, recall ${r}, quiet ${q}`,
    "",
    sessionTable(sessions),
    "",
    failureTable(failures),
    ...broken.map(({ gate, faults }) => `BROKEN ${gate}:\n  ${faults.join("\n  ")}`),
  ].join("\n");
}

/** Save `notes` in `namespace` of the server, those of one text once. */
async function save(notes, { upstream, env }) {
  const { LOOM_API_KEY: token, LOOM_NAMESPACE: namespace } = env;
  const entries = [...new Map(notes.map((note) => [note.text, note])).values()];
  const body = {
    org: decodeTokenClaims(token).org,
    namespace,
    agent: "claude-code",
    entries: entries.map(({ key, text, date }) => ({ memory_key: key, value: text, temporal_anchor: date })),
  };
  const sent = await postBoundedResult("memory.bulk_set", body, { token, serverUrl: upstream, timeoutMs: 120_000 });
  const saved = okBody(sent)?.written?.filter(({ version }) => version > 0).length ?? 0;
  if (saved < entries.length)
    throw new Error(`${namespace} holds ${saved} of ${entries.length} notes (${sent.status})`);
}

/** measure's `server` for the one at `url`: a namespace with the notes and every wrong note
 *  of the failures, and one with the notes and every fix. */
async function realServer(url, seed) {
  if (!url) throw new Error("--server names no URL");
  const { LOOM_API_KEY, LOOM_NAMESPACE } = process.env;
  const name = seed ? `recall-replay-${randomUUID().slice(0, 8)}` : LOOM_NAMESPACE;
  if (!LOOM_API_KEY || !name) throw new Error("LOOM_API_KEY, and LOOM_NAMESPACE or --seed, are not set");
  const at = (namespace) => ({ upstream: url, env: { LOOM_API_KEY, LOOM_NAMESPACE: namespace } });
  // Its answers have a deadline too: one session asks it at a time.
  const server = { notes: at(name), fixes: at(`${name}-fixes`), atOnce: 1 };
  if (seed) {
    console.error(`the notes are in the namespaces ${name} and ${name}-fixes, which this run leaves on the server`);
    // The note of an interrupted command would fix it, and so another row's failure too.
    const asked = FAILURES.map((row, i) => [row, i]).filter(([row]) => row.note && !row.is_interrupt);
    const notesOf = (fixes) => asked.filter(([{ fix }]) => Boolean(fix) === fixes).map(([row, i]) => noteOf(row, i));
    await save([...NOTES, ...notesOf(false)], server.notes);
    await save([...NOTES, ...notesOf(true)], server.fixes);
  }
  return server;
}

// Node resolves a symlink in import.meta.url and leaves it in argv.
if (process.argv[1] && fs.realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const { values } = parseArgs({ options: { server: { type: "string" }, seed: { type: "boolean" } } });
    if (values.seed && !values.server) throw new Error("--seed needs --server <url>");
    const url = values.server?.replace(/\/+$/, "");
    const server = url === undefined ? {} : await realServer(url, values.seed);
    const measured = { ...(await replaySessions(server)), ...(await replayFailures(server)) };
    const printed = {
      topic_gate: topicGate(),
      sessions: sessionNumbers(measured),
      failures: failureNumbers(measured),
      broken: broken(measured),
    };
    console.log(JSON.stringify(printed));
    console.error(table(printed));
    process.exitCode = printed.broken.length ? 1 : 0;
  } catch (e) {
    console.error(`not valid: ${e.message}`);
    process.exitCode = 2;
  }
}
