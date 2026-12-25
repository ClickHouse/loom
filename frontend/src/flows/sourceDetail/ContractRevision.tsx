import { lazy, Suspense, useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { Identity } from "../../api";
import type { ContractView } from "../../api/catalog";
import { assignSource } from "../../api/knowledgeSources";
import { CopyButton } from "../../components/CopyButton";
import { MetaList, MetaRow, SectionHeading, Unavailable } from "../../components/ui";
import { humanizeError } from "../../lib/errorWords";
import { listTimeTitle } from "../../lib/format";
import { useMounted } from "../../lib/hooks";
import { heldAssignment, type KnowledgeSourceDetail } from "../../lib/knowledgeSources";
import { linkPatternLine, qualificationLine, revisionRefusalLine } from "../../lib/sourceContract";
import { type Refusal, type Wait, WaitControls, WordsTable } from "./ContractParts";

const WorkerProfilesDialog = lazy(() =>
  import("../WorkerProfilesDialog").then((m) => ({ default: m.WorkerProfilesDialog })),
);

type Scope = Pick<Identity, "org" | "namespace">;

export const NO_REVISION =
  "No revision is waiting. Mount the new spec version beside this one, then qualify it from Worker profiles.";
export const KEEPS_SYNCING = "This source keeps syncing with the spec approved before until you approve this one.";
export const APPROVABLE = "Approvable: Qualify passed under this digest.";
export const NOT_HELD =
  "Only the account that assigned this source (a person or a worker token) can approve a revision: it sends the assignment again with this digest (loom knowledge source assign --profile-digest <digest>).";
const CHECKING = "Checking the new spec against this source…";

/** The digest as a person reads it: its first 12 hex digits. Every request sends it whole. */
const short = (digest: string) => digest.slice(0, 12);

/** The revision of an assigned source's spec that waits for approval: its digest, words,
 *  link pattern check and report, whether it can be approved, its Qualify and Approve, and
 *  Worker profiles…, where a mounted profile with another digest is qualified as a revision.
 *  Approve sends the assignment the server answered with only `profile_digest` changed,
 *  the request the Edit assignment dialog would send. */
export function Revision({
  scope,
  name,
  detail,
  contract,
  wait,
  busy,
  refusal,
  onQualify,
  onFollow,
  onReadAgain,
  onSaid,
  onChanged,
  onReread,
}: {
  scope: Scope;
  name: string;
  detail: KnowledgeSourceDetail;
  contract: ContractView;
  /** The section's wait for a revision's report, if one runs. */
  wait: Wait | null;
  busy: boolean;
  refusal: Refusal | null;
  onQualify: (digest: string) => void;
  /** Wait for the report of a revision whose request Worker profiles recorded. */
  onFollow: (digest: string) => void;
  onReadAgain: (digest: string) => void;
  onSaid: (line: string) => void;
  onChanged: () => void;
  onReread: () => void;
}) {
  const id = useId();
  const mounted = useMounted();
  const [profilesOpen, setProfilesOpen] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [approving, setApproving] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const rev = contract.revision;
  const held = heldAssignment(detail);
  // A wait for a revision the details do not show yet (its request was just recorded).
  const unshown = wait && wait.digest !== rev?.spec_digest ? wait : null;

  const approve = async () => {
    if (!rev || !held) return;
    setApproving(true);
    setFailure(null);
    try {
      await assignSource(scope, { ...held, profile_digest: rev.spec_digest });
    } catch (e) {
      if (!mounted.current) return;
      setApproving(false);
      setConfirming(false);
      setFailure(humanizeError(e));
      // The refusal's line then matches what the server holds.
      onReread();
      return;
    }
    if (!mounted.current) return;
    setApproving(false);
    setConfirming(false);
    onSaid(`Approved revision ${short(rev.spec_digest)}; the source syncs under it from its next claim.`);
    onChanged();
  };

  const reason = !rev ? null : !rev.approvable ? revisionRefusalLine(rev.refusal) : held ? null : NOT_HELD;
  return (
    <section aria-labelledby={id} className="space-y-2 text-xs">
      <SectionHeading label="Revision" level={4} id={id} />
      {rev ? (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <span>
              Revision <code className="font-mono">{short(rev.spec_digest)}</code>, requested{" "}
              {listTimeTitle(rev.requested_at)}
            </span>
            <CopyButton text={rev.spec_digest} label="Copy digest" ariaLabel="Copy the revision's whole digest" />
          </div>
          <p className="m-0 text-text-muted">{KEEPS_SYNCING}</p>
          <WordsTable caption="The revision's capability words" words={rev.words} />
          {rev.link_pattern && (
            <MetaList>
              <MetaRow label="Link pattern">
                <code className="font-mono">{rev.link_pattern.pattern}</code> {linkPatternLine(rev.link_pattern)}
              </MetaRow>
            </MetaList>
          )}
          <p className="m-0">{qualificationLine(rev.qualification)}</p>
          <p className="m-0">{rev.approvable ? APPROVABLE : revisionRefusalLine(rev.refusal)}</p>
          <WaitControls
            button={{ label: "Qualify the revision", onPress: () => onQualify(rev.spec_digest) }}
            checking={CHECKING}
            wait={wait?.digest === rev.spec_digest ? wait : null}
            busy={busy}
            refusal={refusal?.digest === rev.spec_digest ? refusal : null}
            onReadAgain={() => onReadAgain(rev.spec_digest)}
          />
          <Unavailable reason={reason}>
            <Button
              type="secondary"
              htmlType="button"
              disabled={busy || approving || confirming}
              onClick={() => setConfirming(true)}
            >
              Approve…
            </Button>
          </Unavailable>
          {confirming && (
            <fieldset className="m-0 min-w-0 space-y-2 rounded border border-border p-3">
              <legend className="px-1 font-medium">Approve this revision?</legend>
              <p className="m-0 break-all">
                Digest <code className="font-mono">{rev.spec_digest}</code>
              </p>
              <p className="m-0">The source moves to this spec from its next sync.</p>
              <div className="flex flex-wrap gap-2">
                <Button type="primary" htmlType="button" loading={approving} disabled={approving} onClick={approve}>
                  Approve revision
                </Button>
                <Button type="secondary" htmlType="button" disabled={approving} onClick={() => setConfirming(false)}>
                  Cancel
                </Button>
              </div>
            </fieldset>
          )}
          {failure && <p className="m-0 text-danger">{failure}</p>}
        </>
      ) : (
        <p className="m-0 text-text-muted">{NO_REVISION}</p>
      )}
      {unshown && (
        <WaitControls
          checking={CHECKING}
          wait={unshown}
          busy={busy}
          refusal={null}
          onReadAgain={() => onReadAgain(unshown.digest)}
        />
      )}
      {refusal && refusal.digest !== rev?.spec_digest && (
        <p className={`m-0 ${refusal.notApplied ? "text-warn" : "text-danger"}`}>{refusal.words}</p>
      )}
      <Button type="empty" htmlType="button" disabled={busy} onClick={() => setProfilesOpen(true)}>
        Worker profiles…
      </Button>
      {profilesOpen && (
        <Suspense fallback={null}>
          <WorkerProfilesDialog
            org={scope.org}
            namespace={scope.namespace}
            layer="confirm"
            forSource={{
              name,
              assignedDigest: contract.spec_digest,
              onRequested: (digest) => {
                setProfilesOpen(false);
                onFollow(digest);
                // The request wrote the revision: the details show it while the wait runs.
                onReread();
              },
            }}
            onClose={() => setProfilesOpen(false)}
          />
        </Suspense>
      )}
    </section>
  );
}
