// What the Memories page's two bulk dialogs share: the table of the rows a preview or a
// write answered, each with its marks and what the call did or would do to it, in the
// server's words, and the expiry choices both offer.
import { memo, useRef } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Table } from "@clickhouse/click-ui/Table";
import type { MemoryApplyRow } from "../api";
import { type ShowMoreRows, useShowMore } from "../lib/useShowMore";

/** The rows drawn before Show more. */
const FIRST_ROWS = 100;
export const HOUR = 60 * 60;
/** How long until the memories expire. */
export const EXPIRE_IN = [
  { label: "1 hour", seconds: HOUR },
  { label: "1 day", seconds: 24 * HOUR },
  { label: "1 week", seconds: 7 * 24 * HOUR },
  { label: "30 days", seconds: 30 * 24 * HOUR },
];
export const NO_VERSIONS = "This server cannot apply a reviewed preview yet.";

export type ApplyAction = "delete" | "expire";

const OUTCOME = {
  delete: { would_apply: "Will delete", applied: "Deleted", noop: "Unchanged" },
  expire: { would_apply: "Will expire", applied: "Set to expire", noop: "Unchanged" },
};

/** What the call did, or would do, to a row; a refusal or a failure in the server's words. */
export function outcomeOf(row: MemoryApplyRow, action: ApplyAction): string {
  if (row.status !== "refused" && row.status !== "failed") return OUTCOME[action][row.status];
  const lead = row.status === "refused" ? "Refused" : "Failed";
  return row.detail ? `${lead}: ${row.detail}` : lead;
}

/** A row as the table draws it. */
export interface ApplyShown {
  /** What tells this row from the others: two writers can hold one key. */
  id: string;
  row: Pick<MemoryApplyRow, "memory_key" | "pinned" | "verified" | "has_files">;
  /** Who wrote the row, for a table with the writer column. */
  writer?: string;
  outcome: string;
}

/** A row's marks. Click UI's Badge measures its text on every render, so a row's badges
 *  render again only when its marks change. */
const Marks = memo(function Marks({ pinned, verified, files }: { pinned: boolean; verified: boolean; files: boolean }) {
  return (
    <span className="flex flex-wrap gap-1">
      {pinned && <Badge text="Pinned" state="neutral" size="sm" />}
      {verified && <Badge text="Verified" state="neutral" size="sm" />}
      {files && <Badge text="File rules" state="neutral" size="sm" />}
    </span>
  );
});

// The rows hold no control, so the last Show more hands the focus to their region.
const SHOW_MORE: ShowMoreRows<ApplyShown, HTMLElement> = { key: (s) => s.id, rows: () => [] };

const KEY = { label: "Key" };
const WRITER = { label: "Writer" };
const MARKS = { label: "Marks", width: "200px" };
const RESULT = { label: "Result" };

/** The rows of a bulk change, the first hundred and then a step at a time; `name` is what
 *  the table and its scrolling region are called. */
export const ApplyRowsTable = memo(function ApplyRowsTable({
  name,
  rows,
  writer = false,
}: {
  name: string;
  rows: ApplyShown[];
  /** Draw the writer column: the rows are of more than one writer. */
  writer?: boolean;
}) {
  const region = useRef<HTMLElement | null>(null);
  const { shown, moreLabel, showMore } = useShowMore(rows, FIRST_ROWS, SHOW_MORE, null, () => region.current);
  return (
    <>
      {/* A named, focusable region: a keyboard reaches and scrolls the rows under the totals. */}
      <section
        ref={region}
        // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrolling region takes focus so its rows scroll from the keyboard
        tabIndex={0}
        aria-label={name}
        className="max-h-[40vh] overflow-y-auto"
      >
        <Table
          aria-label={name}
          size="sm"
          headers={writer ? [KEY, WRITER, MARKS, RESULT] : [KEY, MARKS, RESULT]}
          rows={shown.map(({ id, row, writer: by, outcome }) => ({
            id,
            items: [
              { label: <span className="break-all font-mono">{row.memory_key}</span>, overflowMode: "wrap" as const },
              ...(writer ? [{ label: by ?? "", overflowMode: "wrap" as const }] : []),
              {
                label: (
                  <Marks pinned={row.pinned === true} verified={row.verified === true} files={row.has_files === true} />
                ),
              },
              { label: outcome, overflowMode: "wrap" as const },
            ],
          }))}
        />
      </section>
      {moreLabel && (
        <Button type="secondary" htmlType="button" onClick={showMore}>
          {moreLabel}
        </Button>
      )}
    </>
  );
});
