import { parseSwitch, promptText } from "./session-switches.mjs";
import { fileSize, readRange } from "./transcript.mjs";

const AMBIGUOUS_QUERY = Symbol("ambiguous query");
const OPEN = "<user_query>";
const CLOSE = "</user_query>";

// Cursor JSONL names the speaker in role. Adapt after reading so brief cursors
// still count original bytes, and before checking for off-record prompts.
function cursorRow(row) {
  const type = row?.role;
  if (type !== "user" && type !== "assistant") return null;
  const content = row.message?.content;
  const blocks = typeof content === "string" ? [{ type: "text", text: content }] : content;
  if (!Array.isArray(blocks)) return null;
  if (row.isMeta || row.isSidechain) return null;
  let parts = blocks.map((block) =>
    block?.type === "tool_use" && block.name === "Shell" ? { ...block, name: "Bash" } : block,
  );
  if (type === "user") {
    // An example in editor context can come before or after the actual prompt.
    const raw = promptText(blocks);
    let text = raw;
    while (text.startsWith("<user_info>")) {
      const end = text.indexOf("</user_info>");
      if (end < 0) return AMBIGUOUS_QUERY;
      const info = text.slice("<user_info>".length, end);
      if (info.includes("<user_info>") || info.includes(OPEN) || info.includes(CLOSE)) return AMBIGUOUS_QUERY;
      text = text.slice(end + "</user_info>".length).trimStart();
    }
    if (text !== raw && text.includes("</user_info>")) return AMBIGUOUS_QUERY;
    let query = text;
    const start = text.indexOf(OPEN);
    const end = text.indexOf(CLOSE);
    if (start >= 0 || end >= 0) {
      if (start < 0 || end < start || start !== text.lastIndexOf(OPEN) || end !== text.lastIndexOf(CLOSE)) {
        return AMBIGUOUS_QUERY;
      }
      if (parseSwitch(text).kind) return AMBIGUOUS_QUERY;
      query = text.slice(start + OPEN.length, end).trim();
    }
    if (query !== raw) {
      parts = parts.filter((b) => b?.type !== "text" && b?.type !== "input_text");
      parts.unshift({ type: "text", text: query });
    }
  }
  return { type, timestamp: row.timestamp, uuid: row.uuid, message: { content: parts } };
}

// Without a prompt hook, skipping a long transcript's middle could miss
// an off-record switch. Skip the save instead of sampling across that gap.
const MAX_BYTES = 8 * 1024 * 1024;

export function cursorWindow(file, from = 0) {
  const size = file ? fileSize(file) : 0;
  if (!size || size > MAX_BYTES) return { objs: [], next: from };
  const start = Number.isInteger(from) && from >= 0 && from <= size ? from : 0;
  const bytes = readRange(file, start, size - start);
  const lines = bytes.toString("utf8").split("\n");
  let next = start + bytes.length;
  const objs = [];
  for (const [index, raw] of lines.entries()) {
    const line = raw.trim();
    if (!line) continue;
    let row;
    try {
      row = JSON.parse(line);
    } catch {
      // A malformed complete row could hide an off-record switch. Only an
      // unfinished final row can be retried on its own.
      if (index !== lines.length - 1) return { objs: [], next: from };
      next = start + bytes.lastIndexOf(10) + 1;
      break;
    }
    const obj = cursorRow(row);
    // Dropping only this row could save the reply to an off-record prompt.
    if (obj === AMBIGUOUS_QUERY) return { objs: [], next: from };
    if (obj) objs.push(obj);
  }
  return { objs, next };
}
