import type { RestsOnOut, TextOwner } from "../../api/knowledge";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { BuiltFromPanel, type BuiltFromPanelProps } from "./BuiltFromPanel";
import { CoversPanel, type CoversPanelProps } from "./CoversPanel";
import { LinksPanel } from "./LinksPanel";
import { PropertiesPanel } from "./PropertiesPanel";
import { ReportsPanel } from "./ReportsPanel";
import { RestsOnPanel } from "./RestsOnPanel";
import { StaleHistory } from "./StaleHistory";

export type DocumentPanelsProps = CoversPanelProps &
  Pick<BuiltFromPanelProps, "derivedFrom" | "onOpen"> & {
    /** `knowledge.get`'s `properties` and `facets`. */
    properties: Record<string, string> | null | undefined;
    facets?: Record<string, string[]> | null;
    /** `knowledge.get`'s `rests_on` and `text_owner`. */
    restsOn: readonly RestsOnOut[] | null | undefined;
    owner: TextOwner | null | undefined;
    /** Moves the focus to the decision mark's callout. */
    onShowDecisionMark: () => void;
    /** Reads the document again, keeping the view mounted. */
    onReread: () => void;
  };

/** The document view's living-documents panels: its open outdated reports, the code it
 *  covers, the decisions it rests on, what it was built from and what was built from it,
 *  its links, its stale history, and its properties and facets. One chunk, loaded when a
 *  document opens. */
export function DocumentPanels({
  derivedFrom,
  onOpen,
  properties,
  facets,
  restsOn,
  owner,
  onShowDecisionMark,
  onReread,
  ...props
}: DocumentPanelsProps) {
  const { place, sourceUri } = props;
  // The reports op shows an administrator everyone's reports, anyone else their own.
  const admin = useNamespaceRoleRead(place.namespace).role === "admin";
  return (
    <>
      <ReportsPanel place={place} sourceUri={sourceUri} admin={admin} />
      <CoversPanel {...props} />
      <RestsOnPanel restsOn={restsOn} owner={owner} onShowMark={onShowDecisionMark} onRetry={onReread} />
      <BuiltFromPanel place={place} sourceUri={sourceUri} derivedFrom={derivedFrom} onOpen={onOpen} />
      <LinksPanel place={place} sourceUri={sourceUri} onOpen={onOpen} />
      <StaleHistory place={place} sourceUri={sourceUri} />
      <PropertiesPanel properties={properties} facets={facets} place={place} sourceUri={sourceUri} />
    </>
  );
}
