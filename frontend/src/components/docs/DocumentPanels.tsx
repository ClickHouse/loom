import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { CoversPanel } from "./CoversPanel";
import { ReportsPanel } from "./ReportsPanel";
import { StaleHistory } from "./StaleHistory";

export interface DocumentPanelsProps {
  place: { org: string; namespace: string };
  sourceUri: string;
}

/** The document view's living-documents panels: its open outdated reports, the code it
 *  covers and its stale history. One chunk, loaded when a document opens. */
export function DocumentPanels({ place, sourceUri }: DocumentPanelsProps) {
  // The reports op shows an administrator everyone's reports, anyone else their own.
  const admin = useNamespaceRoleRead(place.namespace).role === "admin";
  return (
    <>
      <ReportsPanel place={place} sourceUri={sourceUri} admin={admin} />
      <CoversPanel place={place} sourceUri={sourceUri} />
      <StaleHistory place={place} sourceUri={sourceUri} />
    </>
  );
}
