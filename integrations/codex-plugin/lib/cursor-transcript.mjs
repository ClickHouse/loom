import { parseSwitch, promptText } from "./session-switches.mjs";
import { fileSize, parseLines, readLinesFrom } from "./transcript.mjs";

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
    // Cursor can put editor context beside the query, even in a separate block.
    // A switch typed directly still wins over an example in the prompt.
    const text = promptText(blocks);
    const start = text.indexOf("<user_query>");
    const end = text.indexOf("</user_query>", start);
    if (start >= 0 && end >= 0 && !parseSwitch(text).kind) {
      const query = text.slice(start + "<user_query>".length, end).trim();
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
  const { lines, next } = readLinesFrom(file, from, size);
  const objs = parseLines(lines.map((line) => line.text).join("\n"))
    .map(cursorRow)
    .filter(Boolean);
  return { objs, next };
}
