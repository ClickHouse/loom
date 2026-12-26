import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import type { DecisionOrigin } from "../api";
import type { DecisionVersion, DecisionVersionSource } from "../api/admin";
import { ORIGIN_WORDS, changedByWords } from "../lib/decisionWords";
import { offsetText } from "../lib/discussion";
import { listTimeTitle } from "../lib/format";
import { CURRENT_LABEL } from "../lib/pastTimeWords";
import { OriginBadge } from "./DecisionTrust";
import { SectionEmpty } from "./SectionEmpty";
import { SkeletonText } from "./Skeleton";
import { ExternalLink, LoadingSkeleton, SectionHeading } from "./ui";

// A decision's versions as its sources said them, oldest said first, each naming the memory
// versions below that hold its text.

/** The decision versions of the drawer's History read: null while it loads, "failed" when
 *  the read failed. */
export type DecisionVersionsRead = DecisionVersion[] | null | "failed";

export const VERSIONS_FAILED = "Couldn't load this decision's versions.";
export const NO_VERSIONS = "No versions recorded yet.";
export const ONE_VERSION = "One version so far.";
export const SOURCE_REMOVED = "Source removed";
export const NO_MEMORY_VERSION = "Found after a later version; never the current text";
export const SUPERSEDED_LABEL = "Superseded";
export const foldedLine = (n: number) =>
  `${n} more ${n === 1 ? "source states" : "sources state"} this decision; only the first and the latest are shown`;

/** Orders version numbers sent as decimal strings, past 2^53. */
const byNumber = (a: string, b: string) => a.length - b.length || (a < b ? -1 : a > b ? 1 : 0);

/** Each memory version a decision version names, numbered from 1 in write order. */
function memoryVersionNumbers(versions: DecisionVersion[]): Map<string, number> {
  const all = [...new Set(versions.flatMap((v) => v.memory_versions))].sort(byNumber);
  return new Map(all.map((v, i) => [v, i + 1]));
}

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

export function DecisionHistory({
  read,
  lineageFolded = 0,
  onRetry,
  memoryVersionShown,
  onOpenMemoryVersion,
}: {
  read: DecisionVersionsRead;
  /** The sources past the lineage limit that state the current version. */
  lineageFolded?: number;
  onRetry: () => void;
  /** Whether the memory version's row is on screen below. */
  memoryVersionShown: (versionText: string) => boolean;
  /** Brings the memory version's row below into view. */
  onOpenMemoryVersion: (versionText: string) => void;
}) {
  const heading = <SectionHeading label="Versions by said time" level={4} />;
  if (read === null)
    return (
      <div className="mb-3">
        {heading}
        <LoadingSkeleton label="Loading versions">
          <SkeletonText lines={2} />
        </LoadingSkeleton>
      </div>
    );
  if (read === "failed")
    return (
      <div className="mb-3">
        {heading}
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span>{VERSIONS_FAILED}</span>
          <Button type="secondary" htmlType="button" onClick={onRetry}>
            Retry
          </Button>
        </div>
      </div>
    );
  if (!read.length)
    return (
      <div className="mb-3">
        {heading}
        <SectionEmpty>{NO_VERSIONS}</SectionEmpty>
      </div>
    );
  const numbers = memoryVersionNumbers(read);
  return (
    <div className="mb-3">
      {heading}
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
            <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-text-muted">
              {v.memory_versions.length === 0 ? (
                <span>{NO_MEMORY_VERSION}</span>
              ) : (
                v.memory_versions.map((m) => {
                  const label = `Memory version ${numbers.get(m)}`;
                  return memoryVersionShown(m) ? (
                    <button
                      key={m}
                      type="button"
                      className="underline decoration-dotted hover:text-text"
                      onClick={() => onOpenMemoryVersion(m)}
                    >
                      {label}
                    </button>
                  ) : (
                    <span key={m}>{label}</span>
                  );
                })
              )}
            </div>
          </li>
        ))}
      </ol>
      {read.length === 1 && <p className="mt-1 text-xs text-text-muted">{ONE_VERSION}</p>}
    </div>
  );
}
