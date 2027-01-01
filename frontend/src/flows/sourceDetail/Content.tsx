import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { listGrants } from "../../api";
import { listKnowledgeSources } from "../../api/knowledgeSources";
import { humanizeError } from "../../lib/errorWords";
import {
  EDIT_RECORDING_LABEL,
  type ExtractorListing,
  extractorListing,
  isAssignedSource,
  isWorkerSource,
  type KnowledgeSourceDetail,
  type SourceExtractor,
  syncCountsWithheld,
} from "../../lib/knowledgeSources";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { CopyButton } from "../../components/CopyButton";
import { PageLink } from "../../components/PageLink";
import { HeldCases } from "../../components/SuiteHoldNotice";
import { SectionHeading, Unavailable } from "../../components/ui";
import { heldWords } from "../../views/admin/ProposalChecksCell";
import { SourceProfileSection } from "../SourceProfileSection";
import { DecisionMining } from "./DecisionMining";
import type { RowActionControl } from "./view";

/** What the Content section says while a required regression suite holds none of the
 *  source's files. */
export const CONTENT_EMPTY = "No file of this source waits for a regression suite.";
/** What it says where the server withheld a source's held files from the caller with its
 *  turn counts (`syncCountsWithheld`): the empty list it answers is no count. */
export const CONTENT_HELD_WITHHELD =
  "Your labels may hide a document of this namespace, or could not be read, so the files a required regression suite holds are not shown.";
/** What it says for a mirrored assignment, whose held files the server shows no reader. */
export const CONTENT_HELD_MIRRORED =
  "This source's copies are mirrored, so the files a required regression suite holds are not shown.";

/** The heading over an extractor's counters. */
export const EXTRACTORS_SINCE = "Since this version first ran";

/** The button that opens Edit items over the details. */
export const EDIT_ITEMS_AND_OPTIONS = "Edit items and options";

/** How an extractor's links are read, as the source list answers it to a namespace admin,
 *  with no count: the Link audits screen gives those over the samples the admin can read.
 *  Null when the list answers none. */
function auditWords(x: SourceExtractor): string | null {
  if (!x.serving) return null;
  return x.serving === "strong" ? "links are strong" : "links are leads";
}

/**
 * The place's administrator's view of what the source's copies hold: its decision mining
 * (`DecisionMining`), the files a required regression suite holds back, then, for a source
 * this server syncs, the reference extractors its profile runs, and its link profile, which
 * a source assigned to a worker subject takes too. The extractors and the defaults the
 * editor offers are the namespace's list answer's, which inspect does not hold: the page's
 * (`listed`) when it has read one, which an apply that changed the profile has the page
 * read again (`onChanged`), else one read here, and again after each such apply. The field
 * classes a facet rule may name are the grant list's. Where the row menu offers Edit items
 * (`editItems`), the section opens it first: what the source reads and the options its
 * kind takes, in the fields Add a source draws.
 */
export function Content({
  org,
  namespace,
  detail,
  listed,
  onChanged,
  onMiningChanged,
  onShowWaiting,
  editItems,
}: {
  org: string;
  namespace: string;
  detail: KnowledgeSourceDetail;
  /** The row menu's Edit items; absent where it offers none to this caller. */
  editItems?: RowActionControl;
  /** The page's list answer for the source; absent when the page holds none. */
  listed?: ExtractorListing;
  /** The server stored a change of the source's profile. */
  onChanged?: () => void;
  /** The server stored a change of the source's decision mining. */
  onMiningChanged: () => void;
  /** Shows the channels waiting for the mining notice in the details' waiting list. */
  onShowWaiting?: () => void;
}) {
  // A source worker's own registration takes no profile: its items are its worker's. An
  // assigned source's copies take its profile at their next upload, and the list counts
  // no extractor of theirs.
  const synced = !isWorkerSource(detail);
  const profiled = synced || isAssignedSource(detail);
  const [applies, setApplies] = useState(0);
  const [read, setRead] = useState<ExtractorListing | null>(null);
  const [listError, setListError] = useState<unknown>(null);
  const reads = profiled && !listed;
  useAbortableEffect(
    async (signal, live) => {
      if (!reads) return;
      try {
        const list = await listKnowledgeSources({ org, namespace }, { signal });
        if (!live()) return;
        setRead(extractorListing(list, detail.name));
        setListError(null);
      } catch (e) {
        if (live()) setListError(e);
      }
    },
    [org, namespace, detail.name, reads, applies],
  );
  const shown = listed ?? read;
  // The deployment's field classes: one row of the grant list answers them.
  const [fieldClasses, setFieldClasses] = useState<string[] | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      if (!profiled) return;
      try {
        const page = await listGrants({ org, namespace }, { limit: 1, signal });
        if (live()) setFieldClasses(page.defined_field_classes ?? null);
      } catch {
        // No class picker: a facet rule's JSON still names one, and the dry run checks it.
      }
    },
    [org, namespace, profiled],
  );
  return (
    <div className="space-y-6">
      {editItems && (
        <div>
          <Unavailable reason={editItems.reason}>
            <Button type="secondary" htmlType="button" disabled={editItems.disabled} onClick={editItems.onPress}>
              {detail.kind === "recording" ? EDIT_RECORDING_LABEL : EDIT_ITEMS_AND_OPTIONS}
            </Button>
          </Unavailable>
        </div>
      )}
      <DecisionMining
        org={org}
        namespace={namespace}
        detail={detail}
        onChanged={onMiningChanged}
        onShowWaiting={onShowWaiting}
      />
      <HeldFiles org={org} namespace={namespace} detail={detail} />
      {synced && (
        <Extractors listed={shown} error={listed ? null : listError} source={detail.name} namespace={namespace} />
      )}
      {profiled && (
        <SourceProfileSection
          org={org}
          namespace={namespace}
          detail={detail}
          extractorDefaults={shown?.defaults}
          onApplied={() => {
            setApplies((n) => n + 1);
            onChanged?.();
          }}
          fieldClasses={fieldClasses}
        />
      )}
    </div>
  );
}

const reasons = (dropped: Readonly<Record<string, number>>) =>
  Object.entries(dropped)
    .filter(([, n]) => n > 0)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([reason, n]) => `${reason.replaceAll("_", " ")} ${fmtInt(n)}`)
    .join(", ");

/**
 * The reference extractors the source's profile runs, each with its version, its origin
 * and what it did since that version first ran: the counters start again at a new
 * version, unlike the last pass's link counts in Coverage. To a namespace admin each also
 * shows its audit, and Audit links opens it on the Review queue's Link audits tab. Nothing
 * for an older server, which lists no extractor.
 */
function Extractors({
  listed,
  error,
  source,
  namespace,
}: {
  listed: ExtractorListing | null;
  error: unknown;
  source: string;
  namespace: string;
}) {
  if (error) return <p className="text-sm text-text-muted">{humanizeError(error, { read: true })}</p>;
  const extractors = listed?.extractors;
  if (!extractors) return null;
  return (
    <section>
      <SectionHeading label="Reference extractors" level={4} count={extractors.length} />
      {extractors.length === 0 ? (
        <p className="text-sm text-text-muted">The link profile runs no reference extractor.</p>
      ) : (
        <>
          <p className="text-xs text-text-muted">{EXTRACTORS_SINCE}</p>
          <ul aria-label={EXTRACTORS_SINCE} className="mt-1 divide-y divide-border">
            {extractors.map((x) => {
              const dropped = reasons(x.dropped ?? {});
              const cut = x.read_in_part ?? 0;
              const audit = auditWords(x);
              return (
                <li key={x.id} className="space-y-0.5 py-1.5 text-xs">
                  <div className="flex flex-wrap items-center gap-x-2">
                    <span className="break-all font-mono">{x.id}</span>
                    <span>version {fmtInt(x.version)}</span>
                    <span className="text-text-muted">{x.origin}</span>
                  </div>
                  <div className="text-text-muted">
                    matched {fmtInt(x.matched)}, linked {fmtInt(x.linked)}
                    {dropped && `; dropped: ${dropped}`}
                    {cut > 0 && `; ${fmtInt(cut)} ${cut === 1 ? "item" : "items"} read in part`}
                  </div>
                  {audit && (
                    <div className="flex flex-wrap items-center gap-x-2 text-text-muted">
                      <span>{audit}</span>
                      <PageLink
                        view="admin:review_queue"
                        query={{ tab: "link_audits", audit_source: source, audit_extractor: x.id }}
                        namespace={namespace}
                        label={`Audit links of ${x.id}`}
                        mono={false}
                      >
                        Audit links
                      </PageLink>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        </>
      )}
    </section>
  );
}

/**
 * What the source's copies hold back: the files a required regression suite holds, as the
 * server listed them to the place's administrator, each with the cases of its text. An
 * older server answers none. A source whose turn counts are withheld, shared or assigned,
 * and a mirrored assignment, answer none too, which says nothing of what is held, so the
 * section says the files are not shown.
 */
function HeldFiles({ org, namespace, detail }: { org: string; namespace: string; detail: KnowledgeSourceDetail }) {
  const held = detail.sync.checks_held ?? [];
  const heldTotal = detail.sync.checks_held_total ?? 0;
  // The held files whose cases are open, by address. While one is, the list is not a
  // scroll box of its own: a table never sits in a second one.
  const [casesOpen, setCasesOpen] = useState<ReadonlySet<string>>(new Set());
  const showCases = (uri: string, open: boolean) =>
    setCasesOpen((was) => {
      const next = new Set(was);
      if (open) next.add(uri);
      else next.delete(uri);
      return next;
    });
  const notShown = syncCountsWithheld(detail)
    ? CONTENT_HELD_WITHHELD
    : isAssignedSource(detail) && detail.access === "mirrored"
      ? CONTENT_HELD_MIRRORED
      : null;
  if (notShown) return <p className="text-sm text-text-muted">{notShown}</p>;
  if (heldTotal === 0) return <p className="text-sm text-text-muted">{CONTENT_EMPTY}</p>;
  return (
    <section>
      <SectionHeading label="Held by a required regression suite" level={4} count={heldTotal} />
      <p className="text-sm text-text-muted">
        These files changed at the source and wait for passing results. The stored revision of each stays served.
      </p>
      <ul className={`mt-1 divide-y divide-border ${casesOpen.size === 0 ? "max-h-64 overflow-y-auto" : ""}`}>
        {held.map((h) => {
          const words = heldWords(h);
          return (
            <li key={h.source_uri} className="space-y-1 py-1.5 text-xs">
              <div className="break-all font-mono">{h.source_uri}</div>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span>
                  Suite <span className="break-all font-mono">{h.suite}</span>, revision {fmtInt(h.revision)}
                </span>
                {words && <Badge text={words.text} state={words.state} size="sm" ellipsisContent={false} />}
              </div>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span className="break-all font-mono">{h.content_sha256}</span>
                <CopyButton
                  text={h.content_sha256}
                  label="Copy hash"
                  ariaLabel={`Copy hash of ${h.source_uri}`}
                  className="shrink-0"
                />
              </div>
              {/* The read is the administrator's: the server refuses any other role. */}
              {h.content_sha256 && (
                <HeldCases
                  scope={{ org, namespace }}
                  target={{ sourceUri: h.source_uri }}
                  contentSha256={h.content_sha256}
                  of={h.source_uri}
                  onOpenChange={(open) => showCases(h.source_uri, open)}
                />
              )}
            </li>
          );
        })}
      </ul>
      {heldTotal > held.length && (
        <p className="mt-1 text-xs text-text-muted">and {fmtInt(heldTotal - held.length)} more</p>
      )}
      <p className="mt-1 text-xs text-text-muted">
        An administrator of the namespace records passing results for a hash from a runner, under the document's
        address; the next sync writes the file.
      </p>
    </section>
  );
}
