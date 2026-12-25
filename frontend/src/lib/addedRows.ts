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

/** What JSON allows between values, as the SDK's parser skips it. */
const JSON_SPACE = /[ \t\n\r]/;

/** Where the JSON value starting at `at` ends, or -1 when the text ends first: an object
 *  or a list closes at its own bracket, strings read whole; anything else runs to the
 *  next JSON whitespace. */
function valueEnd(text: string, at: number): number {
  const open = text[at];
  if (open !== "{" && open !== "[") {
    let i = at;
    while (i < text.length && !JSON_SPACE.test(text[i] ?? "")) i += 1;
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

/** A namespace, address or memory id of item `n`: "" for null or a missing one, which is
 *  skipped; throws for any value that is no string, which no answer writes. */
function keyOf(value: unknown, n: number): string {
  if (value === undefined || value === null) return "";
  if (typeof value !== "string") throw new Error(notAnAnswer(n));
  return value;
}

/** The `added_rows` pages of the search's file: each `knowledge.grep` answer's lines give
 *  documents by (namespace, source_uri), each `memory.list` answer's entries memory ids;
 *  every other field, a line or entry that is no object, and a null or missing key are
 *  ignored, and a key seen twice kept once. Documents come first, by namespace in the
 *  order found, then memory ids, ADDED_PAGE_KEYS a page. Throws with the words shown for a
 *  file with no answer, or a value that is neither answer: one JSON refuses (`NaN`), or a
 *  key that is no string, too. */
export function parseAddedFile(text: string): AddedRowsPage[] {
  const documents = new Map<string, string[]>();
  const memories: string[] = [];
  const seen = new Set<string>();
  let at = 0;
  let n = 0;
  for (;;) {
    while (at < text.length && JSON_SPACE.test(text[at] ?? "")) at += 1;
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
        const ns = keyOf(line["namespace"], n);
        const uri = keyOf(line["source_uri"], n);
        const key = JSON.stringify([ns, uri]);
        if (ns && uri && !seen.has(key)) {
          seen.add(key);
          keysOf(documents, ns).push(uri);
        }
      }
    } else if (isRecord(value) && Array.isArray(value["entries"])) {
      for (const entry of value["entries"] as unknown[]) {
        const id = isRecord(entry) ? keyOf(entry["memory_id"], n) : "";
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
  return addedPages(documents, new Map([["", memories]]));
}

/** The list `keys` holds under `ns`, made empty the first time. */
function keysOf(keys: Map<string, string[]>, ns: string): string[] {
  let list = keys.get(ns);
  if (list === undefined) {
    list = [];
    keys.set(ns, list);
  }
  return list;
}

/** Keys as `added_rows` pages, ADDED_PAGE_KEYS of a kind a page, in the order given: the
 *  documents of each namespace, then the memory ids of each, those under "" in pages with
 *  no namespace, which the server resolves. The SDK's `added_pages`. */
function addedPages(documents: Map<string, string[]>, memories: Map<string, string[]>): AddedRowsPage[] {
  const pages: AddedRowsPage[] = [];
  for (const [ns, uris] of documents) {
    for (let i = 0; i < uris.length; i += ADDED_PAGE_KEYS) {
      pages.push({ namespace: ns, documents: uris.slice(i, i + ADDED_PAGE_KEYS) });
    }
  }
  for (const [ns, ids] of memories) {
    for (let i = 0; i < ids.length; i += ADDED_PAGE_KEYS) {
      pages.push({ ...(ns ? { namespace: ns } : {}), memories: ids.slice(i, i + ADDED_PAGE_KEYS) });
    }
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
# A form, a namespace and a cursor go to \`loom call\` as JSON (name:=...): a
# text sent as name=TEXT that starts with @ would be read as a file name.
# The namespaces are held one JSON string a line, split on lines alone and
# never expanded as file names, so a name with a space or a * stays one name.
set -euf
IFS='
'
out=rows.json
err=$(mktemp)
trap 'rm -f "$err"' EXIT
namespaces=''
cursor=null
while :; do
  if [ "$cursor" != null ]; then
    page=$(loom call namespace.list limit:=2000 cursor:="$cursor")
  elif ! page=$(loom call namespace.list limit:=2000 2>"$err"); then
    # Listing the org takes an org admin: refused for that, search the namespaces
    # you hold a role in; any other failure stops the search with its error.
    grep -qF '[AUTH_INSUFFICIENT]' "$err" || { cat "$err" >&2; exit 1; }
    echo 'Searching the namespaces you hold a role in.' >&2
    page=$(loom call namespace.list_mine)
    namespaces=$(printf '%s' "$page" | jq -c '.rows[] | select(.status == "active") | .namespace')
    break
  fi
  namespaces="$namespaces
$(printf '%s' "$page" | jq -c '.rows[].namespace')"
  cursor=$(printf '%s' "$page" | jq -c '.next_cursor')
  [ "$cursor" != null ] || break
done

search() {
  form=$(printf '%s' "$1" | jq -Rs .)
  for ns in $namespaces; do
    cursor=null
    while :; do
      if [ "$cursor" != null ]; then
        page=$(loom call knowledge.grep pattern:="$form" namespace:="$ns" \\
          ignore_case:=true limit:=1000 cursor:="$cursor")
      else
        page=$(loom call knowledge.grep pattern:="$form" namespace:="$ns" \\
          ignore_case:=true limit:=1000)
      fi
      printf '%s\\n' "$page" >> "$out"
      cursor=$(printf '%s' "$page" | jq -c '.next_cursor')
      [ "$cursor" != null ] || break
    done
    offset=0
    while :; do
      page=$(loom call memory.list namespace:="$ns" agent='*' user_id='*' session_id='*' \\
        contains:="$form" offset:="$offset")
      printf '%s\\n' "$page" >> "$out"
      [ "$(printf '%s' "$page" | jq -r '.truncated')" = true ] || break
      offset=$((offset + $(printf '%s' "$page" | jq -r '.rows_read')))
    done
  done
}

`;

/** A control or format character: a chat member sets their own display name, and such a
 *  character in a copied script would act on the terminal or hide what the script says. */
const UNPRINTABLE = /[\p{Cc}\p{Cf}]/u;

/** The identifier search as a POSIX shell script for a preview's `search_forms`: per form
 *  and per namespace the caller lists (`namespace.list`, or for a caller it refuses
 *  `AUTH_INSUFFICIENT` the namespaces it holds a role in; any other failure stops the
 *  script), every page of `knowledge.grep` (any case, 1,000 lines a call, following
 *  `next_cursor`) and of `memory.list` over every agent, user and session (`offset`
 *  advanced by `rows_read` until `truncated` is false), each answer appended to rows.json.
 *  A form, a namespace and a cursor are sent as JSON, and the namespaces are split on lines
 *  alone with no file name expansion; a form that holds a control or format character is
 *  left out. */
export function searchCommands(forms: string[]): string {
  return (
    SEARCH_SCRIPT +
    forms
      .filter((f) => !UNPRINTABLE.test(f))
      .map((f) => `search ${quoted(f)}\n`)
      .join("")
  );
}

/** The pages that add `rows` again: documents by namespace, memory ids with theirs. */
export function pagesOf(rows: { namespace: string; key: string; kind: string }[]): AddedRowsPage[] {
  const documents = new Map<string, string[]>();
  const memories = new Map<string, string[]>();
  for (const r of rows) keysOf(r.kind === "document" ? documents : memories, r.namespace).push(r.key);
  return addedPages(documents, memories);
}
