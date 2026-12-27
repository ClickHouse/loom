import type { MyNamespaceEntry, WhoAmI } from "../../api";
import { roleOnRow } from "../../lib/namespaceUpdate";

/** The active namespaces of `org` that `whoami` administers, by name, sorted: each list_mine
 *  row by its own role (`roleOnRow`, a repository's own for a row of kind `code`). Health
 *  shows its Sources tab to whoever administers one, a namespace admin's tab reads each of
 *  them, and the Audit log's Reads tab offers them in its Namespace filter. */
export function administered(whoami: WhoAmI | null, mine: MyNamespaceEntry[] | null, org: string): string[] {
  if (!whoami || !mine) return [];
  return mine
    .filter((m) => m.status !== "pending" && roleOnRow(whoami, mine, m, org) === "admin")
    .map((m) => m.namespace)
    .sort();
}
