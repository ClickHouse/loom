import { useEffect, useState } from "react";
import type { MyNamespaceEntry } from "../api";
import { useNamespaceRoleRead, type NamespaceRoleRead } from "./namespaceRole";
import { roleOnRepository } from "./namespaceUpdate";
import { currentMine, sharedMine } from "./sharedReads";
import { useStore } from "./state";

/** The caller's grant rows in `org`, for a gate that wants the direct grant even under an
 *  admin claim read as admin everywhere (`adminEverywhere`), whose role read skips list_mine:
 *  the store's rows, else, when `enabled`, one shared list_mine of this page's own. `loading`
 *  until either answers; null rows after a failed read. */
export function useGrantRows(org: string, enabled: boolean): { rows: MyNamespaceEntry[] | null; loading: boolean } {
  // A repository card can belong to another org. The shell's grants are for the open org only.
  const myNamespaces = useStore((s) => (s.identity && s.identity.org !== org ? null : s.myNamespaces));
  const whoami = useStore((s) => s.whoami);
  const [read, setRead] = useState<{
    org: string;
    whoami: typeof whoami;
    request: ReturnType<typeof sharedMine>;
    rows: MyNamespaceEntry[] | null;
  } | null>(null);
  useEffect(() => {
    if (!enabled || myNamespaces !== null) return;
    let live = true;
    const request = sharedMine(org);
    request.then(
      (rows) => live && setRead({ org, whoami, request, rows }),
      () => live && setRead({ org, whoami, request, rows: null }),
    );
    return () => {
      live = false;
    };
  }, [enabled, org, myNamespaces, whoami]);
  if (myNamespaces !== null) return { rows: myNamespaces, loading: false };
  if (read?.org !== org || read.whoami !== whoami) return { rows: null, loading: enabled };
  return { rows: currentMine(org, read.request) ? read.rows : null, loading: false };
}

/** The caller's role on a repository's `namespace` of `org` (`roleOnRepository`) and the rows
 *  it is read from, as `useNamespaceRoleRead` answers a namespace's. The rows are read under
 *  an admin claim too: an org or platform admin's own reach covers no repository, so they
 *  decide its role there, beside a platform admin's read of one. Auth off checks nothing,
 *  and reads none; nor does a caller that is not `enabled` (its namespace is no
 *  repository). */
export function useRepositoryRoleRead(org: string, namespace: string, enabled = true): NamespaceRoleRead {
  const whoami = useStore((s) => s.whoami);
  const read = useGrantRows(org, enabled && whoami?.authenticated !== false);
  return { ...read, role: roleOnRepository(whoami, read.rows, namespace, org) };
}

/** The role read of a place that may be a repository: the repository's own
 *  (`useRepositoryRoleRead`) when `repository`, else the namespace's
 *  (`useNamespaceRoleRead`). Both are asked at every render, as hooks are, and the
 *  repository's reads nothing for a namespace that is none. */
export function useRoleRead(org: string, namespace: string, repository: boolean): NamespaceRoleRead {
  const namespaceRead = useNamespaceRoleRead(namespace);
  const repositoryRead = useRepositoryRoleRead(org, namespace, repository);
  return repository ? repositoryRead : namespaceRead;
}
