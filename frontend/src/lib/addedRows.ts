/** The identifier search a person erasure's requester runs for rows the preview cannot find,
 *  and the file it writes: the rules of the Python SDK's `search_commands` and
 *  `parse_added_text`, kept equal by tests/fixtures/search_commands_cases.json and
 *  tests/fixtures/added_rows_search.json. */

/** The keys of one kind one page of `erasure.speaker_preview`'s `added_rows` names. */
export const ADDED_PAGE_KEYS = 500;

export const NO_ANSWERS = "This file holds no search answers; run the identifier search and add its file.";

export function notAnAnswer(n: number): string {
  return `Item ${n} of this file is not a knowledge.grep or memory.list answer; add the file the search wrote, unchanged.`;
}

/** One page of the rows a search found: the documents of one namespace, or memory ids,
 *  which the server finds in the one namespace holding each that the caller reads. */
export interface AddedRowsPage {
  namespace?: string;
  documents?: string[];
  memories?: string[];
}

/** Where the JSON value starting at `at` ends, or -1 when the text ends first: an object
 *  or a list closes at its own bracket, strings read whole; anything else runs to the
 *  next space. */
function valueEnd(text: string, at: number): number {
  const open = text[at];
  if (open !== "{" && open !== "[") {
    let i = at;
    while (i < text.length && !/\s/.test(text[i] ?? "")) i += 1;
    return i;
  }
  let depth = 0;
  let quoted = false;
  for (let i = at; i < text.length; i += 1) {
    const c = text[i];
    if (quoted) {
      if (c === "\\") i += 1;
      else if (c === '"') quoted = false;
    } else if (c === '"') quoted = true;
    else if (c === "{" || c === "[") depth += 1;
    else if (c === "}" || c === "]") {
      depth -= 1;
      if (depth === 0) return i + 1;
    }
  }
  return -1;
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

/** The `added_rows` pages of the search's file: each `knowledge.grep` answer's lines give
 *  documents by (namespace, source_uri), each `memory.list` answer's entries memory ids;
 *  every other field is ignored and a key seen twice kept once. Documents come first, by
 *  namespace in the order found, then memory ids, ADDED_PAGE_KEYS a page. Throws with the
 *  words shown for a file with no answer, or a value that is neither answer. */
export function parseAddedFile(text: string): AddedRowsPage[] {
  const documents = new Map<string, string[]>();
  const memories: string[] = [];
  const seen = new Set<string>();
  let at = 0;
  let n = 0;
  for (;;) {
    while (at < text.length && /\s/.test(text[at] ?? "")) at += 1;
    if (at === text.length) break;
    n += 1;
    const end = valueEnd(text, at);
    let value: unknown;
    try {
      if (end < 0) throw new Error("unclosed");
      value = JSON.parse(text.slice(at, end));
    } catch {
      throw new Error(notAnAnswer(n));
    }
    at = end;
    if (isRecord(value) && Array.isArray(value["lines"])) {
      for (const line of value["lines"] as unknown[]) {
        if (!isRecord(line)) continue;
        const ns = String(line["namespace"] ?? "");
        const uri = String(line["source_uri"] ?? "");
        const key = JSON.stringify([ns, uri]);
        if (ns && uri && !seen.has(key)) {
          seen.add(key);
          documents.set(ns, [...(documents.get(ns) ?? []), uri]);
        }
      }
    } else if (isRecord(value) && Array.isArray(value["entries"])) {
      for (const entry of value["entries"] as unknown[]) {
        const id = isRecord(entry) ? String(entry["memory_id"] ?? "") : "";
        const key = JSON.stringify(["", id]);
        if (id && !seen.has(key)) {
          seen.add(key);
          memories.push(id);
        }
      }
    } else {
      throw new Error(notAnAnswer(n));
    }
  }
  if (n === 0) throw new Error(NO_ANSWERS);
  const pages: AddedRowsPage[] = [];
  for (const [ns, uris] of documents) {
    for (let i = 0; i < uris.length; i += ADDED_PAGE_KEYS) {
      pages.push({ namespace: ns, documents: uris.slice(i, i + ADDED_PAGE_KEYS) });
    }
  }
  for (let i = 0; i < memories.length; i += ADDED_PAGE_KEYS) {
    pages.push({ memories: memories.slice(i, i + ADDED_PAGE_KEYS) });
  }
  return pages;
}

/** `text` as one shell word: single-quoted, each quote closed, escaped and reopened. */
function quoted(text: string): string {
  return `'${text.replaceAll("'", "'\\''")}'`;
}

const SEARCH_SCRIPT = `#!/bin/sh
# The identifier search: every answer is appended to rows.json, the file
# \`loom erasure speaker preview --add-rows rows.json\` and the dashboard read.
set -eu
out=rows.json
namespaces=''
cursor=''
while :; do
  if [ -n "$cursor" ]; then
    page=$(loom call namespace.list limit:=2000 cursor="$cursor")
  else
    page=$(loom call namespace.list limit:=2000)
  fi
  namespaces="$namespaces $(printf '%s' "$page" | jq -r '.rows[].namespace')"
  cursor=$(printf '%s' "$page" | jq -r '.next_cursor // empty')
  [ -n "$cursor" ] || break
done

search() {
  for ns in $namespaces; do
    cursor=''
    while :; do
      if [ -n "$cursor" ]; then
        page=$(loom call knowledge.grep pattern="$1" namespace="$ns" \\
          ignore_case:=true limit:=1000 cursor="$cursor")
      else
        page=$(loom call knowledge.grep pattern="$1" namespace="$ns" \\
          ignore_case:=true limit:=1000)
      fi
      printf '%s\\n' "$page" >> "$out"
      cursor=$(printf '%s' "$page" | jq -r '.next_cursor // empty')
      [ -n "$cursor" ] || break
    done
    offset=0
    while :; do
      page=$(loom call memory.list namespace="$ns" agent='*' user_id='*' session_id='*' \\
        contains="$1" offset:="$offset")
      printf '%s\\n' "$page" >> "$out"
      [ "$(printf '%s' "$page" | jq -r '.truncated')" = true ] || break
      offset=$((offset + $(printf '%s' "$page" | jq -r '.rows_read')))
    done
  done
}

`;

/** The identifier search as a POSIX shell script for a preview's `search_forms`: per form
 *  and per namespace the caller lists, every page of `knowledge.grep` (any case, 1,000
 *  lines a call, following `next_cursor`) and of `memory.list` over every agent, user and
 *  session (`offset` advanced by `rows_read` until `truncated` is false), each answer
 *  appended to rows.json. */
export function searchCommands(forms: string[]): string {
  return SEARCH_SCRIPT + forms.map((f) => `search ${quoted(f)}\n`).join("");
}

/** The pages that add `rows` again: documents by namespace, memory ids with theirs. */
export function pagesOf(rows: { namespace: string; key: string; kind: string }[]): AddedRowsPage[] {
  const documents = new Map<string, string[]>();
  const memories = new Map<string, string[]>();
  for (const r of rows) {
    const into = r.kind === "document" ? documents : memories;
    into.set(r.namespace, [...(into.get(r.namespace) ?? []), r.key]);
  }
  const pages: AddedRowsPage[] = [];
  for (const [ns, keys] of documents) {
    for (let i = 0; i < keys.length; i += ADDED_PAGE_KEYS) {
      pages.push({ namespace: ns, documents: keys.slice(i, i + ADDED_PAGE_KEYS) });
    }
  }
  for (const [ns, keys] of memories) {
    for (let i = 0; i < keys.length; i += ADDED_PAGE_KEYS) {
      pages.push({ namespace: ns, memories: keys.slice(i, i + ADDED_PAGE_KEYS) });
    }
  }
  return pages;
}
