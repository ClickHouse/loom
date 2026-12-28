// The targets the Request publication dialog offers (`components/RequestPublicationDialog`).
import { isPersonalCollection } from "./namespace";

/** The targets the dialog offers for a memory read in `namespace`: that namespace first unless
 *  it is a personal collection, which is no place to publish to, then the namespaces the person
 *  reads, each once. */
export function publicationTargets(
  namespace: string,
  mine: readonly { namespace: string; status?: string }[] | null,
): string[] {
  const own = isPersonalCollection(namespace) ? [] : [namespace];
  const read = (mine ?? [])
    .filter((m) => m.status !== "pending" && !isPersonalCollection(m.namespace))
    .map((m) => m.namespace);
  return [...new Set([...own, ...read])];
}
