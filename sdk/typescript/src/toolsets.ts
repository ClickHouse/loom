/** A toolset value as the server's MCP listing names it (`server/operations/toolsets.py`),
 *  held with the Python SDK's copy to `sdk/testdata/toolset_vectors.json`. */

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
