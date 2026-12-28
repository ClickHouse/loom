// What a read the plugin makes on its own asks of per-item content
// (`automaticRead`). Every op a hook posts without the agent choosing it carries
// the `automatic_per_item` setting as `include_per_item` and the header
// `X-Loom-Read: automatic`, but the ops of two lists: a rendered block
// (RENDERED_BLOCKS) takes no field and gets the header alone, and an op that
// answers no content (NO_FIELD) gets neither, as does a request with no body
// (SessionStart's `GET /v1/health`). The one transport applies it
// (`requestJson` in lib/loom-client.mjs) to every request of a hook process, so
// a hook added later carries it too; a script the agent runs from its shell
// sends neither. `tests/unit/test_plugin_automatic_reads.py` checks these lists
// against the server's census of content ops and every op the hook sources post.
//
// No imports, so any module may import it: lib/loom-client.mjs loads it before
// anything else.

/** The ops that render a block for readers Loom cannot check one by one:
 *  they serve no per-item content and take no `include_per_item`. */
export const RENDERED_BLOCKS = new Set(["decision.pr_block", "memory.instructions_plan"]);

/** The ops the hooks post that answer no content: neither the field nor the mark. */
export const NO_FIELD = new Set([
  "code.hook_events",
  "code.outcome",
  "conversation.append",
  "conversation.set_logging",
  "cost.record_turns",
  "memory.extraction_status_mine",
  "memory.instructions_sync",
  "namespace.audit",
  "observe.crystallize",
  "run.begin",
  "run.complete",
  "run.progress",
  "session.brief_close",
  "working_memory.append",
  "working_memory.set",
]);

/** The header that marks a read the client made on its own. */
export const AUTOMATIC_READ_HEADERS = Object.freeze({ "x-loom-read": "automatic" });

const TRUE_WORDS = new Set(["true", "on", "yes", "1"]);
const FALSE_WORDS = new Set(["false", "off", "no", "0"]);

/** A trimmed, lower-case `word` as an `include_per_item` value: true, false or
 *  "own"; null for any other word. */
export function perItemWord(word) {
  if (word === "own") return "own";
  if (TRUE_WORDS.has(word)) return true;
  if (FALSE_WORDS.has(word)) return false;
  return null;
}

/** `value` as an `include_per_item` value: true, false or "own"; null for a
 *  value that is none of them. */
export function perItemValue(value) {
  if (typeof value === "boolean") return value;
  return perItemWord(
    String(value ?? "")
      .trim()
      .toLowerCase(),
  );
}

/** The `automatic_per_item` setting and where it came from: LOOM_AUTOMATIC_PER_ITEM,
 *  then `automatic_per_item` in ~/.loom/config.json (`config`), then Claude Code's
 *  plugin option; `own` by default. A value that is none of `own`, `false` and
 *  `true` is left to the next. */
export function automaticPerItemSetting(env = process.env, config = {}) {
  for (const [value, source] of [
    [env.LOOM_AUTOMATIC_PER_ITEM, "LOOM_AUTOMATIC_PER_ITEM"],
    [config?.automatic_per_item, "~/.loom/config.json"],
    [env.CLAUDE_PLUGIN_OPTION_AUTOMATIC_PER_ITEM, "plugin option"],
  ]) {
    const parsed = perItemValue(value);
    if (parsed !== null) return { value: parsed, source };
  }
  return { value: "own", source: "default" };
}

/** The op a request to `url` calls (`.../v1/<op>`), else "". */
export function opOfUrl(url) {
  return /\/v1\/([^/?#]+)(?:[?#]|$)/.exec(String(url))?.[1] ?? "";
}

const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);

/** What a read the client makes on its own sends for `op` (opOfUrl's, "" for a
 *  request to no op) with `body`, the setting being `value`: the body with
 *  `include_per_item` set to `value` where it names none, and the automatic mark.
 *  A rendered block (RENDERED_BLOCKS) gets the mark alone; an op that answers no
 *  content (NO_FIELD), a request to no op and one with no body (the health
 *  probe, which calls no op) get neither. */
export function automaticRead(op, body, value) {
  if (!op || body === undefined || NO_FIELD.has(op)) return { body, headers: {} };
  const headers = { ...AUTOMATIC_READ_HEADERS };
  if (RENDERED_BLOCKS.has(op) || !isObject(body) || "include_per_item" in body) return { body, headers };
  return { body: { ...body, include_per_item: value }, headers };
}
