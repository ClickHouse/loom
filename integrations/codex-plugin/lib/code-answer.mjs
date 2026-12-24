// What a hook reads of a code question to Loom: the op it asks, with its arguments, the
// answer's body and the files it points at.

import { isErrorEvent } from "./after-tool.mjs";
import { isLoomTool, resultObjects } from "./mentor-hint.mjs";

/** The code op a tool call asks, and the arguments it gives that op: a Loom code tool's
 *  own, whatever the client's prefix (`code.symbol` for `mcp__…__loom_code_symbol`), or
 *  the ones a `loom_op` call names, read as the server reads them (`route`,
 *  server/transport/mcp_op.py). null for any other call. */
export function codeCall({ tool_name, tool_input: given }) {
  const tool = isLoomTool(tool_name) && /(?:^|__)loom_(op|code_[a-z_]+)$/.exec(tool_name)?.[1];
  if (!tool) return null;
  const [asked, input] = tool === "op" ? [given?.op, given?.arguments || {}] : [tool, given || {}];
  const name = typeof asked === "string" && /^code[._]([a-z_.]+)$/.exec(asked.trim())?.[1];
  if (!name || typeof input !== "object" || Array.isArray(input)) return null;
  const op = `code.${name}`;
  return { op, input };
}

/** The body of a tool's answer, out of the MCP result that carries it; null for an
 *  error, however the host marks it, and for a result that holds no object. */
export function answerBody(toolResponse) {
  if (isErrorEvent("PostToolUse", { tool_response: toolResponse })) return null;
  const [outer, ...inner] = resultObjects(toolResponse);
  return inner[0] ?? (outer && !Array.isArray(outer) && !("content" in outer) ? outer : null);
}

const rows = (value) => (Array.isArray(value) ? value : []);

/** Whether a row says that the index does not hold its file, as an outline, a read, a
 *  citation, a blame and code.why each say it: the row repeats the path asked for. */
const lacksFile = (row) =>
  row.indexed === false ||
  row.status === "not_indexed" ||
  [row.reason, ...rows(row.causes)].some((why) => why === "path_not_indexed" || why === "not_covered");

/** The first `max` repository paths a code op's answer points at, each once, whatever
 *  the answer's shape. A file the index does not hold is left out, and so are the tests
 *  and co-changed files of code.impact: they are not in its list of callers. */
export function codeResponsePaths(body, { max = 50 } = {}) {
  const out = new Set();
  const take = (value) => {
    for (const row of rows(value)) {
      if (row?.path && typeof row.path === "string" && !lacksFile(row)) out.add(row.path);
    }
  };
  take([body, body.symbol]); // outline, blame_range, why; symbol_history
  take(body.results); // search, read
  take(body.bundle?.files); // read of a prefix
  take(body.definitions); // symbol, trace, grep
  take(body.citations); // ask
  take(body.edges); // callers / callees (call-site file)
  take(body.impacted_symbols); // impact
  take(body.touched_symbols);
  take(body.matches); // grep
  take(body.files); // grep by file, rename_plan
  take(body.related?.matches);
  take(body.related?.definitions);
  take(body.related?.dependencies);
  take(body.evidence); // verify
  take(body.hops); // path_guards
  take(body.frames); // trace (resolved frames)
  take(body.node_index); // diagram
  take(rows(body.paths).map((path) => ({ path }))); // history (plain strings)
  take(body.examples); // examples
  take(rows(body.tests).filter((row) => row?.lines)); // tests_for (`closest` rows show no line)
  take([body.declaration, body.randomized_in_ci].map((row) => ({ path: row?.file }))); // setting_facts
  for (const definition of rows(body.definitions)) take(definition?.examples);
  // symbol, grep: the callers read beside the first definition
  take(body.lead);
  for (const entry of rows(body.lead)) take(entry?.callers?.top);
  // symbol: the lines that name it, all of them or the first few
  take(body.uses?.top ?? body.uses);
  // symbol, and edit_context for each name: what is shown beside the definitions, and, as in
  // callers, impact and verify, where a function is registered
  for (const about of [body, ...rows(body.edit_targets)]) {
    take(about?.candidates);
    take(about?.hierarchy?.supertypes);
    take(about?.hierarchy?.subtypes);
    take(about?.documented_in);
    take(about?.registrations);
  }
  take(body.read_sources); // edit_context: members read for it, and where it reads them
  for (const source of rows(body.read_sources)) take(source?.sites);
  // callers / callees: the sites that may call it
  for (const group of rows(body.candidate_sites?.groups)) take(group?.sites);
  return [...out].slice(0, max);
}

/** The paths a task briefing (code.context_pack) gives lines of, each once: its answer is
 *  one text, which `render` in server/code/app/index/task_pack.py writes. A file it names
 *  without a line is left out. None for another answer. */
export function briefingPaths({ source, context }) {
  if (source !== "task") return [];
  const places = String(context).matchAll(/^- (?:(.+?):\d+-\d+(?: `.*)?|`.*` \((.+):\d+\))$/gm);
  return [...new Set([...places].map(([, found, caller]) => found ?? caller))];
}
