import { type ReactNode, useId, useRef, useState } from "react";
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
  type LinkGraph,
  type LinkNode,
  moreLinks,
  type NextCall,
  type OpenDocument,
} from "../../api/knowledge";
import { docsText, linkedName } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import {
  DEFAULT_CONTROLS,
  depthClampLine,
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
  relationsSeen,
} from "../../lib/itemLinks";
import { notSupportedLine } from "../../lib/notApplied";
import { ChoiceGroup, Loading } from "../ui";
import { FoldedPanel } from "./FoldedPanel";

export interface LinksPanelProps {
  place: { org: string; namespace: string };
  sourceUri: string;
  /** Opens a linked document in the Library; without it the rows only name them. */
  onOpen?: OpenDocument;
}

/** The document's links, read on first open: strong links one hop away until the reader
 *  asks for two hops, a direction, some relations or the leads too. Every role that
 *  reads the document reads its links; the server leaves out each link the reader cannot
 *  read, uncounted. */
export function LinksPanel(props: LinksPanelProps) {
  return (
    <FoldedPanel name="item_links" label={docsText("ui.item_links.heading")}>
      {() => <LinksBody {...props} />}
    </FoldedPanel>
  );
}

/** A links answer as the section shows it: its graph and what the server applied otherwise
 *  than asked, a document missing or out of reach, or a server a release behind, which
 *  ignores `links`: a read it cannot serve, never an empty one. */
type Shown = { graph: LinkGraph; applied: AppliedOption[] } | "missing" | "unsupported";

function shown(a: DocumentLinks): Shown {
  if (!a.found) return "missing";
  return a.graph && !a.ignored.includes("links") ? { graph: a.graph, applied: a.applied } : "unsupported";
}

const SHOWN_LINE: Record<"missing" | "unsupported", () => string> = {
  missing: () => docsText("ui.item_links.missing"),
  unsupported: () => notSupportedLine("links"),
};

const DEPTHS = [
  { value: "1", label: docsText("ui.item_links.step_one") },
  { value: "2", label: docsText("ui.item_links.step_two") },
] as const;

const DIRECTIONS: { value: LinkDirection; label: string }[] = [
  { value: "both", label: docsText("ui.item_links.both") },
  { value: "out", label: docsText("ui.item_links.outgoing") },
  { value: "in", label: docsText("ui.item_links.incoming") },
];

const muted = "m-0 text-xs text-text-muted";

function LinksBody({ place, sourceUri, onOpen }: LinksPanelProps) {
  const [controls, setControls] = useState<LinksControls>(DEFAULT_CONTROLS);
  const [attempt, setAttempt] = useState(0);
  const [read, setRead] = useState<Shown | { error: unknown }>();
  // The relation filter's choices: those of the last read that filtered none, so a
  // filter costs no read of its own.
  const [seen, setSeen] = useState<string[]>([]);
  const [paging, setPaging] = useState({ busy: false, line: "" });
  // The signal of the read shown, which aborts a page of it when another read replaces it.
  const readSignal = useRef<AbortSignal | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      readSignal.current = signal;
      setRead(undefined);
      setPaging({ busy: false, line: "" });
      try {
        const answer = shown(await documentLinks(place, sourceUri, linksBody(controls), signal));
        if (!live()) return;
        setRead(answer);
        if (controls.relations.length === 0 && typeof answer !== "string") setSeen(relationsSeen(answer.graph));
      } catch (error) {
        // A 404 is a document missing or outside the reader's reach, alike.
        if (live()) setRead(error instanceof ApiError && error.status === 404 ? "missing" : { error });
      }
    },
    [place.org, place.namespace, sourceUri, controls, attempt],
  );
  if (typeof read === "string") return <p className={muted}>{SHOWN_LINE[read]()}</p>;

  // One page at a time: Show more waits while one is read, so `from` is the read shown.
  const showMore = async (from: Exclude<Shown, string>, next: NextCall, at?: string) => {
    const signal = readSignal.current ?? undefined;
    setPaging({ busy: true, line: "" });
    try {
      const page = shown(await moreLinks(place.org, next, signal));
      if (signal?.aborted) return;
      if (typeof page === "string") {
        setPaging({ busy: false, line: SHOWN_LINE[page]() });
        return;
      }
      setRead({ ...from, graph: mergePage(from.graph, page.graph, at) });
      setPaging({ busy: false, line: "" });
    } catch (error) {
      if (!signal?.aborted) setPaging({ busy: false, line: errorLine(error, { read: true }) });
    }
  };

  let body: ReactNode;
  if (read === undefined) body = <Loading label={docsText("ui.item_links.heading")} className="h-12" />;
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
      <LinkList
        graph={read.graph}
        applied={read.applied}
        leads={controls.leads}
        pageNs={place.namespace}
        onOpen={onOpen}
        busy={paging.busy}
        onMore={(next, at) => void showMore(read, next, at)}
      />
    );
  return (
    <div className="space-y-3 text-xs">
      <Controls controls={controls} seen={seen} onChange={setControls} />
      {body}
      {paging.line && <p className="m-0 text-xs text-danger">{paging.line}</p>}
    </div>
  );
}

function Controls({
  controls,
  seen,
  onChange,
}: {
  controls: LinksControls;
  seen: readonly string[];
  onChange: (c: LinksControls) => void;
}) {
  const relationsId = useId();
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
      {offered.length > 0 && (
        <fieldset aria-labelledby={relationsId} className="m-0 min-w-0 border-0 p-0">
          <legend id={relationsId} className="mb-1 p-0 text-xs font-medium text-text">
            {docsText("ui.item_links.relations")}
          </legend>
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
        </fieldset>
      )}
    </div>
  );
}

function MoreButton({ busy, onClick }: { busy: boolean; onClick: () => void }) {
  return (
    <Button type="secondary" htmlType="button" disabled={busy} onClick={onClick}>
      {docsText("ui.item_links.more")}
    </Button>
  );
}

/** A node's cut, and Show more for one cut at a limit; a hub is never expanded. */
function NodeCut({ node, busy, onMore }: { node: LinkNode; busy: boolean; onMore: (next: NextCall) => void }) {
  const line = nodeCutLine(node);
  if (!line) return null;
  const cut = node.cut;
  return (
    <div className="flex flex-wrap items-center gap-2">
      <p className={muted}>{line}</p>
      {cut?.reason === "limit" && <MoreButton busy={busy} onClick={() => onMore(cut.next)} />}
    </div>
  );
}

interface LinkListProps {
  graph: LinkGraph;
  applied: readonly AppliedOption[];
  leads: boolean;
  pageNs: string;
  onOpen?: OpenDocument;
  busy: boolean;
  onMore: (next: NextCall, at?: string) => void;
}

function LinkList({ graph, applied, leads, pageNs, onOpen, busy, onMore }: LinkListProps) {
  const headingId = useId();
  const groups = hopGroups(graph);
  const clamp = depthClampLine(applied);
  const graphCut = graph.cut;
  return (
    <>
      {clamp && <p className={muted}>{clamp}</p>}
      {graph.nodes
        .filter((n) => n.hop === 0)
        .map((n) => (
          <NodeCut key={n.address} node={n} busy={busy} onMore={(next) => onMore(next, n.address)} />
        ))}
      {groups.length === 0 && (
        <p className={muted}>{docsText(leads ? "ui.item_links.empty_all" : "ui.item_links.empty_strong")}</p>
      )}
      {groups.map(({ hop, rows }) => (
        <section key={hop} aria-labelledby={`${headingId}-${hop}`}>
          <h4 id={`${headingId}-${hop}`} className="m-0 text-xs font-medium text-text">
            {hopHeading(hop)}
          </h4>
          <ul className="m-0 list-none p-0">
            {rows.map((row) => (
              <LinkItem
                key={`${row.edge.from}|${row.edge.relation}|${row.edge.direction}|${row.edge.to}`}
                row={row}
                pageNs={pageNs}
                onOpen={onOpen}
                busy={busy}
                onMore={(next) => onMore(next, row.node.address)}
              />
            ))}
          </ul>
        </section>
      ))}
      {graphCut && (
        <div className="flex flex-wrap items-center gap-2">
          <p className={muted}>{graphCutLine(graph)}</p>
          <MoreButton busy={busy} onClick={() => onMore(graphCut.next)} />
        </div>
      )}
    </>
  );
}

function LinkItem({
  row: { edge, node, first },
  pageNs,
  onOpen,
  busy,
  onMore,
}: {
  row: LinkRow;
  pageNs: string;
  onOpen?: OpenDocument;
  busy: boolean;
  onMore: (next: NextCall) => void;
}) {
  const name = linkedName({ namespace: node.namespace, source_uri: node.address, title: node.title }, pageNs);
  // An entity has no namespace to open it in, and a deleted item is not in the Library.
  const openable = !!node.namespace && (node.state === "live" || node.state === "revised");
  const state = nodeStateWord(node);
  return (
    <li className="space-y-1 py-1">
      <div className="flex flex-wrap items-center gap-2">
        {onOpen && openable ? (
          <Link component="button" type="button" size="sm" onClick={() => onOpen(node.address, node.namespace)}>
            {name}
          </Link>
        ) : (
          <span className="text-text">{name}</span>
        )}
        {edge.authority === "lead" && <Badge text={docsText("ui.item_links.lead_badge")} state="neutral" size="sm" />}
        {state && <Badge text={state} state={node.state === "unresolved" ? "neutral" : "warning"} size="sm" />}
      </div>
      <p className={muted}>
        {edgeWords(edge)}
        {node.moved_from && ` · ${docsText("ui.item_links.moved_from", { address: node.moved_from })}`}
      </p>
      {first && <NodeCut node={node} busy={busy} onMore={onMore} />}
    </li>
  );
}
