import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { inspectKnowledgeSource } from "../api/knowledgeSources";
import {
  absentHeldLine,
  accessRuleWords,
  detailsHidden,
  evidenceWords,
  isAssignedSource,
  isWorkerSource,
  kindLabel,
  LAST_FULL_LISTING,
  RETIREMENT_HELD,
  sourceConfigText,
  sourceItemText,
  syncBadge,
  type KnowledgeSourceDetail,
  type PlaceNoun,
} from "../lib/knowledgeSources";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import { NameBadge } from "../components/AgentBadge";
import { CopyButton } from "../components/CopyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert, ListTime, Loading, MetaList, MetaRow, SectionHeading } from "../components/ui";
import { heldWords } from "../views/admin/ProposalChecksCell";

const UNAVAILABLE = "Not available to you";
const WORKER = "Not shown for worker sources";
// The server withholds an owner's details too when it cannot verify their connection,
// grant or destination.
const UNVERIFIED = "Your access to this source could not be verified";
const OWNER_LIVE = "As its owner you also get live results from the provider in your own searches.";

/** One document source as knowledge.source.inspect answers it: its settings, who reads
 *  its copies as the server states it, its last sync and the documents it wrote. */
export function SourceDetailsDialog({
  org,
  namespace,
  name,
  noun,
  onClose,
}: {
  org: string;
  namespace: string;
  name: string;
  /** What the copy calls the place the source lives on. */
  noun: PlaceNoun;
  onClose: () => void;
}) {
  const [detail, setDetail] = useState<KnowledgeSourceDetail | null>(null);
  const [error, setError] = useState<unknown>(null);
  useAbortableEffect(
    (signal, live) => {
      inspectKnowledgeSource({ org, namespace }, name, { signal })
        .then((d) => live() && setDetail(d))
        .catch((e) => live() && setError(e));
    },
    [org, namespace, name],
  );
  const okTurn = detail?.sync.status === "ok";
  // The server shows a connected source's details only to its verified owner, and a
  // worker source's to nobody.
  const worker = !!detail && isWorkerSource(detail);
  const hidden = !!detail && (detailsHidden(detail) || worker);
  const unavailable = worker ? WORKER : detail?.owned_by_caller ? UNVERIFIED : UNAVAILABLE;
  // A source worker's registration reads selected resources, live or from a copy.
  const rule = accessRuleWords(detail?.access_rule, noun, worker && !!detail && !isAssignedSource(detail));
  const evidence = detail ? evidenceWords(detail) : null;
  // The provider answers a connected source's owner live only when the server verified
  // them and the source is served, which is when the provider's permissions decide who
  // reads its copies.
  const ownerLive =
    !hidden && detail?.credential_mode === "connected" && detail.owned_by_caller === true && rule.token !== "";
  const copies = [rule.copy, rule.later].filter(Boolean);
  // The files a required regression suite holds, as the server listed them to this caller;
  // a source whose copies are in a mirror, and an older server, answer none.
  const held = detail?.sync.checks_held ?? [];
  const heldTotal = detail?.sync.checks_held_total ?? 0;
  return (
    <Modal open onOpenChange={(v) => !v && onClose()} title={name} className="w-full max-w-[640px]">
      {!!error && <Alert role="alert" state="danger" text={humanizeError(error, { read: true })} />}
      {!error && detail === null && <Loading label="Loading the source" />}
      {detail && (
        <div className="space-y-4">
          <MetaList>
            <MetaRow label="Kind">{kindLabel(detail.kind)}</MetaRow>
            <MetaRow label="Access">
              {[rule.policy, ...rule.limits, rule.token].filter(Boolean).map((line) => (
                <div key={line}>{line}</div>
              ))}
            </MetaRow>
            {/* Whether a current listing of the provider's permissions stands behind the
                copies: a connected source's to its owner, and that of a source no person
                owns to the place's administrators. */}
            {evidence && (
              <MetaRow label="Permissions">
                {evidence.badge && (
                  <div>
                    <Badge text={evidence.badge} state="warning" size="sm" />
                  </div>
                )}
                <div>{evidence.text}</div>
              </MetaRow>
            )}
            {/* Left out when the server answers neither fact about the copies. */}
            {copies.length > 0 && (
              <MetaRow label="Copies">
                {copies.map((line) => (
                  <div key={line}>{line}</div>
                ))}
                {ownerLive && <div>{OWNER_LIVE}</div>}
              </MetaRow>
            )}
            {/* What it reads: its items; a recording source's config, or an older
                server's, which answers no items. */}
            {hidden ? (
              <MetaRow label="Reads">{unavailable}</MetaRow>
            ) : detail.items?.length ? (
              <MetaRow label="Reads" mono>
                {detail.items.map((item) => (
                  <div key={sourceItemText(item)}>{sourceItemText(item)}</div>
                ))}
              </MetaRow>
            ) : (
              Object.entries(detail.config).map(([k, v]) => (
                <MetaRow key={k} label={k} mono>
                  {sourceConfigText(v)}
                </MetaRow>
              ))
            )}
            {!!detail.include?.length && <MetaRow label="File kinds">{detail.include.join(", ")}</MetaRow>}
            {/* The person whose account reads the source, and who alone reconnects it:
                answered to them and to the place's administrators. */}
            {!!detail.owner_subject && (
              <MetaRow label="Connected by">
                <NameBadge name={detail.owner_subject} quiet />
              </MetaRow>
            )}
            <MetaRow label="Added by">{hidden ? unavailable : detail.created_by || "—"}</MetaRow>
            <MetaRow label="Last sync">
              {hidden && unavailable}
              {!hidden && detail.sync.last_synced_at && (
                <>
                  <ListTime time={detail.sync.last_synced_at} />
                  {" · "}
                </>
              )}
              {!hidden && syncBadge(detail.sync, detail.credential_mode).text}
            </MetaRow>
            {/* An assigned source's sync block is answered to every reader of the namespace,
                so the row does not follow `hidden`. */}
            {(detail.sync.absent_held ?? 0) > 0 && (
              <MetaRow label={RETIREMENT_HELD} tone="warn">
                <div>{absentHeldLine(detail.sync)}</div>
                {detail.sync.last_full_at && (
                  <div>
                    {LAST_FULL_LISTING} <ListTime time={detail.sync.last_full_at} />
                  </div>
                )}
              </MetaRow>
            )}
            {/* A failed turn's error, or why an ok turn stopped early. */}
            {detail.sync.error && (
              <MetaRow label={okTurn ? "Note" : "Error"} tone={okTurn ? undefined : "danger"}>
                {detail.sync.error}
              </MetaRow>
            )}
          </MetaList>
          {heldTotal > 0 && (
            <section>
              <SectionHeading label="Held by a required regression suite" level={3} count={heldTotal} />
              <p className="text-sm text-text-muted">
                These files changed at the source and wait for passing results. The stored revision of each stays
                served.
              </p>
              <ul className="mt-1 max-h-64 overflow-y-auto divide-y divide-border">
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
          )}
          <section>
            <SectionHeading label="Documents" level={3} count={hidden ? undefined : detail.documents.length} />
            {hidden ? (
              <p className="text-sm text-text-muted">
                {worker
                  ? "A worker source's documents are not shown."
                  : detail.owned_by_caller
                    ? `${UNVERIFIED}.`
                    : "The documents are not available to you."}
              </p>
            ) : detail.documents.length === 0 ? (
              <p className="text-sm text-text-muted">No document yet.</p>
            ) : (
              <ul className="mt-1 max-h-64 overflow-y-auto divide-y divide-border">
                {detail.documents.map((d) => (
                  <li key={d.source_uri} className="flex items-center gap-2 py-1.5 text-xs">
                    <span className="min-w-0 flex-1 truncate">{d.title || d.source_uri}</span>
                    <ListTime time={d.ingested_at} quiet />
                  </li>
                ))}
              </ul>
            )}
          </section>
        </div>
      )}
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Close
        </Button>
      </ModalFooter>
    </Modal>
  );
}
