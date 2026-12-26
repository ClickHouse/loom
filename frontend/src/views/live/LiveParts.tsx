/**
 * The parts the Live tab's detail and its dialogs both draw: a checklist and a spec's diff.
 * A check item's sentence and statement are the server's, shown as they are, so the tab
 * and `loom live source` name a failing grant, object or column alike.
 */
import type { LiveCheckItem, LiveHeaderChange, LiveSpecDiff } from "../../api/live";
import { Chip } from "../../components/ui";
import { catalogueChangeLines, diffRows, HOSTS_LINE } from "../../lib/liveSources";

/** Each check by its number: passed or failed in words as well as by its mark, its
 *  sentence, what it concerns, and for a failed one the statement that fixes it. */
export function CheckItems({ checks, label = "Checklist" }: { checks: readonly LiveCheckItem[]; label?: string }) {
  return (
    <ol aria-label={label} className="m-0 list-none space-y-2 p-0">
      {checks.map((c) => (
        <li key={`${c.item}-${c.code}-${c.operation ?? ""}`} className="text-sm">
          <span aria-hidden="true" className={c.ok ? "text-success" : "text-danger"}>
            {c.ok ? "✓" : "✗"}
          </span>{" "}
          <span className="sr-only">{c.ok ? "Passed" : "Failed"}</span> <span className="tabular">{c.item}.</span>{" "}
          {c.sentence}
          {c.subject && <div className="ml-6 text-xs text-text-muted break-words">{c.subject}</div>}
          {!c.ok && c.statement && (
            <pre className="ml-6 mt-1 overflow-x-auto rounded bg-surface-2 border border-border font-mono p-2 text-xs">
              <code>{c.statement}</code>
            </pre>
          )}
        </li>
      ))}
    </ol>
  );
}

function Value({ value, statement }: { value: string | null; statement: boolean }) {
  if (value === null) return <span className="text-text-muted">—</span>;
  return statement ? (
    <pre className="m-0 overflow-x-auto rounded bg-surface-2 border border-border font-mono p-2 text-xs">
      <code>{value}</code>
    </pre>
  ) : (
    <span className="break-words">{value}</span>
  );
}

function HeaderBlock({ header }: { header: LiveHeaderChange }) {
  return (
    <li className="space-y-1">
      <div className="text-sm font-medium">Card text</div>
      {header.fields.map((field) => (
        <dl key={field} className="m-0 grid grid-cols-[auto_1fr] gap-x-3 text-xs">
          <dt className="text-text-muted">{field} before</dt>
          <dd className="m-0">
            <Value value={JSON.stringify(header.before[field] ?? null)} statement={false} />
          </dd>
          <dt className="text-text-muted">{field} after</dt>
          <dd className="m-0">
            <Value value={JSON.stringify(header.after[field] ?? null)} statement={false} />
          </dd>
        </dl>
      ))}
    </li>
  );
}

/** What approving a spec changes, operation by operation: who may run it and what it runs
 *  first, with its value before and after; then a changed card text, the entity catalogues
 *  it adds, changes or removes, and the hosts it lets the org's live calls reach. */
export function SpecDiffView({
  diff,
  hostsAdded,
  empty = null,
}: {
  diff: Pick<LiveSpecDiff, "changes" | "header" | "catalogue_changes">;
  hostsAdded: readonly string[];
  /** What shows in place of the operations when there are none. */
  empty?: string | null;
}) {
  const blocks = diffRows(diff);
  const catalogues = catalogueChangeLines(diff.catalogue_changes);
  const changed = blocks.length > 0 || diff.header !== null || catalogues.length > 0;
  return (
    <div className="space-y-3">
      {!changed && empty && <p className="m-0 text-sm">{empty}</p>}
      {changed && (
        <ul aria-label="Changes" className="m-0 list-none space-y-3 p-0">
          {blocks.map((b) => (
            <li key={b.id} className="space-y-1">
              <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
                <span className="font-mono">{b.id}</span>
                {b.change === "added" && <Chip label="New operation" />}
                {b.change === "removed" && <Chip label="Removed" />}
                {b.widens && <Chip label="Widens audience" />}
              </div>
              <dl className="m-0 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
                {b.fields.flatMap((f) =>
                  b.change === "changed"
                    ? [
                        <dt key={`${f.field}-b`} className="text-text-muted">
                          {f.field} before
                        </dt>,
                        <dd key={`${f.field}-bv`} className="m-0 min-w-0">
                          <Value value={f.before} statement={f.statement} />
                        </dd>,
                        <dt key={`${f.field}-a`} className="text-text-muted">
                          {f.field} after
                        </dt>,
                        <dd key={`${f.field}-av`} className="m-0 min-w-0">
                          <Value value={f.after} statement={f.statement} />
                        </dd>,
                      ]
                    : [
                        <dt key={`${f.field}-k`} className="text-text-muted">
                          {f.field}
                        </dt>,
                        <dd key={`${f.field}-v`} className="m-0 min-w-0">
                          <Value value={b.change === "added" ? f.after : f.before} statement={f.statement} />
                        </dd>,
                      ],
                )}
              </dl>
            </li>
          ))}
          {diff.header && <HeaderBlock header={diff.header} />}
          {catalogues.map((c) => (
            <li key={`catalogue-${c.operation}`} className="space-y-1">
              <div className="text-sm font-medium break-words">{c.line}</div>
              {c.fields.map((f) => (
                <div key={f} className="font-mono text-xs break-words">
                  {f}
                </div>
              ))}
            </li>
          ))}
        </ul>
      )}
      {hostsAdded.length > 0 && (
        <div className="text-sm">
          <p className="m-0 text-warn">{HOSTS_LINE}</p>
          <ul aria-label="Hosts added" className="m-0 list-disc pl-5 font-mono text-xs">
            {hostsAdded.map((h) => (
              <li key={h}>{h}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
