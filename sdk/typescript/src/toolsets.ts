/** A toolset value as the server's MCP listing names it (`server/operations/toolsets.py`). */

/** The longest toolset value a token mint takes; a union of every curated roster is shorter. */
export const TOOLSET_MAX_CHARS = 64;

/** Lower-cased parts split on `+`, space or comma, de-duplicated in order, joined with `+`
 *  (`Coding context` is `coding+context`). */
export function canonicalToolset(value: string): string {
  const parts = value
    .toLowerCase()
    .split(/[+ ,]+/)
    .map((part) => part.trim())
    .filter(Boolean);
  return [...new Set(parts)].join("+");
}
