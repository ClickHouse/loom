import { useEffect, useState } from "react";
import type { MyNamespaceEntry } from "../api";
import type { CodeRepoSummary } from "../api/code";
import { kindOf, trunkRepository } from "./namespace";
import { knownCodeRepos, sharedCodeRepos } from "./sharedReads";

/** Whether `namespace` is a repository's trunk, and which: `repository` is its `owner/name`,
 *  "" when it is not one. `code.repos` (shared, cached 120 s) is read only when `wanted` and
 *  the namespace is a code namespace; any other answers at once, with no read. `loading`
 *  holds until the read answers, and a failed read answers "not a trunk". The last answer
 *  the shared read holds (Memories mounts after App asked, the drawer opens later), past its
 *  120 s too, answers from the first render while the read is asked again, so a trunk's page
 *  draws no frame of the memory page's writes. */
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
  }, [org, asks]);
  if (!asks) return { loading: false, repository: "" };
  const rows = read?.org === org ? read.rows : knownCodeRepos(org);
  if (!rows) return { loading: true, repository: "" };
  return { loading: false, repository: trunkRepository(namespace, rows) };
}
