import { NamespaceVectorSearchControl } from "../NamespaceVectorSearchControl";
import { NOTHING_TO_SET } from "./tabs";

const NOTHING = <p className="m-0 text-sm text-text-muted">{NOTHING_TO_SET}</p>;

/** A namespace's or a collection's vector search methods: `namespace` is the collection's
 *  `col-` address for a collection. `readOnly` (the settings below admin) shows the rows
 *  with no change control. Where there is nothing to choose (a server without the
 *  operations, a repository, whose code index is not set here) the tab says so. */
export function VectorSearchTab({
  org,
  namespace,
  repository = false,
  readOnly,
}: {
  org: string;
  namespace: string;
  repository?: boolean;
  readOnly: boolean;
}) {
  if (repository) return NOTHING;
  return <NamespaceVectorSearchControl org={org} namespace={namespace} readOnly={readOnly} empty={NOTHING} />;
}
