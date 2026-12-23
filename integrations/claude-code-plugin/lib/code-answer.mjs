// What a hook reads of a Loom code tool's call: the op the tool names, the answer's
// body and the files it points at.

import { isLoomTool, resultObjects } from "./mentor-hint.mjs";

/** The op of a Loom code tool, whatever the client's prefix (`code.symbol` for
 *  `mcp__…__loom_code_symbol`), "" for any other tool. */
export function codeOp(toolName) {
  const name = isLoomTool(toolName) && /(?:^|__)loom_code_([a-z_]+)$/.exec(toolName);
  return name ? `code.${name[1]}` : "";
}

/** The body of a tool's answer, out of the MCP result that carries it; null for an
 *  error and for a result that holds no object. */
export function answerBody(toolResponse) {
  if (toolResponse?.isError) return null;
  const [outer, ...inner] = resultObjects(toolResponse);
  return inner[0] ?? (outer && !Array.isArray(outer) && !("content" in outer) ? outer : null);
}

/** The first `max` repository paths a code op's answer points at, each once, whatever
 *  the answer's shape. */
export function codeResponsePaths(body, { max = 50 } = {}) {
  const out = new Set();
  const take = (rows, key = "path") => {
    if (!Array.isArray(rows)) return;
    for (const r of rows) {
      const v = r && typeof r === "object" ? r[key] : r;
      if (typeof v === "string" && v) out.add(v);
    }
  };
  take([body.path]); // outline
  take(body.results); // search
  take(body.definitions); // symbol, trace
  take(body.citations); // ask
  take(body.edges); // callers / callees (call-site file)
  take(body.impacted_symbols); // impact
  take(body.touched_symbols);
  take(body.matches); // grep
  take(body.related?.matches);
  take(body.related?.definitions);
  take(body.related?.dependencies);
  take(body.evidence); // verify
  take(body.frames); // trace (resolved frames)
  take(body.paths, null); // history (plain strings)
  if (Array.isArray(body.definitions)) {
    for (const definition of body.definitions) take(definition?.examples);
  }
  // callers / callees: where a function is registered, and the sites that may call it
  take(body.registrations);
  const groups = body.candidate_sites?.groups;
  if (Array.isArray(groups)) for (const group of groups) take(group?.sites);
  return [...out].slice(0, max);
}
