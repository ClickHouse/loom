import type { BadgeState } from "@clickhouse/click-ui/Badge";

// The words every surface that shows what was recorded at another time shares: the
// control, a key read at a time, and what a run was served.

/** The answer without `coverage` is today's row from a server that did not read the time
 *  fields: it is an error, never shown as the value of then. */
export const NOT_ANSWERED =
  "The server did not answer for the time asked: its answer carries no coverage. Nothing is shown; try again.";

/** What a text of then reads as against today, as a badge. The server derives the word. */
export const SINCE: Record<string, { text: string; state: BadgeState }> = {
  current: { text: "unchanged since", state: "success" },
  changed: { text: "changed since", state: "warning" },
  deleted: { text: "deleted since", state: "danger" },
};

/** What stands in for a text a later deletion withholds. */
export const WITHHELD_WORDS = "The text matches a deletion and is not shown.";
