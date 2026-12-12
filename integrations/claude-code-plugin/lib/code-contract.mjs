// The code hook's closed sets. Constants only, with no imports, so an adapter
// reads them without loading the policy. RAN_LOCALLY_REASONS is the server's
// SHUNT_PASS_REASONS (tests/unit/test_code_observability.py).
// lib/code-policy.mjs re-exports them.

/** Every client a code call can come from. */
export const CLIENT_IDS = Object.freeze([
  "claude-code",
  "codex",
  "cursor",
  "copilot",
  "gemini",
  "opencode",
  "mcp",
  "sdk",
  "dashboard",
  "unknown",
]);

/** What the hook did with a read or search it judged. */
export const DECISIONS = Object.freeze(["answered", "ran_locally", "no_full_answer", "observed"]);

// Why a judged call ran locally: a closed set, never a path or free text. It
// is the `source` of the shunt_pass row the server keeps, so `GROUP BY source`
// answers "what share of pass tokens is the modified-file rule?". The server
// holds the same list (server/code/api/models_outcome.py SHUNT_PASS_REASONS).
export const RAN_LOCALLY_REASONS = Object.freeze([
  "modified", // tracked file differs from HEAD: the index cannot describe it
  "untracked", // file git does not know: never indexed, cannot be shunted
  "targeted_span", // Read with offset/limit: the model already knows where to look
  "under_max_lines", // small file: cheaper to read than to redirect
  "not_indexed", // path outside the indexed prefixes
  "binary", // no symbols to offer
  "single_file_grep", // grep inside one file is targeted
  "file_grep_lines", // one-file grep asking for line numbers or context, run as content
  "tree_content_grep", // tree-wide grep for matching lines: cheaper than its redirect
  "file_list_grep", // tree-wide grep that lists files or counts matches: no matching lines to flood
  "cap_spent", // ranged read over the read-window cap, but this file's denial budget is spent
  "symbol_grep_spent", // single-file grep for a symbol, but this symbol's denial budget is spent
  "budget_unrecorded", // a denial whose budget spend could not be written: passed rather than lock the agent out
  "compound_command", // a Bash command of several parts: a refusal would withhold every part
  "index_unanswered", // the index did not answer the lookup in full: nothing to refuse with
]);

/** What the agent did after an answer, in the enum's order: for a hook answer
 *  re_ran > worked_around > followed > none; fell_back follows an MCP answer
 *  only. */
export const FOLLOWS = Object.freeze(["none", "followed", "worked_around", "re_ran", "fell_back"]);

/** A judged call's tool: the client's own name, or a shell's prefix and program. */
export const TOOL_RE =
  /^(Read|Grep|Bash:[a-z][a-z0-9-]{0,23}|Shell:[a-z][a-z0-9-]{0,23}|read_file|grep_search|[A-Za-z_]{1,32})$/;

/** A session, call or prompt id the server stores. */
export const ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;
