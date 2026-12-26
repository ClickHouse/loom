import { useId, useMemo } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import type { OpenDocument } from "../../api/knowledge";
import { docsText } from "../../lib/docsText";
import {
  type DerivedRow,
  type DerivedState,
  derivedRows,
  derivedWarningWords,
  opensInLibrary,
} from "../../lib/itemLinks";
import { notAppliedLine } from "../../lib/notApplied";
import { drawnRows, MORE_SHOWN, type ShowMoreRows, useShowMore } from "../../lib/useShowMore";
import { Alert } from "../ui";

export interface DerivedLinksProps {
  state: DerivedState;
  pageNs: string;
  /** Opens a linked document in the Library; without it the rows only name them. */
  onOpen?: OpenDocument;
}

const NOT_APPLIED = notAppliedLine(["links.derived"], {
  labels: { "links.derived": docsText("ui.item_links.derived.field") },
});

const muted = "m-0 text-xs text-text-muted";

// Marked apart from the stored rows (`data-link`), so their pages never focus a derived one.
const DERIVED_ROWS: ShowMoreRows<DerivedRow> = { key: (r) => r.key, rows: (list) => drawnRows(list, "data-derived") };

/** The derived links of a Links read, below the stored ones: each under its rule's name,
 *  with the items its path passed and the rule's facet values of the linked item, then why
 *  a rule answered fewer links. A server that did not compute them says so, never that
 *  there are none. A derived link is computed, not asserted: it carries no authority badge
 *  and nothing to confirm. */
export function DerivedLinks({ state, pageNs, onOpen }: DerivedLinksProps) {
  const headingId = useId();
  return (
    <section aria-labelledby={headingId} className="space-y-1">
      <h4 id={headingId} className="m-0 text-xs font-medium text-text">
        {docsText("ui.item_links.derived.heading")}
      </h4>
      {state.kind === "not_applied" ? (
        <Alert role="status" state="warning" size="small" text={NOT_APPLIED} />
      ) : (
        <DerivedRead read={state} pageNs={pageNs} onOpen={onOpen} />
      )}
    </section>
  );
}

/** The derived links drawn MORE_SHOWN at a time, as the stored hops are: a rule can reach
 *  as many items as the node cap leaves. A filtered read that found none says the filter
 *  chose the rules: one naming only stored relations applies none. */
function DerivedRead({
  read: { edges, nodes, warnings, filtered },
  pageNs,
  onOpen,
}: Omit<DerivedLinksProps, "state"> & { read: Extract<DerivedState, { kind: "read" }> }) {
  const rows = useMemo(() => derivedRows(edges, nodes, pageNs), [edges, nodes, pageNs]);
  const { shown, list, moreLabel, showMore } = useShowMore(rows, MORE_SHOWN, DERIVED_ROWS);
  if (edges.length === 0 && warnings.length === 0)
    return (
      <p className={muted}>{docsText(filtered ? "ui.item_links.derived.filtered" : "ui.item_links.derived.empty")}</p>
    );
  return (
    <>
      {edges.length > 0 && (
        <ul ref={list} className="m-0 list-none p-0">
          {shown.map((row) => (
            <DerivedItem key={row.key} row={row} onOpen={onOpen} />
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
function DerivedItem({ row: { edge, node, name, passed, key }, onOpen }: { row: DerivedRow; onOpen?: OpenDocument }) {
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
      {passed.length > 0 && (
        <p className={muted}>
          {docsText("ui.item_links.derived.via")} {passed.join(" → ")}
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
