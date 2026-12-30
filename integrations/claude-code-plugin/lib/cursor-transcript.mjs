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
  const parts = blocks.map((block) => {
    if (block?.type === "tool_use" && block.name === "Shell") return { ...block, name: "Bash" };
    if (type === "user" && block?.type === "text" && typeof block.text === "string") {
      const query = block.text.match(/^\s*<user_query>([\s\S]*?)<\/user_query>\s*$/);
      if (query) return { ...block, text: query[1].trim() };
    }
    return block;
  });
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
