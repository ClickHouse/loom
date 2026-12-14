/** Every string the dashboard's living-documents views compose, under its catalogue key.
 *  Notes the server renders (`MarkOut.note`, `CheckStateOut.note`) are printed as served
 *  and never rebuilt here. A `{name}` is filled by `docsText`. */
export const DOCS_TEXT = {
  // InYourSessions: what taking a namespace or a collection up gives the caller's sessions.
  "ui.sessions.memory_taken": "In your sessions: its guide and pinned memories at session start.",
  "ui.sessions.memory_plugins":
    "With the Loom coding plugins: its file rules and the documents that cover a file you read or edit.",
  "ui.sessions.documents_taken":
    "In your sessions: with the Loom coding plugins, its documents that cover a file you read or edit.",
  "ui.sessions.not_taken": "Not in your sessions.",
  "ui.sessions.inherited": "Not in this token's sessions: the person who made the token takes it up.",
  "ui.sessions.take_up": "Take it up",
  "ui.sessions.take_up_hint_memory":
    "Its guide and pinned memories at session start, and its file rules and covering documents in the coding plugins' file hook",
  "ui.sessions.take_up_hint_documents":
    "The coding plugins' file hook offers its documents that cover a file you read or edit.",
  "ui.sessions.take_up_failed": "Couldn't take it up: {error}",
  "ui.sessions.take_up_failed_named": "Couldn't take {namespace} up",
} as const;

export type DocsTextKey = keyof typeof DOCS_TEXT;

/** The string under `key`, each `{name}` replaced by `fields[name]`. */
export function docsText(key: DocsTextKey, fields: Record<string, string> = {}): string {
  return DOCS_TEXT[key].replace(/\{(\w+)\}/g, (whole, name: string) => fields[name] ?? whole);
}
