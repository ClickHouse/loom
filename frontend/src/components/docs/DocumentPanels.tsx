import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { CoversPanel, type CoversPanelProps } from "./CoversPanel";
import { ReportsPanel } from "./ReportsPanel";
import { StaleHistory } from "./StaleHistory";

export type DocumentPanelsProps = CoversPanelProps;

/** The document view's living-documents panels: its open outdated reports, the code it
 *  covers and its stale history. One chunk, loaded when a document opens. */
export function DocumentPanels(props: DocumentPanelsProps) {
  const { place, sourceUri } = props;
  // The reports op shows an administrator everyone's reports, anyone else their own.
  const admin = useNamespaceRoleRead(place.namespace).role === "admin";
  return (
    <>
      <ReportsPanel place={place} sourceUri={sourceUri} admin={admin} />
      <CoversPanel {...props} />
      <StaleHistory place={place} sourceUri={sourceUri} />
    </>
  );
}
