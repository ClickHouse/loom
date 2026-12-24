import { Badge } from "@clickhouse/click-ui/Badge";
import type { LabelView } from "../api/labels";
import { labelLine } from "../lib/labelWords";
import { Tip } from "./ui/Tooltip";

/**
 * "Labelled" on a row whose label hides it from some readers: "Hidden from readers
 * without: R, N (removal lapsed: everyone grant revoked)". In a row (`inRow`) the words
 * are the badge's tooltip and its accessible name; in the memory inspector and the
 * Library's preview they follow the badge. A row the server answers no label for shows
 * nothing.
 */
export function LabelBadge({ label, inRow = false }: { label: LabelView | null | undefined; inRow?: boolean }) {
  const line = labelLine(label);
  if (!line) return null;
  if (inRow)
    return (
      <Tip content={line} describes={false}>
        <span className="inline-flex shrink-0" role="img" aria-label={line}>
          <Badge text="Labelled" state="neutral" size="sm" />
        </span>
      </Tip>
    );
  return (
    <span className="inline-flex min-w-0 items-center gap-1.5">
      <Badge text="Labelled" state="neutral" size="sm" />
      <span className="text-xs text-text-muted">{line}</span>
    </span>
  );
}
