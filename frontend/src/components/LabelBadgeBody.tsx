import { Badge } from "@clickhouse/click-ui/Badge";
import type { LabelView } from "../api/labels";
import { labelLine } from "../lib/labelWords";
import { Tip } from "./ui/Tooltip";

/** `LabelBadge`'s badge and words, loaded with the first labelled row a page draws. */
export function LabelBadgeBody({ label, inRow = false }: { label: LabelView; inRow?: boolean }) {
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
