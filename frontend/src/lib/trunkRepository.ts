import { useEffect, useState } from "react";
import type { MyNamespaceEntry } from "../api";
import type { CodeRepoSummary } from "../api/code";
import { kindOf, trunkRepository } from "./namespace";
import { knownCodeRepos, sharedCodeRepos } from "./sharedReads";

/** Whether `namespace` is a repository's trunk, and which: `repository` is its `owner/name`,
 *  "" when it is not one. `code.repos` (shared, cached 120 s) is read only when `wanted` and
 *  the namespace is a code namespace, and asked again at each one; any other answers at once,
 *  with no read. `loading` holds until the read answers, and a failed read answers "not a
 *  trunk". The shared read's last answer, past its 120 s too, comes before this hook's own:
 *  it answers from the first render (Memories mounts after App asked, the drawer opens
 *  later), so a trunk's page draws no frame of the memory page's writes, and it holds the
 *  newest rows whoever asked. */
export function useTrunkRepository(
  org: string,
  namespace: string,
  mine: readonly MyNamespaceEntry[] | null,
  wanted: boolean,
): { loading: boolean; repository: string } {
  const asks = wanted && kindOf(namespace, mine) === "code";
  // The rows code.repos answered for `org`.
  const [read, setRead] = useState<{ org: string; rows: CodeRepoSummary[] } | null>(null);
  useEffect(() => {
    if (!asks) return;
    let live = true;
    sharedCodeRepos(org)
      .then((rows) => live && setRead({ org, rows }))
      .catch(() => live && setRead({ org, rows: [] }));
    return () => {
      live = false;
    };
  }, [org, namespace, asks]);
  if (!asks) return { loading: false, repository: "" };
  // A failed read leaves the shared read no answer: this hook's own `[]` says "not a trunk".
  const rows = knownCodeRepos(org) ?? (read?.org === org ? read.rows : undefined);
  if (!rows) return { loading: true, repository: "" };
  return { loading: false, repository: trunkRepository(namespace, rows) };
}
