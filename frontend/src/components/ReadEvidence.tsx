/**
 * What a read says of where an item came from and how far it may be relied on, drawn the
 * same in a search hit and in the document it opens: when the item was created at its
 * source, and its source's grade; a search hit also shows the score its reranker gave it.
 */
import { Badge } from "@clickhouse/click-ui/Badge";
import type { Authority } from "../api";
import { parseChTime } from "../lib/chTime";
import { ListTime } from "./ui/ListTime";

/** Whether a read says when its item was created: only when the source said so. */
export const createdShown = (time?: string | null): time is string => parseChTime(time) != null;

/** Whether a read shows the grade of its item's source: never `unrated`, which every item
 *  of a source with no grade carries. */
export const authorityShown = (authority?: Authority | null): authority is Exclude<Authority, "unrated"> =>
  !!authority && authority !== "unrated";

/** When the item was created at its source; nothing when the source does not say. */
export function CreatedAt({ time }: { time?: string | null }) {
  if (!createdShown(time)) return null;
  return (
    <span>
      Created <ListTime time={time} quiet />
    </span>
  );
}

/** The score a reranker gave a search hit it ordered; nothing for a hit it did not. */
export function RerankScore({ score }: { score?: number | null }) {
  if (typeof score !== "number" || !Number.isFinite(score)) return null;
  return <span>Rerank score {score.toFixed(3)}</span>;
}

/** The grade of the item's source, when it is shown (`authorityShown`). */
export function AuthorityBadge({ authority }: { authority?: Authority | null }) {
  if (!authorityShown(authority)) return null;
  return <Badge size="sm" state="neutral" text={`Authority: ${authority}`} />;
}
