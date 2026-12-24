import { lazy, Suspense, useReducer, useState, type ReactNode } from "react";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { focusInMain } from "../components/ui/ListState";
import { TabTrigger } from "../components/ui/TabTrigger";
import type { PlaceNoun } from "../lib/knowledgeSources";
import { oneOf } from "../lib/oneOf";
import { setViewParam } from "../lib/state";
import { useUrlParam } from "../lib/useUrlParam";
import type { SourceAdding } from "./Catalogue";
import { LiveTab } from "./live/LiveTab";

const Catalogue = lazy(() => import("./Catalogue").then((m) => ({ default: m.Catalogue })));

export type SourcesTab = "sources" | "catalogue" | "live";

/** One name per tab of the Library's Sources panel. */
export const SOURCES_TABS: Record<SourcesTab, string> = { sources: "Sources", catalogue: "Catalogue", live: "Live" };
const TAB_IDS = Object.keys(SOURCES_TABS) as SourcesTab[];
const TABS_LABEL = "Document sources";

/** The tab an address's `sources_tab` value opens: an unknown value or none is Sources. */
export function sourcesTabOf(value: string | null): SourcesTab {
  return oneOf(TAB_IDS, value) ?? "sources";
}

/**
 * The Library's Sources panel: the namespace's document sources, their catalogue cards and
 * its live sources, one tab each, for every reader. The open tab is in the address
 * (`?sources_tab=`; none is Sources), so a link opens it. A tab is mounted only while it
 * is open, so the Catalogue and Live read only when shown, never on the Library's load,
 * and a server that does not serve the catalogue drops its tab. `onTabChange` tells the
 * panel which tab opened, so it reads what its Sources tab shows only there.
 */
export function SourcesTabs({
  list,
  org,
  namespace,
  admin,
  noun,
  adding,
  onTabChange,
  onChanged,
}: {
  list: ReactNode;
  org: string;
  namespace: string;
  /** The caller administers the namespace: their cards carry spend, rate and lint. */
  admin: boolean;
  noun: PlaceNoun;
  /** What the Sources tab answers about adding a source, for the empty Catalogue's words. */
  adding: SourceAdding;
  onTabChange?: (tab: SourcesTab) => void;
  /** The Catalogue changed a source, by applying a move of its card's mode advice: the
   *  Sources list reads again, so its Mode column shows the new mode. */
  onChanged: () => void;
}) {
  // `setViewParam` patches the address without drawing its readers again: the page draws
  // again itself, and an unknown value reads as Sources.
  const [, redraw] = useReducer((n: number) => n + 1, 0);
  // The server answered that it does not serve the catalogue: its tab leaves.
  const [catalogueAbsent, setCatalogueAbsent] = useState(false);
  const shown = catalogueAbsent ? TAB_IDS.filter((id) => id !== "catalogue") : TAB_IDS;
  const tab = oneOf(shown, useUrlParam("sources_tab")) ?? "sources";
  const select = (next: SourcesTab) => {
    setViewParam("sources_tab", next === "sources" ? null : next);
    redraw();
    onTabChange?.(next);
  };
  // The empty Catalogue's Show Sources leaves with the Catalogue: the focus goes to the
  // Sources tab once it is drawn.
  const showSources = () => {
    select("sources");
    requestAnimationFrame(() =>
      focusInMain(
        document.querySelector<HTMLElement>(`[aria-label="${TABS_LABEL}"] [role="tab"][data-state="active"]`),
      ),
    );
  };
  return (
    <Tabs value={tab} onValueChange={(v) => select(sourcesTabOf(v))}>
      <Tabs.TriggersList className="mb-3" aria-label={TABS_LABEL}>
        {shown.map((id) => (
          <TabTrigger key={id} value={id}>
            {SOURCES_TABS[id]}
          </TabTrigger>
        ))}
      </Tabs.TriggersList>
      <Tabs.Content value="sources">{list}</Tabs.Content>
      {/* Its content mounts while the tab is open, so each switch to it reads again. */}
      {!catalogueAbsent && (
        <Tabs.Content value="catalogue">
          <Suspense fallback={null}>
            <Catalogue
              org={org}
              namespace={namespace}
              admin={admin}
              noun={noun}
              adding={adding}
              onShowSources={showSources}
              onApplied={onChanged}
              onAbsent={() => {
                setCatalogueAbsent(true);
                select("sources");
              }}
            />
          </Suspense>
        </Tabs.Content>
      )}
      <Tabs.Content value="live">
        <LiveTab org={org} namespace={namespace} />
      </Tabs.Content>
    </Tabs>
  );
}
