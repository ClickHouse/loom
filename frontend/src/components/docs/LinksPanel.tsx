import { memo, type ReactNode, useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import { Select } from "@clickhouse/click-ui/Select";
import {
  type AppliedOption,
  type DocumentLinks,
  documentLinks,
  type LinkDirection,
  type LinkEdge,
  type LinkGraph,
  type LinkNode,
  moreLinks,
  type NextCall,
  type OpenDocument,
} from "../../api/knowledge";
import { docsText } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { errorLine, refusalLine } from "../../lib/errorWords";
import { type Finding, findingsOf } from "../../lib/findings";
import { useAbortableEffect } from "../../lib/hooks";
import {
  DEFAULT_CONTROLS,
  type DerivedState,
  depthClampLine,
  derivedState,
  edgeWords,
  graphCutLine,
  hopGroups,
  hopHeading,
  type LinkRow,
  type LinksControls,
  linksBody,
  mergePage,
  nodeCutLine,
  nodeStateWord,
  opensInLibrary,
  relationsSeen,
  rowKey,
  storedLinks,
} from "../../lib/itemLinks";
import { notSupportedLine } from "../../lib/notApplied";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { drawnRows, MORE_SHOWN, type ShowMoreRows, useShowMore } from "../../lib/useShowMore";
import { ChoiceGroup, Loading } from "../ui";
import { BusyButton } from "../ui/BusyButton";
import { DerivedLinks } from "./DerivedLinks";
import { FindingConfirm } from "./FindingConfirm";
import { FoldedPanel } from "./FoldedPanel";

export interface LinksPanelProps {
  place: { org: string; namespace: string };
  sourceUri: string;
  /** Opens a linked document in the Library; without it the rows only name them. */
  onOpen?: OpenDocument;
}

/** The document's links, read on first open: strong links one hop away until the reader
 *  asks for two hops, a direction, some relations, the leads too or the derived links,
 *  which list apart. Every role that reads the document reads its links; the server leaves
 *  out each link the reader cannot read, uncounted. */
export function LinksPanel(props: LinksPanelProps) {
  return (
    <FoldedPanel name="item_links" label={docsText("ui.item_links.heading")}>
      {() => <LinksBody {...props} />}
    </FoldedPanel>
  );
}

/** A links answer as the section shows it: its stored links, what the server applied
 *  otherwise than asked and, for a read that asked for them, its derived links; a document
 *  missing or out of reach; or a server a release behind, which ignores `links`: a read it
 *  cannot serve, never an empty one. */
type Served = { graph: LinkGraph; applied: AppliedOption[]; derived?: DerivedState };
type Shown = Served | "missing" | "unsupported";
type Read = Shown | { error: unknown } | undefined;

/** `a` as shown to a read of `c`. A page a cut's `next` serves carries no derived link, so
 *  the first read's stay. */
function shown(a: DocumentLinks, c?: LinksControls): Shown {
  if (!a.found) return "missing";
  if (!a.graph || a.ignored.includes("links")) return "unsupported";
  const derived = c?.derived ? derivedState(a.graph, a.ignored, c.relations.length > 0) : undefined;
  return { graph: storedLinks(a.graph), applied: a.applied, derived };
}

const isServed = (r: Read): r is Served => typeof r === "object" && "graph" in r;

/** Whether `a` and `b` read the same links. */
const sameLinks = (a: LinksControls, b: LinksControls) => JSON.stringify(linksBody(a)) === JSON.stringify(linksBody(b));

function shownLine(s: "missing" | "unsupported"): string {
  return s === "missing" ? docsText("ui.item_links.missing") : notSupportedLine("links");
}

/** A relation filter the read namespace refuses: a link asserted in another namespace can
 *  read under a relation this one does not register. */
const relationRefused = (e: unknown) =>
  e instanceof ApiError && e.status === 422 && e.detail.reason === "relation_unknown";

/** A node's cut, or the graph's, to read on from: the node's address, absent for the graph's. */
type OnMore = (next: NextCall, at?: string) => void;

/** After a finding's Confirm on the row `key`: the links read again, under `notice`. */
type OnConfirmed = (key: string, notice: string) => void;

/** The stored link rows drawn in `root`. A derived row is marked apart, so a page of stored
 *  links never gives it the focus. */
const linkRows = (root: HTMLElement | null) => drawnRows(root, "data-link");

const HOP_ROWS: ShowMoreRows<LinkRow> = { key: rowKey, rows: linkRows };

const DEPTHS = [
  { value: "1", label: docsText("ui.item_links.step_one") },
  { value: "2", label: docsText("ui.item_links.step_two") },
] as const;

const DIRECTIONS: { value: LinkDirection; label: string }[] = [
  { value: "both", label: docsText("ui.item_links.both") },
  { value: "out", label: docsText("ui.item_links.outgoing") },
  { value: "in", label: docsText("ui.item_links.incoming") },
];

const IDLE = { busy: false, line: "" };

const muted = "m-0 text-xs text-text-muted";

function LinksBody({ place, sourceUri, onOpen }: LinksPanelProps) {
  const { org, namespace } = place;
  const [controls, setControls] = useState<LinksControls>(DEFAULT_CONTROLS);
  const [attempt, setAttempt] = useState(0);
  // The read shown, which stays while the next one runs (`reading`), marked busy.
  const [read, setRead] = useState<Read>();
  const [reading, setReading] = useState(true);
  // The relation filter's choices: those of the last read that filtered none, so a
  // filter costs no read of its own.
  const [seen, setSeen] = useState<string[]>([]);
  // The relations of the last read served, and the server's words for a filter it refused.
  const served = useRef<string[]>([]);
  const [refused, setRefused] = useState("");
  // The controls of the links listed, null while none are: a refused filter that goes
  // back to them is answered by the list shown (`restored`), with no read of its own.
  const listed = useRef<LinksControls | null>(null);
  const restored = useRef<LinksControls | null>(null);
  const [paging, setPaging] = useState(IDLE);
  // The line a finding's Confirm leaves over the links it read again, and the row it was
  // pressed on, which takes the focus back once that read lands.
  const [notice, setNotice] = useState("");
  const noticeLine = useRef<HTMLParagraphElement | null>(null);
  const confirmedRow = useRef("");
  // The signal of the read shown, which aborts a page of it when another read replaces it.
  const readSignal = useRef<AbortSignal | null>(null);
  const listBox = useRef<HTMLDivElement | null>(null);
  // A page that clears its cut removes the Show more that held the focus: the first row
  // the page added takes it, else the last row shown. A Show more whose cut stays keeps
  // the focus, so `more` is left false.
  const markShown = useLastPageFocus({
    loading: paging.busy,
    more: false,
    rows: () => linkRows(listBox.current),
    fallback: () => null,
  });
  useAbortableEffect(
    async (signal, live) => {
      readSignal.current = signal;
      setPaging(IDLE);
      if (controls === restored.current) {
        restored.current = null;
        setReading(false);
        return;
      }
      setReading(true);
      try {
        const answer = shown(await documentLinks(place, sourceUri, linksBody(controls), signal), controls);
        if (!live()) return;
        setRead(answer);
        setReading(false);
        served.current = controls.relations;
        listed.current = typeof answer === "string" ? null : controls;
        if (controls.relations.length === 0 && typeof answer !== "string") setSeen(relationsSeen(answer.graph));
      } catch (error) {
        if (!live()) return;
        if (relationRefused(error)) {
          // The filter goes back to the relations last served, or to none when those are
          // refused too, and the server's words show beside the relations.
          const added = controls.relations.some((r) => !served.current.includes(r));
          const back = { ...controls, relations: added ? served.current : [] };
          if (listed.current && sameLinks(back, listed.current)) restored.current = back;
          setRefused(refusalLine(error));
          setControls(back);
        } else {
          // A 404 is a document missing or outside the reader's reach, alike.
          setRead(error instanceof ApiError && error.status === 404 ? "missing" : { error });
          setReading(false);
          listed.current = null;
        }
      }
    },
    [org, namespace, sourceUri, controls, attempt],
  );

  // One page at a time: every Show more is busy while one is read. Stable, so the
  // memoised rows keep their props.
  const showMore = useCallback(
    async (next: NextCall, at?: string) => {
      const signal = readSignal.current ?? undefined;
      markShown(linkRows(listBox.current).map(([key]) => key));
      setPaging({ busy: true, line: "" });
      try {
        const page = shown(await moreLinks({ org, namespace }, next, signal));
        if (signal?.aborted) return;
        if (typeof page === "string") {
          setPaging({ busy: false, line: shownLine(page) });
          return;
        }
        setRead((r) => (isServed(r) ? { ...r, graph: mergePage(r.graph, page.graph, at) } : r));
        setPaging(IDLE);
      } catch (error) {
        if (!signal?.aborted) setPaging({ busy: false, line: errorLine(error, { read: true }) });
      }
    },
    [org, namespace, markShown],
  );

  const reread = useCallback<OnConfirmed>((key, line) => {
    confirmedRow.current = key;
    setNotice(line);
    setAttempt((n) => n + 1);
  }, []);
  // The read a Confirm started has landed: the button that held the focus went with the
  // list it replaced. The confirmed row takes it when the read draws it again. A finding
  // that moved to another item, or a row of a page the read did not repeat, is not drawn:
  // the section's line takes it then, else the list.
  useEffect(() => {
    const confirmed = confirmedRow.current;
    if (!confirmed || read === undefined) return;
    confirmedRow.current = "";
    const row = linkRows(listBox.current).find(([key]) => key === confirmed)?.[1];
    (row ?? noticeLine.current ?? listBox.current)?.focus();
  }, [read]);

  if (typeof read === "string") return <p className={muted}>{shownLine(read)}</p>;

  let body: ReactNode;
  // A Retry replaces its error with the loader; a list stays while the next read runs.
  if (read === undefined || (reading && "error" in read))
    body = <Loading label={docsText("ui.item_links.heading")} className="h-12" />;
  else if ("error" in read)
    body = (
      <div className="flex flex-wrap items-center gap-2">
        <p className="m-0 text-xs text-danger">{errorLine(read.error, { read: true })}</p>
        <Button type="secondary" htmlType="button" onClick={() => setAttempt((n) => n + 1)}>
          {docsText("ui.item_links.retry")}
        </Button>
      </div>
    );
  else
    body = (
      <>
        <LinkList
          graph={read.graph}
          applied={read.applied}
          leads={controls.leads}
          derived={read.derived !== undefined}
          pageNs={place.namespace}
          org={org}
          onOpen={onOpen}
          // A page read while the next read runs would land in the list that replaces it.
          busy={paging.busy || reading}
          onMore={showMore}
          onConfirmed={reread}
        />
        {read.derived && <DerivedLinks state={read.derived} pageNs={place.namespace} onOpen={onOpen} />}
      </>
    );
  return (
    <div className="space-y-3 text-xs">
      <Controls
        controls={controls}
        seen={seen}
        refused={refused}
        onChange={(c) => {
          setRefused("");
          setNotice("");
          confirmedRow.current = "";
          setControls(c);
        }}
      />
      {notice && (
        <p ref={noticeLine} role="alert" tabIndex={-1} className={`${muted} outline-none`}>
          {notice}
        </p>
      )}
      <div ref={listBox} tabIndex={-1} aria-busy={reading || undefined} className="space-y-3 outline-none">
        {body}
      </div>
      {paging.line && <p className="m-0 text-xs text-danger">{paging.line}</p>}
    </div>
  );
}

function Controls({
  controls,
  seen,
  refused,
  onChange,
}: {
  controls: LinksControls;
  seen: readonly string[];
  /** The server's words for the relation filter it refused last; "" for none. */
  refused: string;
  onChange: (c: LinksControls) => void;
}) {
  const derivedHintId = useId();
  const set = (patch: Partial<LinksControls>) => onChange({ ...controls, ...patch });
  const offered = [...new Set([...seen, ...controls.relations])].sort((a, b) => a.localeCompare(b));
  return (
    <div className="flex flex-wrap items-start gap-x-6 gap-y-3">
      <ChoiceGroup
        label={docsText("ui.item_links.depth")}
        value={String(controls.depth) as "1" | "2"}
        onChange={(v) => set({ depth: v === "2" ? 2 : 1 })}
        options={DEPTHS}
        inline
      />
      <div className="w-40">
        <Select
          label={docsText("ui.item_links.direction")}
          value={controls.direction}
          onSelect={(v) => set({ direction: v as LinkDirection })}
          options={DIRECTIONS}
        />
      </div>
      <Checkbox
        label={docsText("ui.item_links.leads")}
        checked={controls.leads}
        onCheckedChange={(on) => set({ leads: on === true })}
      />
      <div className="max-w-xs">
        <Checkbox
          label={docsText("ui.item_links.derived.label")}
          checked={controls.derived}
          onCheckedChange={(on) => set({ derived: on === true })}
          aria-describedby={derivedHintId}
        />
        <p id={derivedHintId} className="m-0 mt-0.5 ml-6 text-xs text-text-muted">
          {docsText("ui.item_links.derived.hint")}
        </p>
      </div>
      {offered.length > 0 && (
        <fieldset className="m-0 min-w-0 border-0 p-0">
          <legend className="mb-1 p-0 text-xs font-medium text-text">{docsText("ui.item_links.relations")}</legend>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
            {offered.map((r) => (
              <Checkbox
                key={r}
                label={r}
                checked={controls.relations.includes(r)}
                onCheckedChange={(on) =>
                  set({
                    relations: on === true ? [...controls.relations, r] : controls.relations.filter((x) => x !== r),
                  })
                }
              />
            ))}
            {controls.relations.length > 0 && (
              <Link component="button" type="button" size="sm" onClick={() => set({ relations: [] })}>
                {docsText("ui.item_links.all_relations")}
              </Link>
            )}
          </div>
          {refused && (
            <p role="alert" className="m-0 mt-1 text-xs text-danger">
              {refused}
            </p>
          )}
        </fieldset>
      )}
    </div>
  );
}

/** Show more for one cut, described by the cut's line (and the node it cuts, for a row's),
 *  so each of several says which list it reads on. */
function MoreButton({ busy, describedBy, onClick }: { busy: boolean; describedBy: string; onClick: () => void }) {
  return (
    <BusyButton type="secondary" htmlType="button" busy={busy} aria-describedby={describedBy} onClick={onClick}>
      {docsText("ui.item_links.more")}
    </BusyButton>
  );
}

/** A node's cut, and Show more for one cut at a limit; a hub is never expanded. `of` is the
 *  id of the row's name for the node, absent for the document read. */
function NodeCut({ node, of, busy, onMore }: { node: LinkNode; of?: string; busy: boolean; onMore: OnMore }) {
  const lineId = useId();
  const line = nodeCutLine(node);
  if (!line) return null;
  const cut = node.cut;
  return (
    <div className="flex flex-wrap items-center gap-2">
      <p id={lineId} className={muted}>
        {line}
      </p>
      {cut?.reason === "limit" && (
        <MoreButton
          busy={busy}
          describedBy={of ? `${of} ${lineId}` : lineId}
          onClick={() => onMore(cut.next, node.address)}
        />
      )}
    </div>
  );
}

/** The line of a read with no stored link to list. */
function emptyLine(leads: boolean, derived: boolean): string {
  if (derived) return docsText(leads ? "ui.item_links.empty_stored_all" : "ui.item_links.empty_stored_strong");
  return docsText(leads ? "ui.item_links.empty_all" : "ui.item_links.empty_strong");
}

interface LinkListProps {
  graph: LinkGraph;
  applied: readonly AppliedOption[];
  leads: boolean;
  /** The derived links list below: Depth and Direction narrow the stored links alone, so an
   *  empty read says it is the stored links there are none of. */
  derived: boolean;
  pageNs: string;
  org: string;
  onOpen?: OpenDocument;
  busy: boolean;
  onMore: OnMore;
  onConfirmed: OnConfirmed;
}

function LinkList({ graph, applied, leads, derived, pageNs, org, onOpen, busy, onMore, onConfirmed }: LinkListProps) {
  const cutId = useId();
  // With the graph, so a row keeps its props while a page is read.
  const groups = useMemo(() => hopGroups(graph, pageNs), [graph, pageNs]);
  const findings = useMemo(() => findingsOf(graph), [graph]);
  const clamp = depthClampLine(applied);
  const graphCut = graph.cut;
  return (
    <>
      {clamp && <p className={muted}>{clamp}</p>}
      {graph.nodes
        .filter((n) => n.hop === 0)
        .map((n) => (
          <NodeCut key={n.address} node={n} busy={busy} onMore={onMore} />
        ))}
      {groups.length === 0 && <p className={muted}>{emptyLine(leads, derived)}</p>}
      {groups.map(({ hop, rows }) => (
        <HopList
          key={hop}
          hop={hop}
          rows={rows}
          findings={findings}
          org={org}
          onOpen={onOpen}
          busy={busy}
          onMore={onMore}
          onConfirmed={onConfirmed}
        />
      ))}
      {graphCut && (
        <div className="flex flex-wrap items-center gap-2">
          <p id={cutId} className={muted}>
            {graphCutLine(graph)}
          </p>
          <MoreButton busy={busy} describedBy={cutId} onClick={() => onMore(graphCut.next)} />
        </div>
      )}
    </>
  );
}

/** One hop's links, drawn MORE_SHOWN at a time: a walk can serve thousands. */
function HopList({
  hop,
  rows,
  findings,
  org,
  onOpen,
  busy,
  onMore,
  onConfirmed,
}: {
  hop: number;
  rows: LinkRow[];
  findings: ReadonlyMap<LinkEdge, Finding>;
  org: string;
  onOpen?: OpenDocument;
  busy: boolean;
  onMore: OnMore;
  onConfirmed: OnConfirmed;
}) {
  const headingId = useId();
  const { shown, list, moreLabel, showMore } = useShowMore(rows, MORE_SHOWN, HOP_ROWS);
  return (
    <section aria-labelledby={headingId}>
      <h4 id={headingId} className="m-0 text-xs font-medium text-text">
        {hopHeading(hop)}
      </h4>
      <ul ref={list} className="m-0 list-none p-0">
        {shown.map((row) => (
          <LinkItem
            key={rowKey(row)}
            row={row}
            finding={findings.get(row.edge)}
            org={org}
            onOpen={onOpen}
            // Only a row that shows its node's cut has a Show more to mark busy.
            busy={busy && row.first && row.node.cut !== undefined}
            onMore={onMore}
            onConfirmed={onConfirmed}
          />
        ))}
      </ul>
      {moreLabel && (
        <Link component="button" type="button" size="sm" onClick={showMore}>
          {moreLabel}
        </Link>
      )}
    </section>
  );
}

// Memoised: each Click UI Badge measures its text on every render, so with stable props a
// row renders again only when a page changes the graph or its own cut's page is read.
const LinkItem = memo(function LinkItem({
  row,
  finding,
  org,
  onOpen,
  busy,
  onMore,
  onConfirmed,
}: {
  row: LinkRow;
  /** The agent's finding the row's link is, if it is one. */
  finding?: Finding;
  org: string;
  onOpen?: OpenDocument;
  busy: boolean;
  onMore: OnMore;
  onConfirmed: OnConfirmed;
}) {
  const { edge, node, name, first } = row;
  const nameId = useId();
  const state = nodeStateWord(node);
  return (
    <li data-link={rowKey(row)} tabIndex={-1} className="space-y-1 py-1">
      <div className="flex flex-wrap items-center gap-2">
        {onOpen && opensInLibrary(node) ? (
          <Link
            id={nameId}
            component="button"
            type="button"
            size="sm"
            onClick={() => onOpen(node.address, node.namespace)}
          >
            {name}
          </Link>
        ) : (
          <span id={nameId} className="text-text">
            {name}
          </span>
        )}
        {edge.authority === "lead" && <Badge text={docsText("ui.item_links.lead_badge")} state="neutral" size="sm" />}
        {state && <Badge text={state} state={node.state === "unresolved" ? "neutral" : "warning"} size="sm" />}
      </div>
      <p className={muted}>
        {edgeWords(edge)}
        {node.moved_from && ` · ${docsText("ui.item_links.moved_from", { address: node.moved_from })}`}
      </p>
      {finding && (
        <FindingConfirm
          org={org}
          finding={finding}
          describedBy={nameId}
          onConfirmed={(notice) => onConfirmed(rowKey(row), notice)}
        />
      )}
      {first && <NodeCut node={node} of={nameId} busy={busy} onMore={onMore} />}
    </li>
  );
});
