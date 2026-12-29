import { lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { readCatalog, type CatalogCard } from "../api/catalog";
import { ListTime, Loading, SectionHeading } from "../components/ui";
import { ListState } from "../components/ui/ListState";
import { EDIT_CARD, mergeCatalog } from "../lib/catalogCard";
import { fmtInt } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import type { PlaceNoun } from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/opAbsent";
import { CatalogueCard } from "./CatalogueCard";
import { CatalogueComposites } from "./CatalogueComposites";

const SourceCardDialog = lazy(() => import("../flows/SourceCardDialog").then((m) => ({ default: m.SourceCardDialog })));

export const CATALOGUE_CUT = "More cards than this view reads. List them all with";
export const LINT_ABSENT = "Lint findings are not available from this server.";

// What a card says of its source, in the parts an agent's catalogue read fills by default:
// its description, its example questions, and its state and clocks.
const CARD_SAYS = "what it holds, the questions it answers and how current it is";
/** The tab's opening line, to every reader. */
const CATALOGUE_INTRO = `The catalogue holds a card for each source: ${CARD_SAYS}. Agents and the assistant read the catalogue to choose where to look before they search.`;
/** What the empty tab says will show, where a source can be added. */
const CARD_TO_COME = `Once a source is added, its card shows here: ${CARD_SAYS}.`;
/** The opening line's addition for a namespace admin: what only their cards carry, and
 *  where a source's card is edited. */
const adminIntro = (noun: PlaceNoun) =>
  `You administer this ${noun}, so the cards also show spend over the last 30 days, upstream rate and lint findings, and ${EDIT_CARD} on a source's card changes it.`;

/** Who the Sources tab lets add a source here: `you` when it offers this reader Add a
 *  source, `others` when only the place's writers and admins can, and null when adding is
 *  turned off on the deployment, the place takes no new sources, or the list has not been
 *  read. */
export type WhoAdds = "you" | "others" | null;

type Read =
  | { kind: "loading" }
  | { kind: "error"; error: unknown }
  | { kind: "ready"; catalog: ReturnType<typeof mergeCatalog>; cut: boolean };

/**
 * The Library's Catalogue tab: a line saying what the catalogue is, in every state, then
 * each source's card as the server answers this caller, in the server's order, then the
 * repositories' document sets, the pushed sets and the namespace's composite reads
 * (`CatalogueComposites`, which reads its own list). It reads when it is shown (each switch
 * to the tab mounts it again), on Refresh, when an Edit card dialog it opened closes and
 * when a move of a card's mode advice is applied. A namespace admin's read asks for the lint
 * findings; what the cards show beyond a reader's is only what the server sent, so a
 * reader's tab is the API's answer to them. An applied move also calls `onApplied`, and a
 * server that does not serve the catalogue `onAbsent`.
 */
export function Catalogue({
  org,
  namespace,
  admin,
  noun,
  whoAdds,
  onShowSources,
  onApplied,
  onAbsent,
}: {
  org: string;
  namespace: string;
  admin: boolean;
  noun: PlaceNoun;
  /** Who adds a source, as the Sources tab answers it: what the empty tab says. */
  whoAdds: WhoAdds;
  /** Opens the Sources tab, where Add a source is: the empty tab's action. */
  onShowSources: () => void;
  /** A move of a card's mode advice was applied: the source's mode changed. */
  onApplied: () => void;
  onAbsent: () => void;
}) {
  const [read, setRead] = useState<Read>({ kind: "loading" });
  const [busy, setBusy] = useState(true);
  // Bumped by Refresh, Retry, a closed Edit card dialog and an applied move: the tab reads
  // again.
  const [nonce, setNonce] = useState(0);
  const [editing, setEditing] = useState<string | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      setBusy(true);
      try {
        const answer = await readCatalog({ org, namespace }, { lint: admin, signal });
        if (!live()) return;
        setRead({ kind: "ready", catalog: mergeCatalog(answer.pages), cut: answer.cut });
      } catch (e) {
        if (!live()) return;
        if (isOpAbsent(e)) {
          onAbsent();
          return;
        }
        setRead({ kind: "error", error: e });
      }
      setBusy(false);
    },
    [org, namespace, admin, nonce],
  );
  const again = () => setNonce((n) => n + 1);

  // Plain text, not a heading: the tab's name is its title. It shows while the tab reads and
  // after a failed read too, since what the tab is does not wait on its answer.
  const intro = (
    <p className="text-sm text-text-muted">
      {CATALOGUE_INTRO}
      {admin && ` ${adminIntro(noun)}`}
    </p>
  );
  if (read.kind !== "ready")
    return (
      <div className="space-y-4">
        {intro}
        {read.kind === "loading" ? (
          <Loading label="Loading the catalogue" />
        ) : (
          <ListState kind="error" things="the catalogue" error={read.error} onRetry={again} />
        )}
      </div>
    );
  const { repositorySets, pushedSets, summary, lintIgnored } = read.catalog;
  // An approved composite read shows once, in the Composite reads section below.
  const sources = read.catalog.sources.filter((c) => c.type !== "composite");
  const siblings = sources.filter((c) => c.type === "source").map((c) => c.name);
  const cards = (list: CatalogCard[], level: 3 | 4) => (
    <ul className="space-y-3">
      {list.map((card) => (
        <li key={`${card.type}/${card.namespace}/${card.name}`}>
          <CatalogueCard
            card={card}
            summary={summary}
            org={org}
            level={level}
            onApplied={() => {
              again();
              onApplied();
            }}
            onEdit={admin && card.type === "source" ? () => setEditing(card.name) : undefined}
          />
        </li>
      ))}
    </ul>
  );
  const empty = !sources.length && !repositorySets.length && !pushedSets.length;
  return (
    <div className="space-y-4" aria-busy={busy || undefined}>
      {intro}
      <div className="flex flex-wrap items-center justify-end gap-3">
        {admin && lintIgnored && <p className="mr-auto text-sm text-text-muted">{LINT_ABSENT}</p>}
        <Button type="secondary" htmlType="button" iconLeft="refresh" onClick={again}>
          Refresh
        </Button>
      </div>
      {empty ? (
        <ListState
          kind="empty"
          icon="cards"
          // The title promises no source: a place that takes no new sources gets none.
          title={`No source in this ${noun}`}
          // What a card will show, then who adds a source; nothing where none can be added.
          description={
            whoAdds === "you"
              ? `${CARD_TO_COME} Add a source from the Sources tab.`
              : whoAdds === "others"
                ? `${CARD_TO_COME} The ${noun}'s writers and admins add sources.`
                : undefined
          }
          // Secondary: the Library page already shows its primary Add, in the header or in
          // the empty Library.
          action={whoAdds === "you" ? { label: "Show Sources", onClick: onShowSources, type: "secondary" } : undefined}
        />
      ) : (
        <>
          {sources.length > 0 && cards(sources, 3)}
          {repositorySets.length > 0 && (
            <section className="space-y-2">
              <SectionHeading label="Repository document sets" level={3} count={repositorySets.length} />
              {cards(repositorySets, 4)}
            </section>
          )}
          {pushedSets.length > 0 && (
            <section className="space-y-2">
              <SectionHeading label="Pushed sets" level={3} count={pushedSets.length} />
              <ul className="divide-y divide-border text-sm">
                {pushedSets.map((set) => (
                  <li key={`${set.namespace}/${set.tag}`} className="flex flex-wrap items-center gap-x-3 py-1.5">
                    <span className="font-mono text-xs">{set.tag}</span>
                    <span>{`${fmtInt(set.documents)} ${set.documents === 1 ? "document" : "documents"}`}</span>
                    {set.newest_at && (
                      <span className="text-text-muted">
                        newest <ListTime time={set.newest_at} quiet />
                      </span>
                    )}
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
      <CatalogueComposites org={org} namespace={namespace} admin={admin} refresh={nonce} onChanged={again} />
      {read.cut && (
        <p className="text-sm text-text-muted">
          {CATALOGUE_CUT} <code>loom sources catalog</code>.
        </p>
      )}
      {editing && (
        <Suspense fallback={null}>
          <SourceCardDialog
            org={org}
            namespace={namespace}
            name={editing}
            siblings={siblings}
            onClose={() => {
              setEditing(null);
              again();
            }}
          />
        </Suspense>
      )}
    </div>
  );
}
