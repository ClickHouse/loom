// Where a memory applies, as the cards, the inspector and the Memories filter show it.
import type { FactScope, FactScopeFields } from "../api";

type ScopedRow = FactScopeFields & { tags?: string[] };

/** A row's scope: the server's `fact_scope`, else its tags as the server reads them (a
 *  session tag before a branch tag, a branch tag before a person tag), for a row from a
 *  server a release behind. Tags match case-sensitively, as on the server. */
export function factScopeOf(row: ScopedRow): FactScope {
  if (row.fact_scope) return row.fact_scope;
  const tags = row.tags ?? [];
  if (tags.includes("scope:session")) return "session";
  if (tags.includes("scope:branch")) return "branch";
  if (tags.includes("scope:person")) return "person";
  return "everywhere";
}

/** The branch a branch row's badge names: the server's `fact_branch`, which it leaves out
 *  when no `branch:` tag is a branch name in a line's form, else the row's `branch:` tag for
 *  a row from a server a release behind (no `fact_scope`). */
function branchOf(row: ScopedRow): string {
  if (row.fact_scope) return row.fact_branch ?? "";
  return (row.tags ?? []).find((t) => t.startsWith("branch:"))?.slice(7) ?? "";
}

function branchBadge(row: ScopedRow, ended: boolean): string {
  const branch = branchOf(row);
  if (ended) return branch ? `branch ${branch} merged` : "branch merged";
  return branch ? `branch ${branch} only` : "one branch only";
}

/** The badge of a scoped row (`session only`, `branch feat/x only`, `applies to you`), ""
 *  for a row that applies everywhere; `session ended` and `branch feat/x merged` for one
 *  the list says has ended. A person row's words are the server's label without its
 *  parentheses: only the server can tell whose the row is. */
export function scopeBadge(row: ScopedRow): string {
  switch (factScopeOf(row)) {
    case "session":
      return row.fact_scope_ended ? "session ended" : "session only";
    case "branch":
      return branchBadge(row, Boolean(row.fact_scope_ended));
    case "person":
      return row.fact_scope_label?.replace(/^\((.*)\)$/, "$1") || "applies to one person";
    default:
      return "";
  }
}

/** What a person row's badge does not say: where a memory applies is not who can read it.
 *  "" for the other scopes, and for a private note, which the namespace does not read. */
export function scopeTip(row: ScopedRow & { private?: boolean }): string {
  return factScopeOf(row) === "person" && !row.private ? "Everyone in this namespace can read it." : "";
}

/** How an undo's toast names the scope a memory went back to. */
export function scopeWords(scope: string, row: ScopedRow): string {
  if (scope === "session") return "session only";
  if (scope === "branch") return branchBadge(row, false);
  return "one person";
}
