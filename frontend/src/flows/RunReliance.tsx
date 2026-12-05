import { useEffect, useMemo, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Table, type TableRowType } from "@clickhouse/click-ui/Table";
import { getRunReliance, type Identity, type RunRelianceItem, type RunRelianceResponse } from "../api";
import { Chip, ListTime, Loading, Panel, SectionHeading } from "../components/ui";
import { errorLine } from "../lib/errorWords";
import { fmtInt, listTimeTitle } from "../lib/format";
import { useStore } from "../lib/state";
import { isOpAbsent } from "../lib/opAbsent";
import { type ShowMoreRows, useShowMore } from "../lib/useShowMore";
import { versionTime } from "../lib/versionTime";

const TITLE = "What this run read";
/** Rows drawn before the first Show more. */
const FIRST_SHOWN = 10;
/** Revisions of one item drawn; the rest are counted. */
const REVISIONS_SHOWN = 5;

// What each state the server derives reads as: the recall on record, the agent's report, or
// both. The only place the dashboard spells a state; one it has no label for draws no badge.
const LABELS = new Map([
  ["returned", "Recalled"],
  ["reported_and_served", "Recalled, and reported as relied on"],
  ["reported", "Reported as relied on"],
  ["not_recorded", "Reported as relied on, recall not recorded"],
]);

const HEADERS = [{ label: "Item" }, { label: "Revision" }, { label: "Recall and report" }, { label: "Last read" }];

const itemId = (item: RunRelianceItem) => `${item.kind}:${item.key}`;

// The form of an MCP session's run id. The server reads a run's `metadata.session_run` by
// it, and lists that session's reads only for a run whose row holds such a value.
const SESSION_RUN = /^mcp-[0-9a-f]{40}$/;

type Load =
  | { at: "loading" }
  | { at: "absent" }
  | { at: "failed"; line: string }
  | { at: "ready"; answer: RunRelianceResponse };

/** What a run read: each item with the revisions the run was served and what the agent
 *  reported relying on. It owns its panel, since a server that does not serve the read
 *  gets no section at all. Mount it with the run id as `key`: a late answer for another
 *  run then lands on an unmounted section. `metadata` is the run's: a run that names its
 *  MCP session's run there is said to list that session's reads too. */
export function RunReliance({
  identity,
  runId,
  metadata,
}: {
  identity: Pick<Identity, "org" | "namespace">;
  runId: string;
  metadata?: Record<string, unknown>;
}) {
  const [load, setLoad] = useState<Load>({ at: "loading" });
  const { org, namespace } = identity;
  const sessionRun = metadata?.session_run;
  const sessionReads = typeof sessionRun === "string" && SESSION_RUN.test(sessionRun);
  useEffect(() => {
    let live = true;
    setLoad({ at: "loading" });
    getRunReliance({ org, namespace }, runId)
      .then((answer) => {
        if (live) setLoad({ at: "ready", answer });
      })
      .catch((e: unknown) => {
        if (!live) return;
        setLoad(isOpAbsent(e) ? { at: "absent" } : { at: "failed", line: errorLine(e, { read: true }) });
      });
    return () => {
      live = false;
    };
  }, [org, namespace, runId]);

  // A server a release behind: the rest of the run's detail stays as it is.
  if (load.at === "absent") return null;
  return (
    <Panel tone="surface-2" header={<SectionHeading label={TITLE} />}>
      {load.at === "loading" && <Loading layout="inline" label="Loading what this run read" />}
      {load.at === "failed" && (
        <div role="alert" className="text-xs text-text-muted">
          Couldn't load what this run read: {load.line}
        </div>
      )}
      {load.at === "ready" && <Answer answer={load.answer} sessionReads={sessionReads} />}
    </Panel>
  );
}

function Answer({ answer, sessionReads }: { answer: RunRelianceResponse; sessionReads: boolean }) {
  if (!answer.found) return <p className="text-sm">This run was not found in this namespace.</p>;
  if (answer.items.length === 0) {
    return (
      <div className="space-y-2">
        <p className="text-sm">
          No read is on record for this run, and the agent reported no memory it relied on. A read is listed when its
          request names this run, as the coding-agent plugins and the SDK's run scope do.
        </p>
        <Covers sessionReads={sessionReads} />
      </div>
    );
  }
  return <Items items={answer.items} cut={answer.truncated} sessionReads={sessionReads} />;
}

/** What the list covers, in view under it: a read that is not listed is not a read that did
 *  not happen. For a run opened in an MCP session, that the list also holds that session's reads. */
function Covers({ sessionReads }: { sessionReads: boolean }) {
  return (
    <>
      <p className="text-xs text-text-muted">
        Lists the reads Loom recorded under this run for items of this namespace. A read that is not listed may still
        have happened: its record can expire, fail to be written, be filed under another run, or name an item of another
        namespace.
      </p>
      {sessionReads && (
        <p className="text-xs text-text-muted">
          This run was opened in an MCP session. The list also holds the reads that session made while the run was open,
          which Loom recorded under the session's run.
        </p>
      )}
    </>
  );
}

function Items({ items, cut, sessionReads }: { items: RunRelianceItem[]; cut: boolean; sessionReads: boolean }) {
  const how: ShowMoreRows<RunRelianceItem, HTMLTableElement> = {
    key: itemId,
    // The rows are the table's, not a list's: each drawn item with the chip that opens it.
    rows: (table) =>
      [...(table?.querySelectorAll<HTMLElement>("[data-reliance-item]") ?? [])].flatMap(
        (cell): Array<[string, HTMLElement]> => {
          const button = cell.querySelector<HTMLElement>("button");
          return button ? [[cell.dataset.relianceItem ?? "", button]] : [];
        },
      ),
  };
  const more = useShowMore(items, FIRST_SHOWN, how);
  const drawn = more.shown.length;
  // Click UI's Badge measures its text on every render: the rows change only with the items drawn.
  const rows = useMemo(() => items.slice(0, drawn).map(itemRow), [items, drawn]);
  return (
    <div className="space-y-2">
      <Table ref={more.list} aria-label={TITLE} size="sm" headers={HEADERS} rows={rows} />
      {more.moreLabel && (
        <div className="flex flex-wrap items-center gap-2">
          <Button type="empty" htmlType="button" onClick={more.showMore}>
            {more.moreLabel}
          </Button>
          <span className="text-xs text-text-muted">{`Showing ${fmtInt(drawn)} of ${fmtInt(items.length)}`}</span>
        </div>
      )}
      <Covers sessionReads={sessionReads} />
      {items.some((item) => item.state === "reported") && (
        <p className="text-xs text-text-muted">
          A report names no revision, so for a reported memory the revisions shown are what this run was served, not
          which one the agent relied on.
        </p>
      )}
      {cut && (
        <p className="text-xs text-text-muted">
          This list is cut: it keeps every reported item, the items read most recently, and the newest revisions of
          each.
        </p>
      )}
    </div>
  );
}

function itemRow(item: RunRelianceItem): TableRowType {
  const label = LABELS.get(item.state);
  return {
    id: itemId(item),
    items: [
      { label: <ItemChip item={item} /> },
      { label: <Revisions item={item} /> },
      { label: label ? <Badge text={label} state="neutral" size="sm" ellipsisContent={false} /> : null },
      { label: <ListTime time={item.last_served_at} quiet className="text-text-muted" /> },
    ],
  };
}

/** The item as the chip that opens it: a memory in the inspector, a document in the Library.
 *  A kind this build does not know opens nothing and is named beside its key. */
function ItemChip({ item }: { item: RunRelianceItem }) {
  const inspect = useStore((s) => s.inspect);
  const openDocument = useStore((s) => s.openDocument);
  return (
    <div className="flex min-w-0 items-center gap-2" data-reliance-item={itemId(item)}>
      {item.kind === "memory" ? (
        <Chip label={item.key} mono tip="Open this memory" onClick={() => inspect(item.key, { agent: "*" })} />
      ) : item.kind === "document" ? (
        <Chip label={item.key} mono tip="Open this document in the Library" onClick={() => openDocument(item.key)} />
      ) : (
        <>
          <Chip label={item.key} mono />
          <span className="shrink-0 text-xs text-text-muted">{item.kind}</span>
        </>
      )}
    </div>
  );
}

/** The revisions the run was served, highest first. A report with no record shows none:
 *  never the item's latest. */
function Revisions({ item }: { item: RunRelianceItem }) {
  if (item.revisions.length === 0) {
    return item.last_served_at ? <span className="text-text-muted">Revision not recorded</span> : null;
  }
  const rest = item.revisions.length - REVISIONS_SHOWN;
  return (
    <div className="space-y-0.5">
      {item.revisions.slice(0, REVISIONS_SHOWN).map((revision, i) => (
        // The list never reorders: a revision has no id of its own on the wire.
        <div key={i}>
          <RevisionName kind={item.kind} versions={revision.versions} />
        </div>
      ))}
      {rest > 0 && <div className="text-text-muted">{`and ${rest} earlier revision${rest === 1 ? "" : "s"}`}</div>}
    </div>
  );
}

/** One revision by what a person can read: a memory's by the time its stored row was
 *  written (an absolute time, so two written within a day read differently), a document's by
 *  its number. `versions` are ascending; the lowest is the content's first write. */
function RevisionName({ kind, versions }: { kind: string; versions: string[] }) {
  const lowest = versions[0];
  if (lowest === undefined) return <span className="text-text-muted">Version not recorded</span>;
  const written = kind === "memory" ? versionTime(lowest) : null;
  if (written) {
    return (
      <>
        Written <time dateTime={written}>{listTimeTitle(written)}</time>
      </>
    );
  }
  return (
    <>
      {kind === "memory" ? "Version" : "Revision"} <span className="font-mono">{lowest}</span>
    </>
  );
}
