import type { ReactNode } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import type { MemoryDetail } from "../api";
import type { NamesReplaced as Mark } from "../api/namesReplaced";
import * as U from "../lib/upstream";

/** The memory drawer's lines for a memory that names something a replaced or set-aside
 *  decision was about: one a mark, each with the decision to open, or that this could not be
 *  checked. `settledBy` is the button that clears them all where one is offered: Still true
 *  (the `children`, unless another mark's section draws it), or Confirm on a decision that
 *  offers that. */
export function NamesReplaced({
  detail,
  namespace,
  settledBy,
  onOpen,
  children,
}: {
  detail: MemoryDetail;
  namespace: string;
  settledBy: "Still true" | "Confirm" | null;
  onOpen: (mark: Mark) => void;
  children: ReactNode;
}) {
  const marks = detail.names_replaced ?? [];
  const more = detail.names_replaced_more ?? 0;
  if (marks.length === 0)
    return U.namesUnread(detail) ? <p className="m-0 text-sm text-text-muted">{U.NAMES_UNREAD}</p> : null;
  return (
    <section aria-label={U.NAMES_SECTION} className="rounded-xl border border-border bg-surface px-4 py-3">
      <div className="flex items-start gap-2">
        <Icon name="info-in-circle" size="sm" aria-hidden="true" className="mt-0.5 shrink-0" />
        <div className="min-w-0 space-y-1 text-sm [overflow-wrap:anywhere]">
          {marks.map((m) => (
            <p key={JSON.stringify([m.memory_id, m.name])} className="m-0">
              Names <code className="font-mono">{m.name}</code>. A {U.aboutChanged(m)}:{" "}
              <Link component="button" type="button" size="sm" onClick={() => onOpen(m)}>
                {m.namespace === namespace ? "" : `${m.namespace}/`}
                {U.memoryLabel(m.memory_key, m.memory_id)}
              </Link>
              . {U.CHECK_FIRST}
            </p>
          ))}
          {more > 0 && (
            <p className="m-0">
              and {more.toLocaleString()} more
              {settledBy && (
                <>
                  ; <strong>{settledBy}</strong> clears them all
                </>
              )}
            </p>
          )}
          {settledBy === "Confirm" && <p className="m-0 text-xs text-text-muted">Confirm also clears this.</p>}
        </div>
      </div>
      {children && <div className="mt-3 flex flex-wrap items-center gap-2">{children}</div>}
    </section>
  );
}
