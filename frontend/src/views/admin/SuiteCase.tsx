// What the Regression suites page and the Suite checks of a proposal's review both draw of
// a suite's cases: a kind in words, the toggle that opens a case's row, and what an open
// row adds under the prompt.
import { useState } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";
import type { SuiteCase } from "../../api/suites";

/** A case's kind in words, in the order the counts are read. A kind this build does not
 *  hold shows under the server's name for it. */
export const KINDS: ReadonlyArray<[string, string]> = [
  ["expect", "Expected answer"],
  ["decline", "Should decline"],
  ["must_not_state", "Must not state"],
];
export const kindLabel = (kind: string) => KINDS.find(([k]) => k === kind)?.[1] ?? kind;

/** The ids of the cases whose rows are open, and what opens or closes one. */
export function useOpenCases(): [ReadonlySet<string>, (id: string) => void] {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const toggle = (id: string) =>
    setOpen((was) => {
      const next = new Set(was);
      if (!next.delete(id)) next.add(id);
      return next;
    });
  return [open, toggle];
}

/** A case's id as the button that opens its row. `panel` is the id of what the open row
 *  adds, and `data-case` is how a list finds the toggle of a row. */
export function CaseToggle({
  caseId,
  open,
  panel,
  onToggle,
}: {
  caseId: string;
  open: boolean;
  panel: string;
  onToggle: (id: string) => void;
}) {
  return (
    <button
      type="button"
      data-case={caseId}
      aria-expanded={open}
      aria-controls={open ? panel : undefined}
      onClick={() => onToggle(caseId)}
      className="flex min-h-6 min-w-0 cursor-pointer items-center gap-1 text-left font-mono text-xs text-text underline-offset-2 hover:underline pointer-coarse:min-h-11"
    >
      <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" className="shrink-0" />
      <span className="min-w-0 break-all">{caseId}</span>
    </button>
  );
}

/** What an open case row adds under its prompt: the expected behaviour or rubric and the
 *  withdrawn statement. With `origin`, also the origin runs the server served this caller,
 *  as text (a run of another namespace is not a link the page can promise opens). */
export function CaseDetail({
  id,
  suiteCase: c,
  origin = false,
}: {
  id: string;
  suiteCase: SuiteCase;
  origin?: boolean;
}) {
  const runs = origin ? (c.origin ?? []) : [];
  return (
    <div id={id} className="mt-2 space-y-2">
      {c.expectation && <CaseField label="Expected behaviour or rubric">{c.expectation}</CaseField>}
      {c.withdrawn && <CaseField label="Withdrawn statement">{c.withdrawn}</CaseField>}
      {runs.length > 0 && (
        <div>
          <div className="text-xs text-text-muted">Origin runs</div>
          <ul aria-label="Origin runs" className="m-0 list-none p-0">
            {runs.map((o) => (
              <li key={`${o.namespace}/${o.run_id}`} className="break-all font-mono text-xs">
                {o.namespace} / {o.run_id}
              </li>
            ))}
          </ul>
        </div>
      )}
      {!c.expectation && !c.withdrawn && runs.length === 0 && (
        <p className="m-0 text-xs text-text-muted">Nothing more is stored for this case.</p>
      )}
    </div>
  );
}

function CaseField({ label, children }: { label: string; children: string }) {
  return (
    <div>
      <div className="text-xs text-text-muted">{label}</div>
      <p className="m-0 whitespace-pre-wrap text-sm wrap-anywhere">{children}</p>
    </div>
  );
}
