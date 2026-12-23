import { useId, useMemo } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import type { DerivedEdge, LinkNode, OpenDocument } from "../../api/knowledge";
import { docsText } from "../../lib/docsText";
import { type DerivedState, derivedWarningWords, nodeName, opensInLibrary } from "../../lib/itemLinks";
import { notAppliedLine } from "../../lib/notApplied";
import { drawnRows, MORE_SHOWN, type ShowMoreRows, useShowMore } from "../../lib/useShowMore";
import { Alert } from "../ui";

export interface DerivedLinksProps {
  state: DerivedState;
  /** The answer's nodes, which name each link's far end and the items its path passed. */
  nodes: readonly LinkNode[];
  pageNs: string;
  /** Opens a linked document in the Library; without it the rows only name them. */
  onOpen?: OpenDocument;
}

const NOT_APPLIED = notAppliedLine(["links.derived"], {
  labels: { "links.derived": docsText("ui.item_links.derived.field") },
});

const muted = "m-0 text-xs text-text-muted";

/** A derived link as its row draws it: the node at its far end, and a key that adds the
 *  link's place in the read. The server keys a rule's ends by namespace and address, but the
 *  link carries only the address, so two namespaces that hold one address answer two links
 *  otherwise alike. */
interface DerivedRow {
  edge: DerivedEdge;
  node: LinkNode | undefined;
  key: string;
}

// Marked apart from the stored rows (`data-link`), so their pages never focus a derived one.
const DERIVED_ROWS: ShowMoreRows<DerivedRow> = { key: (r) => r.key, rows: (list) => drawnRows(list, "data-derived") };

/** The derived links of a Links read, below the stored ones: each under its rule's name,
 *  with the items its path passed and the rule's facet values of the linked item, then why
 *  a rule answered fewer links. A server that did not compute them says so, never that
 *  there are none. A derived link is computed, not asserted: it carries no authority badge
 *  and nothing to confirm. */
export function DerivedLinks({ state, nodes, pageNs, onOpen }: DerivedLinksProps) {
  const headingId = useId();
  return (
    <section aria-labelledby={headingId} className="space-y-1">
      <h4 id={headingId} className="m-0 text-xs font-medium text-text">
        {docsText("ui.item_links.derived.heading")}
      </h4>
      {state.kind === "not_applied" ? (
        <Alert role="status" state="warning" size="small" text={NOT_APPLIED} />
      ) : (
        <DerivedRead read={state} nodes={nodes} pageNs={pageNs} onOpen={onOpen} />
      )}
    </section>
  );
}

/** The derived links drawn MORE_SHOWN at a time, as the stored hops are: a rule can reach
 *  as many items as the node cap leaves. A filtered read that found none says the filter
 *  chose the rules: one naming only stored relations applies none. */
function DerivedRead({
  read: { edges, warnings, filtered },
  nodes,
  pageNs,
  onOpen,
}: Omit<DerivedLinksProps, "state"> & { read: Extract<DerivedState, { kind: "read" }> }) {
  const byAddress = useMemo(() => new Map(nodes.map((n) => [n.address, n])), [nodes]);
  const rows = useMemo(
    () =>
      edges.map(
        (edge, at): DerivedRow => ({ edge, node: byAddress.get(edge.to), key: `${edge.relation}|${edge.to}|${at}` }),
      ),
    [edges, byAddress],
  );
  const { shown, list, moreLabel, showMore } = useShowMore(rows, MORE_SHOWN, DERIVED_ROWS);
  const nameOf = (address: string) => {
    const node = byAddress.get(address);
    return node ? nodeName(node, pageNs) : address;
  };
  if (edges.length === 0 && warnings.length === 0)
    return (
      <p className={muted}>{docsText(filtered ? "ui.item_links.derived.filtered" : "ui.item_links.derived.empty")}</p>
    );
  return (
    <>
      {edges.length > 0 && (
        <ul ref={list} className="m-0 list-none p-0">
          {shown.map((row) => (
            <DerivedItem key={row.key} row={row} nameOf={nameOf} onOpen={onOpen} />
          ))}
        </ul>
      )}
      {moreLabel && (
        <Link component="button" type="button" size="sm" onClick={showMore}>
          {moreLabel}
        </Link>
      )}
      {warnings.map((w) => (
        <p key={`${w.rule}|${w.reason}|${w.relation}`} className={muted}>
          {derivedWarningWords(w) ?? (
            <>
              {docsText("ui.item_links.derived.warning", { rule: w.rule })} <code>{w.reason}</code>
            </>
          )}
        </p>
      ))}
    </>
  );
}

/** One derived link: its rule, the linked item (which opens in the Library when it is
 *  current or revised), the items its path passed and the rule's facet values of it. */
function DerivedItem({
  row: { edge, node, key },
  nameOf,
  onOpen,
}: {
  row: DerivedRow;
  nameOf: (address: string) => string;
  onOpen?: OpenDocument;
}) {
  const name = nameOf(edge.to);
  const facets = Object.entries(edge.projected ?? {}).filter(([, values]) => values.length > 0);
  return (
    <li data-derived={key} tabIndex={-1} className="space-y-1 py-1">
      <div className="flex flex-wrap items-center gap-2">
        <code>{edge.relation}</code>
        <span aria-hidden="true">→</span>
        {onOpen && node && opensInLibrary(node) ? (
          <Link component="button" type="button" size="sm" onClick={() => onOpen(node.address, node.namespace)}>
            {name}
          </Link>
        ) : (
          <span className="text-text">{name}</span>
        )}
      </div>
      {edge.via.length > 0 && (
        <p className={muted}>
          {docsText("ui.item_links.derived.via")} {edge.via.map(nameOf).join(" → ")}
        </p>
      )}
      {facets.map(([field, values]) => (
        <p key={field} className={muted}>
          {field}: {values.join(", ")}
        </p>
      ))}
    </li>
  );
}
