import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import type { DecisionOrigin } from "../api";
import type { DecisionVersion, DecisionVersionSource } from "../api/admin";
import { ORIGIN_WORDS, changedByWords } from "../lib/decisionWords";
import { offsetText } from "../lib/discussion";
import { listTimeTitle } from "../lib/format";
import { CURRENT_LABEL } from "../lib/pastTimeWords";
import { OriginBadge } from "./DecisionTrust";
import { SkeletonText } from "./Skeleton";
import { ExternalLink, LoadingSkeleton, SectionHeading } from "./ui";

// A decision's versions as its sources said them, oldest said first, each naming the memory
// versions below that hold its text, then the heading of those memory versions.

/** The decision versions of the drawer's History read: null while it loads, "failed" when
 *  the read failed. */
export type DecisionVersionsRead = DecisionVersion[] | null | "failed";

export const VERSIONS_FAILED = "Couldn't load this decision's versions.";
export const ONE_VERSION = "One version so far.";
export const SOURCE_REMOVED = "Source removed";
export const NO_MEMORY_VERSION = "Found after a later version; never the current text";
export const SUPERSEDED_LABEL = "Superseded";
/** The sources folded past the lineage limit: kept with their quotes emptied, so a version
 *  lists none of them. */
export const foldedLine = (n: number) =>
  `${n} more ${n === 1 ? "source states" : "sources state"} this decision; their quotes are not kept, so they are not listed`;
/** A link to a memory version's row below, in the words that row is labelled with. */
export const memoryVersionLink = (label: string) =>
  label === CURRENT_LABEL ? "Current memory version" : `Memory version of ${label}`;
/** The memory versions a decision version names whose rows are not loaded. */
export const notLoadedLine = (n: number) =>
  n === 1 ? "A memory version not loaded below" : `${n} memory versions not loaded below`;

const isOrigin = (origin: string): origin is DecisionOrigin => origin in ORIGIN_WORDS;

/** One source that said the version: its origin, title, speaker, time, offset and link. */
function SourceLine({ source }: { source: DecisionVersionSource }) {
  const parts = [
    source.source_title,
    source.speaker ? `Said by ${source.speaker}` : "",
    source.origin === "meeting" && source.offset_ms !== null ? offsetText(source.offset_ms, "turn") : "",
    listTimeTitle(source.said_at),
  ].filter(Boolean);
  return (
    <li className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-muted">
      {isOrigin(source.origin) && <OriginBadge origin={source.origin} />}
      {parts.length > 0 && <span>{parts.join(" · ")}</span>}
      {source.link && (
        <ExternalLink href={source.link} size="sm">
          Open the source
        </ExternalLink>
      )}
    </li>
  );
}

/** A read that names no version shows nothing, not even the memory versions' heading: a
 *  server a release behind, a reply cut to its budget and a read that degraded all leave
 *  the versions out, so none named does not mean none were recorded. */
export function DecisionHistory({
  read,
  lineageFolded = 0,
  onRetry,
  memoryVersionLabel,
  onOpenMemoryVersion,
}: {
  read: DecisionVersionsRead;
  /** The sources past the lineage limit that state the current version. */
  lineageFolded?: number;
  onRetry: () => void;
  /** The label of the memory version's row; null when that row is not loaded. */
  memoryVersionLabel: (versionText: string) => string | null;
  /** Brings the memory version's row below into view; null while History lists no rows. */
  onOpenMemoryVersion: ((versionText: string) => void) | null;
}) {
  if (Array.isArray(read) && read.length === 0) return null;
  return (
    <>
      <div className="mb-3">
        <SectionHeading label="Versions by said time" level={4} />
        {read === null ? (
          <LoadingSkeleton label="Loading versions">
            <SkeletonText lines={2} />
          </LoadingSkeleton>
        ) : read === "failed" ? (
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span>{VERSIONS_FAILED}</span>
            <Button type="secondary" htmlType="button" onClick={onRetry}>
              Retry
            </Button>
          </div>
        ) : (
          <Versions
            read={read}
            lineageFolded={lineageFolded}
            memoryVersionLabel={memoryVersionLabel}
            onOpenMemoryVersion={onOpenMemoryVersion}
          />
        )}
      </div>
      <SectionHeading label="Memory versions" level={4} />
    </>
  );
}

function Versions({
  read,
  lineageFolded,
  memoryVersionLabel,
  onOpenMemoryVersion,
}: {
  read: DecisionVersion[];
  lineageFolded: number;
  memoryVersionLabel: (versionText: string) => string | null;
  onOpenMemoryVersion: ((versionText: string) => void) | null;
}) {
  return (
    <>
      <ol className="space-y-2">
        {read.map((v) => (
          <li key={v.version_id} className="rounded-md bg-surface-2 px-2 py-1.5 text-xs">
            <div className="flex flex-wrap items-center gap-2 text-text-muted">
              <Badge
                size="sm"
                state={v.current ? "success" : "neutral"}
                text={v.current ? CURRENT_LABEL : SUPERSEDED_LABEL}
              />
              {v.said_at && <span className="tabular">{listTimeTitle(v.said_at)}</span>}
              <span>{changedByWords(v.changed_by)}</span>
            </div>
            {v.statement && <p className="mt-1 text-text [overflow-wrap:anywhere]">{v.statement}</p>}
            {v.source_gone ? (
              <p className="mt-1 text-text-muted">{SOURCE_REMOVED}</p>
            ) : (
              v.lineage.length > 0 && (
                <ul className="mt-1 space-y-1">
                  {v.lineage.map((s, i) => (
                    <SourceLine key={`${s.address || s.link}:${i}`} source={s} />
                  ))}
                  {v.current && lineageFolded > 0 && (
                    <li className="text-xs text-text-muted">{foldedLine(lineageFolded)}</li>
                  )}
                </ul>
              )
            )}
            <MemoryVersions versions={v.memory_versions} labelOf={memoryVersionLabel} onOpen={onOpenMemoryVersion} />
          </li>
        ))}
      </ol>
      {read.length === 1 && <p className="mt-1 text-xs text-text-muted">{ONE_VERSION}</p>}
    </>
  );
}

/** The memory versions that hold a decision version's text: each loaded one by its row's
 *  label, a link to that row while History lists it, and a count of those not loaded. */
function MemoryVersions({
  versions,
  labelOf,
  onOpen,
}: {
  versions: string[];
  labelOf: (versionText: string) => string | null;
  onOpen: ((versionText: string) => void) | null;
}) {
  const labelled = versions.map((m) => ({ m, label: labelOf(m) }));
  const unloaded = labelled.filter((l) => l.label === null).length;
  return (
    <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-text-muted">
      {versions.length === 0 && <span>{NO_MEMORY_VERSION}</span>}
      {labelled.map(({ m, label }) =>
        label === null ? null : onOpen ? (
          <button
            key={m}
            type="button"
            className="underline decoration-dotted hover:text-text"
            onClick={() => onOpen(m)}
          >
            {memoryVersionLink(label)}
          </button>
        ) : (
          <span key={m}>{memoryVersionLink(label)}</span>
        ),
      )}
      {unloaded > 0 && <span>{notLoadedLine(unloaded)}</span>}
    </div>
  );
}
