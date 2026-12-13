import { useEffect, useState } from "react";
import { type CodeRepoDocuments, type CodeRepoSummary, type CheckStateOut, setCodeRepoDocuments } from "../../api";
import { docsText } from "../../lib/docsText";
import { sharedCodeRepos } from "../../lib/sharedReads";
import { confirmAction } from "../ConfirmDialog";
import { toastError } from "../Toast";

/** Turn on Markdown files as documents for repository `repo` (its display name), whose
 *  documents are off, once the person has read what that does: the server's
 *  `enable_effects`, or from a server that words none, what the next ingest pass does. The
 *  stored paths and link template are kept. Answers the stored option, or null when the
 *  person cancelled. */
export async function turnOnDocuments(
  org: string,
  namespace: string,
  repo: string,
  entry: Pick<CodeRepoDocuments, "paths" | "link_template" | "enable_effects">,
) {
  const ok = await confirmAction({
    title: docsText("ui.repo.enable"),
    message: entry.enable_effects || docsText("ui.repo.enable_confirm", { repo }),
    confirmLabel: docsText("ui.repo.enable"),
  });
  if (!ok) return null;
  return setCodeRepoDocuments(org, namespace, {
    enabled: true,
    paths: entry.paths,
    link_template: entry.link_template,
  });
}

/** Turn on repository documents from a check whose repository has them off: offered to a
 *  maintainer of its code namespace (`code.repos`' `my_role`), read only while such a check
 *  is shown; null for anyone else. */
export function useEnableDocuments(
  org: string,
  checks: readonly CheckStateOut[],
  onDone: () => void,
): (check: CheckStateOut) => (() => void) | null {
  const off = checks.some((c) => c.documents_off);
  const [rows, setRows] = useState<CodeRepoSummary[]>([]);
  useEffect(() => {
    if (!off) return;
    let live = true;
    sharedCodeRepos(org)
      .then((r) => live && setRows(r))
      .catch(() => live && setRows([]));
    return () => {
      live = false;
    };
  }, [org, off]);
  return (check) => {
    const row = rows.find((r) => r.namespace === check.code_namespace && r.my_role === "admin");
    const entry = row?.documents;
    if (!row || !entry) return null;
    return () =>
      void turnOnDocuments(org, row.namespace, row.repo, entry).then(
        (out) => out && onDone(),
        (e) => toastError(docsText("ui.repo.enable"), e),
      );
  };
}
