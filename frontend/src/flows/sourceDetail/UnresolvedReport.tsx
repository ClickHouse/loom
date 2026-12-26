import { useState } from "react";
import { Table } from "@clickhouse/click-ui/Table";
import type { Identity } from "../../api";
import { listKnowledgeSources } from "../../api/knowledgeSources";
import { FoldedPanel } from "../../components/docs/FoldedPanel";
import { Alert, Loading } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListTime } from "../../components/ui/ListTime";
import { errorLine } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import type { KnowledgeSourceList, SourceCaller, UnresolvedReport as Report } from "../../lib/knowledgeSources";
import { notApplied, notSupportedLine } from "../../lib/notApplied";
import {
  ADMIN_ONLY,
  allResolve,
  apartLine,
  CHECKED,
  GONE,
  GROUPS_CAPTION,
  LOADING,
  NO_CONTAINER,
  NO_LINKS,
  NO_SCHEME,
  NOT_REPORTED,
  OUT_OF_REACH_NOTE,
  RELOAD,
  STILL_CHECKING,
  THE_REPORT,
  TRUNCATED_LINE,
  UNRESOLVED_HEADING,
  unresolvedSummary,
} from "../../lib/unresolvedWords";

type Place = Pick<Identity, "org" | "namespace">;

type Read =
  | { kind: "report"; report: Report }
  // A server a release behind ignored the field: no count is a result.
  | { kind: "not_applied" }
  // The server answers the report to a namespace admin alone.
  | { kind: "admin_only" }
  // A source whose links are not checked.
  | { kind: "not_reported" }
  // The source is no longer listed.
  | { kind: "gone" }
  | { kind: "error"; error: unknown };

/** What one list read with `unresolved` says of the source's report. */
function readOf(list: KnowledgeSourceList, sourceName: string): Read {
  if (notApplied(list, ["unresolved"]).length > 0) return { kind: "not_applied" };
  if (list.applied?.some((a) => a.field === "unresolved")) return { kind: "admin_only" };
  const entry = list.sources.find((s) => s.name === sourceName);
  if (!entry) return { kind: "gone" };
  return entry.unresolved ? { kind: "report", report: entry.unresolved } : { kind: "not_reported" };
}

/** A part of a group's target address as served, or `empty` in words when it is "". */
function AddressPart({ value, empty }: { value: string; empty: string }) {
  return value ? (
    <code className="font-mono text-xs break-all">{value}</code>
  ) : (
    <span className="text-xs text-text-muted">{empty}</span>
  );
}

/** A report's groups in the answer's order, each sample shown as served. */
function Groups({ report }: { report: Report }) {
  return (
    <Table
      aria-label={GROUPS_CAPTION}
      size="sm"
      headers={[
        { label: "Relation" },
        { label: "Scheme" },
        { label: "Container" },
        { label: "Unresolved" },
        { label: "Declared unresolvable" },
        { label: "Samples" },
      ]}
      rows={report.groups.map((g) => ({
        id: `${g.relation}\u0000${g.scheme}\u0000${g.container}`,
        items: [
          { label: <code className="font-mono text-xs">{g.relation}</code> },
          { label: <AddressPart value={g.scheme} empty={NO_SCHEME} /> },
          { label: <AddressPart value={g.container} empty={NO_CONTAINER} /> },
          { label: <span className="tabular">{fmtInt(g.unresolved)}</span> },
          { label: <span className="tabular">{fmtInt(g.unresolvable)}</span> },
          {
            label: (
              <ul className="space-y-0.5">
                {g.samples.map((sample) => (
                  <li key={sample}>
                    <code className="font-mono text-xs break-all">{sample}</code>
                  </li>
                ))}
              </ul>
            ),
          },
        ],
      }))}
    />
  );
}

/** A source's report: its counts and groups, and, only once every link was walked, that
 *  every checked link resolves or that it has no checked link, so a count not yet made
 *  never reads as a result. */
function ReportView({ report: r }: { report: Report }) {
  const checking = r.complete !== true;
  return (
    <>
      {r.links > 0 && <p>{unresolvedSummary(r)}</p>}
      {r.unresolvable > 0 && <p>{apartLine(r.unresolvable)}</p>}
      {checking ? (
        <p>{STILL_CHECKING}</p>
      ) : (
        r.checked_at && (
          <p>
            {CHECKED} <ListTime time={r.checked_at} />
          </p>
        )
      )}
      {r.groups.length > 0 && <Groups report={r} />}
      {r.truncated && <p>{TRUNCATED_LINE}</p>}
      {!checking && r.links === 0 && <p>{NO_LINKS}</p>}
      {!checking && r.links > 0 && r.unresolved === 0 && <p>{allResolve(r)}</p>}
      <p className="text-xs text-text-muted">{OUT_OF_REACH_NOTE}</p>
    </>
  );
}

/** The panel's body, mounted when it first opens: one list read with `unresolved`, and
 *  another on each Reload, which keeps the last read and the button on screen meanwhile. */
function ReportBody({ place, sourceName }: { place: Place; sourceName: string }) {
  const [nonce, setNonce] = useState(0);
  const [read, setRead] = useState<Read | null>(null);
  const [loading, setLoading] = useState(true);
  useAbortableEffect(
    async (signal, live) => {
      setLoading(true);
      try {
        const list = await listKnowledgeSources(place, { unresolved: true, signal });
        if (live()) setRead(readOf(list, sourceName));
      } catch (error) {
        if (live()) setRead({ kind: "error", error });
      } finally {
        if (live()) setLoading(false);
      }
    },
    [place.org, place.namespace, sourceName, nonce],
  );
  if (read === null) return <Loading label={LOADING} layout="inline" />;
  return (
    <div className="space-y-2 text-sm" aria-busy={loading || undefined}>
      {read.kind === "report" && <ReportView report={read.report} />}
      {read.kind === "not_applied" && (
        <Alert role="status" state="warning" size="small" text={notSupportedLine(THE_REPORT)} />
      )}
      {read.kind === "admin_only" && <p>{ADMIN_ONLY}</p>}
      {read.kind === "not_reported" && <p>{NOT_REPORTED}</p>}
      {read.kind === "gone" && <p>{GONE}</p>}
      {read.kind === "error" && (
        <Alert role="alert" state="danger" size="small" text={errorLine(read.error, { read: true })} />
      )}
      <BusyButton type="secondary" htmlType="button" busy={loading} onClick={() => setNonce((n) => n + 1)}>
        {RELOAD}
      </BusyButton>
    </div>
  );
}

/**
 * Unresolved references, in a source's Coverage section: for the place's administrator and
 * a platform administrator, the links the source's items assert whose target they cannot
 * read, by relation, scheme and container with sample addresses, and the links to schemes
 * the source declares unresolvable counted apart. The panel is folded on every view, its
 * open state not remembered, and reads the report only when opened, never with the Sources
 * list; Reload reads it again, while the check itself runs on the server's schedule.
 */
export function UnresolvedReport({
  place,
  sourceName,
  caller,
}: {
  place: Place;
  sourceName: string;
  caller: SourceCaller;
}) {
  if (!caller.admin && !caller.platformAdmin) return null;
  return (
    <FoldedPanel label={UNRESOLVED_HEADING} level={4}>
      {() => <ReportBody place={place} sourceName={sourceName} />}
    </FoldedPanel>
  );
}
