import { lazy, Suspense } from "react";
import type { LabelView } from "../api/labels";

// Most rows carry no label, and the views that list them load at boot's request: the badge
// and its words load with the first labelled row a page draws, not with the view.
const Body = lazy(() => import("./LabelBadgeBody").then((m) => ({ default: m.LabelBadgeBody })));

/**
 * "Labelled" on a row whose label hides it from some readers: "Hidden from readers
 * without: R, N (removal lapsed: everyone grant revoked)". In a row (`inRow`) the words
 * are the badge's tooltip and its accessible name; in the memory inspector and the
 * Library's preview they follow the badge. A row the server answers no label for, or
 * whose label hides it from nobody the reader could name, shows nothing.
 */
export function LabelBadge({ label, inRow }: { label: LabelView | null | undefined; inRow?: boolean }) {
  if (!label) return null;
  return (
    <Suspense fallback={null}>
      <Body label={label} inRow={inRow} />
    </Suspense>
  );
}
