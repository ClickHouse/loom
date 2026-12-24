// Pure helpers for the loom-mentor-hint PostToolUse hook (unit-tested; no I/O).
//
// A successful loom tool result may carry one `hint` (and
// its `hint_code`) — the store naming the plane this agent is not using,
// from the call it just made. The model reads the tool result as JSON and
// can skip a key; this hook lifts the hint out of the result and hands it
// back as additionalContext, once per code per session, so the advice is
// read as advice and not as a field. Fail-open: no hint, a non-loom tool, a
// malformed result, a code already shown — nothing is printed.

const MAX_PER_SESSION = 6;

/** True for the loom MCP server's tools, whatever the client's prefix: a
 *  server name with `loom` as one of its `_`- or `-`-separated words
 *  (`loom`, `loom-prod`, `plugin_clickhouse-loom_loom`), never inside one
 *  (`bloomy`, `heirloom`). The hooks.json matchers of the tool hold read the same. */
export function isLoomTool(toolName) {
  const n = String(toolName || "");
  return /^loom_[a-z]/.test(n) || /^mcp__(?:[a-z0-9]+[_-])*loom(?:[_-][a-z0-9]+)*__/.test(n);
}

// The sentences the server puts before a text block's JSON, a line each: where an empty
// read looked, what the data markers mean, what the answer covers. No line further down
// is taken for JSON: in a search's text it can be one that somebody stored.
const LEAD_LINES = /^(?:[^{\n].*\n){0,3}(?=\{)/;

function parseMaybeJson(text) {
  if (typeof text !== "string") return null;
  const t = text.trim();
  const lead = LEAD_LINES.exec(t);
  if (!lead) return null;
  try {
    return JSON.parse(t.slice(lead[0].length));
  } catch {
    return null;
  }
}

/** The objects a tool response holds: the response itself, then what an MCP result
 *  carries (`structuredContent`, a text block's JSON). The response may be that
 *  result, its list of blocks, a bare object or a JSON string. */
export function resultObjects(toolResponse) {
  const r = toolResponse;
  if (typeof r === "string") return [parseMaybeJson(r)].filter(Boolean);
  if (!r || typeof r !== "object") return [];
  const objects = [r];
  if (r.structuredContent && typeof r.structuredContent === "object") objects.push(r.structuredContent);
  const blocks = Array.isArray(r) ? r : r.content;
  if (Array.isArray(blocks)) for (const block of blocks) objects.push(parseMaybeJson(block?.text));
  return objects.filter(Boolean);
}

/** The (code, text) a tool response carries, or null. */
export function extractHint(toolResponse) {
  for (const c of resultObjects(toolResponse)) {
    const text = typeof c.hint === "string" ? c.hint.trim() : "";
    if (text) {
      const code = typeof c.hint_code === "string" && c.hint_code ? c.hint_code : "hint";
      return { code, text: text.slice(0, 400) };
    }
  }
  return null;
}

/** Show a code at most once per session, and at most MAX_PER_SESSION hints. */
export function decideShow(cache, code) {
  const shown = Array.isArray(cache && cache.shown) ? cache.shown : [];
  if (shown.includes(code) || shown.length >= MAX_PER_SESSION) return { show: false, cache: { shown } };
  return { show: true, cache: { shown: [...shown, code] } };
}

/** The one line the model reads. */
export function renderHint(hint, toolName) {
  const tool = String(toolName || "").replace(/^mcp__[a-z0-9_-]+?__/, "");
  return `Loom mentor (${hint.code}${tool ? `, after ${tool}` : ""}): ${hint.text} — /loom-mentor has the table; mentor.brief the evidence.`;
}

/** PostToolUse stdout payload: additional context only — never a decision. */
export function hintPayload(line) {
  return line ? { hookSpecificOutput: { hookEventName: "PostToolUse", additionalContext: String(line) } } : null;
}
