/**
 * What a read says of where an item came from and how far it may be relied on, drawn the
 * same in a search hit and in the document it opens: when the item was created at its
 * source, and its source's grade.
 */
import { Badge } from "@clickhouse/click-ui/Badge";
import type { Authority } from "../api";
import { parseChTime } from "../lib/chTime";
import { ListTime } from "./ui/ListTime";

/** When the item was created at its source; nothing when the source does not say. */
export function CreatedAt({ time }: { time?: string | null }) {
  if (!parseChTime(time)) return null;
  return (
    <span>
      Created <ListTime time={time} quiet />
    </span>
  );
}

/** The grade of the item's source; nothing for `unrated`, which every item of a source
 *  with no grade carries. */
export function AuthorityBadge({ authority }: { authority?: Authority | null }) {
  if (!authority || authority === "unrated") return null;
  return <Badge size="sm" state="neutral" text={`Authority: ${authority}`} />;
}
