import { NamespaceVectorSearchControl } from "../NamespaceVectorSearchControl";
import { NOTHING_TO_SET } from "./tabs";

const NOTHING = <p className="m-0 text-sm text-text-muted">{NOTHING_TO_SET}</p>;

/** A namespace's or a collection's vector search methods, per class and scope: `namespace`
 *  is the collection's `col-` address for a collection, and a repository's namespace lists
 *  its code. `readOnly` (the settings below admin) shows the rows with no change control. A
 *  server without the operations says there is nothing to set. */
export function VectorSearchTab({ org, namespace, readOnly }: { org: string; namespace: string; readOnly: boolean }) {
  return <NamespaceVectorSearchControl org={org} namespace={namespace} readOnly={readOnly} empty={NOTHING} />;
}
