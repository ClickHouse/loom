import { useId, useRef, useState, type FormEvent } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  cancelCorrection,
  getCorrection,
  type CorrectionDetail as Correction,
  type CorrectionInspected,
  type CorrectionReference,
  type CorrectionRow,
  type CorrectionStage,
} from "../../api/corrections";
import { NameBadge } from "../../components/AgentBadge";
import { TableSkeleton } from "../../components/Skeleton";
import {
  Alert,
  fieldError,
  ListTime,
  MetaList,
  MetaRow,
  Panel,
  SectionHeading,
  Unavailable,
} from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListState } from "../../components/ui/ListState";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { CorrectionPlan } from "./CorrectionPlan";

const STATE: Record<string, string> = { open: "Open", closed: "Closed", cancelled: "Cancelled" };
const RESULT: Record<string, string> = {
  no_correction_needed: "No correction needed",
  evidence_unavailable: "Evidence unavailable",
  budget_exhausted: "Budget exhausted",
  awaiting_review: "Plan ready",
};
const PLAN: Record<string, string> = {
  awaiting_review: "Awaiting review",
  partly_applied: "Partly published",
  applied: "Published",
  rejected: "Rejected",
  stale: "Stale",
};
const OUTCOME: Record<string, string> = { completed: "Completed", skipped: "Skipped", failed: "Failed" };
/** A reference the host did not read: the gap, in place of a revision. */
const GAP: Record<string, string> = { unreadable: "Not read: no access", missing: "Not read: missing" };
const EXTERNAL: Record<string, string> = { read: "Read", unavailable: "Unavailable", no_access: "No access" };

/** A code in words; one this build does not know, as the server sent it. */
const worded = (words: Record<string, string>, code: string) => words[code] ?? code;
export const stateWords = (code: string) => worded(STATE, code);
export const resultWords = (code: string) => worded(RESULT, code);

/** A plan's state, followed by how many of its changes are published: wherever one is,
 *  a rejected plan included, and with `counted` also where none is. */
export function planWords(
  row: Pick<CorrectionRow, "plan_state" | "plan_items" | "applied_items">,
  counted = false,
): string {
  const state = worded(PLAN, row.plan_state ?? "");
  const applied = row.applied_items ?? 0;
  return applied > 0 || counted ? `${state}, ${fmtInt(applied)} of ${fmtInt(row.plan_items ?? 0)} published` : state;
}

/** A sum in US dollars; a dash for none. */
export const usd = (sum: number | undefined) => (sum && sum > 0 ? `$${sum.toFixed(4)}` : "—");

/** Whole hours or minutes where the seconds make them, else the seconds. */
function span(seconds: number): string {
  const [n, unit] =
    seconds % 3600 === 0
      ? [seconds / 3600, "hour"]
      : seconds % 60 === 0
        ? [seconds / 60, "minute"]
        : [seconds, "second"];
  return `${fmtInt(n)} ${unit}${n === 1 ? "" : "s"}`;
}

const NOT_AVAILABLE = "This correction is not available: it does not exist, or you cannot read it.";
/** What the list and an open correction say on a server that does not serve corrections. */
export const CORRECTIONS_ABSENT = "Corrections are not available on this deployment yet.";
/** Why Cancel is unavailable, by the reason code the server gives for it. */
const cancelRefusal = (code: string | undefined) =>
  code === "state" ? "This correction is already final." : "Only its opener or an admin of this namespace can cancel.";
/** The op's bound on a stored reason. */
const REASON_MAX = 500;

type Read =
  | { at: "loading" }
  | { at: "read"; correction: Correction }
  | { at: "missing" }
  | { at: "absent" }
  | { at: "failed"; error: unknown };

export interface CorrectionDetailProps {
  org: string;
  namespace: string;
  correctionId: string;
  onBack: () => void;
  /** A cancel or a decision on its plan changed the correction: the list behind this one
   *  is out of date. */
  onChanged: () => void;
}

/**
 * One correction, in place of the list: its state, its inputs and limits, and each stage
 * the host recorded, in the stored order, with what it inspected, what it read outside
 * Loom and what it cost. A correction with a plan shows it under the stages
 * (`CorrectionPlan`), where it is accepted or rejected.
 *
 * The server decides what the caller reads: a correction that does not exist and one the
 * caller may not read are one sentence. Cancel is offered on an open correction where the
 * server's `actions` names it; where they do not, it stays in view with the reason. Every
 * string the server sends is drawn as text: an address is never a link. It reads when it
 * opens, on Retry, after a cancel and after a decision on its plan.
 */
export function CorrectionDetail({ org, namespace, correctionId, onBack, onChanged }: CorrectionDetailProps) {
  const [read, setRead] = useState<Read>({ at: "loading" });
  const [reload, setReload] = useState(0);
  const [cancelling, setCancelling] = useState(false);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await getCorrection({ org, namespace }, correctionId, { signal });
        if (!live()) return;
        setRead(answer.found && answer.correction ? { at: "read", correction: answer.correction } : { at: "missing" });
      } catch (error) {
        if (!live()) return;
        // An id the server does not take as one names no correction: a Retry cannot find it.
        const refusedId = error instanceof ApiError && error.status === 422;
        // A server that does not serve the read: a Retry cannot reach it either.
        if (isOpAbsent(error)) setRead({ at: "absent" });
        else setRead(refusedId ? { at: "missing" } : { at: "failed", error });
      }
    },
    [org, namespace, correctionId, reload],
  );

  const held = read.at === "read" ? read.correction : null;
  return (
    <div className="space-y-4">
      <Link component="button" type="button" size="sm" onClick={onBack}>
        <Icon name="arrow-left" size="sm" aria-hidden="true" />
        Back to corrections
      </Link>
      {read.at === "loading" && <TableSkeleton label="Loading correction" />}
      {read.at === "missing" && <p className="m-0 text-sm text-text-muted">{NOT_AVAILABLE}</p>}
      {read.at === "absent" && <p className="m-0 text-sm text-text-muted">{CORRECTIONS_ABSENT}</p>}
      {read.at === "failed" && (
        <ListState
          kind="error"
          things="the correction"
          error={read.error}
          onRetry={() => {
            setRead({ at: "loading" });
            setReload((n) => n + 1);
          }}
        />
      )}
      {held && (
        <>
          <Facts correction={held} onCancel={() => setCancelling(true)} />
          <section>
            <SectionHeading label="Inputs" />
            <ul className="m-0 list-none space-y-1 p-0 text-sm">
              {(held.inputs ?? []).map((input, i) => (
                <li key={`${i}:${input.ref}`} className="flex flex-wrap items-baseline gap-x-2">
                  <Reference reference={input} />
                </li>
              ))}
            </ul>
          </section>
          <section>
            <SectionHeading label="Limits" />
            <MetaList>
              <MetaRow label="Stages">{fmtInt(held.limits.max_stages)}</MetaRow>
              <MetaRow label="References">{fmtInt(held.limits.max_refs)}</MetaRow>
              <MetaRow label="Spend">${held.limits.max_usd}</MetaRow>
              <MetaRow label="Idle">{span(held.limits.max_idle_s)}</MetaRow>
            </MetaList>
          </section>
          <section>
            <SectionHeading label="Stages" />
            {(held.stages ?? []).length === 0 ? (
              <p className="m-0 text-sm text-text-muted">No stage recorded</p>
            ) : (
              <ol className="m-0 list-none space-y-3 p-0">
                {(held.stages ?? []).map((stage) => (
                  <Stage key={stage.stage} stage={stage} />
                ))}
              </ol>
            )}
          </section>
          {held.plan_state && (
            <CorrectionPlan
              // Another correction starts with no answer of the one before.
              key={held.correction_id}
              org={org}
              namespace={namespace}
              correction={held}
              state={planWords(held, true)}
              onChanged={() => {
                setReload((n) => n + 1);
                onChanged();
              }}
            />
          )}
          {cancelling && (
            <CancelDialog
              org={org}
              namespace={namespace}
              correctionId={correctionId}
              onClose={() => setCancelling(false)}
              onDone={() => {
                setCancelling(false);
                setReload((n) => n + 1);
                onChanged();
              }}
            />
          )}
        </>
      )}
    </div>
  );
}

function Facts({ correction, onCancel }: { correction: Correction; onCancel: () => void }) {
  const offered = (correction.actions ?? []).includes("cancel");
  // Offered on an open correction only: on a closed one the same call rejects its plan.
  const cancellable = correction.state === "open" || !offered;
  return (
    <section className="space-y-3">
      <SectionHeading label="Correction" level={2} />
      <MetaList>
        <MetaRow label="Id" mono>
          {correction.correction_id}
        </MetaRow>
        <MetaRow label="State">{stateWords(correction.state)}</MetaRow>
        {correction.result && <MetaRow label="Result">{resultWords(correction.result)}</MetaRow>}
        <MetaRow label="Opened by">
          <NameBadge name={correction.opened_by} />
        </MetaRow>
        <MetaRow label="Attempt">{fmtInt(correction.attempt)}</MetaRow>
        <MetaRow label="Opened">
          <ListTime time={correction.opened_at} />
        </MetaRow>
        <MetaRow label="Changed">
          <ListTime time={correction.updated_at} />
        </MetaRow>
        <MetaRow label="Cost">{usd(correction.cost_usd)}</MetaRow>
      </MetaList>
      {correction.interrupted && (
        <Alert
          state="warning"
          text={`Interrupted: no write for longer than its idle limit of ${span(correction.limits.max_idle_s)}.`}
        />
      )}
      {cancellable && (
        <Unavailable reason={offered ? null : cancelRefusal(correction.action_reasons?.cancel)}>
          <Button type="secondary" htmlType="button" onClick={onCancel}>
            Cancel correction…
          </Button>
        </Unavailable>
      )}
    </section>
  );
}

/** A reference as it was given, or its kind alone for a record the caller cannot read
 *  now, with the revision that was read. */
function Reference({ reference }: { reference: CorrectionReference }) {
  const revision = reference.revision_text ?? "0";
  return (
    <>
      {reference.ref ? (
        <span className="min-w-0 break-all font-mono">{reference.ref}</span>
      ) : (
        <span className="text-text-muted">{`A ${reference.kind} that is not shown to you`}</span>
      )}
      {revision !== "0" && <span className="tabular text-text-muted">{`revision ${revision}`}</span>}
    </>
  );
}

function Inspected({ reference }: { reference: CorrectionInspected }) {
  const gap = GAP[reference.state];
  return (
    <li className="flex flex-wrap items-baseline gap-x-2">
      {/* A gap keeps no revision: the reference alone, then why it was not read. */}
      <Reference reference={gap ? { ...reference, revision_text: "0" } : reference} />
      {gap ? (
        <span className="text-warn">{gap}</span>
      ) : reference.changed_since === true ? (
        <Badge text="Changed since" state="warning" size="sm" />
      ) : reference.changed_since === false ? null : (
        <span className="text-text-muted">Changed since: not known</span>
      )}
    </li>
  );
}

function Stage({ stage }: { stage: CorrectionStage }) {
  const { cost } = stage;
  const tokens =
    (cost.input_tokens ?? 0) > 0 || (cost.output_tokens ?? 0) > 0
      ? `${fmtInt(cost.input_tokens ?? 0)} input and ${fmtInt(cost.output_tokens ?? 0)} output tokens`
      : "";
  const inspected = stage.inspected ?? [];
  const external = stage.external ?? [];
  const outputs = stage.outputs ?? [];
  return (
    <li data-stage="">
      <Panel padding="sm" bodyClassName="space-y-2 text-sm">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <span className="min-w-0 break-all font-mono">{stage.stage}</span>
          <span>{worded(OUTCOME, stage.outcome)}</span>
          <span className="tabular text-text-muted">
            {[usd(cost.usd), tokens, cost.model, cost.source].filter(Boolean).join(", ")}
          </span>
        </div>
        {stage.reason && <p className="m-0 whitespace-pre-wrap break-words">{stage.reason}</p>}
        {inspected.length > 0 && (
          <div>
            <p className="section-label m-0">Inspected</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {inspected.map((reference, i) => (
                <Inspected key={`${i}:${reference.ref}`} reference={reference} />
              ))}
            </ul>
          </div>
        )}
        {external.length > 0 && (
          <div>
            <p className="section-label m-0">External sources</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {external.map((source, i) => (
                <li key={`${i}:${source.label}`} className="flex flex-wrap items-baseline gap-x-2">
                  <span className="min-w-0 break-words">{source.label}</span>
                  {/* Text, never a link: the server did not read the address. */}
                  {source.address && (
                    <span className="min-w-0 break-all font-mono text-text-muted">{source.address}</span>
                  )}
                  <span className="text-text-muted">{`${worded(EXTERNAL, source.state)}, not verified`}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
        {outputs.length > 0 && (
          <div>
            <p className="section-label m-0">Outputs</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {outputs.map((output, i) => (
                <li key={`${i}:${output}`} className="min-w-0 break-all font-mono">
                  {output}
                </li>
              ))}
            </ul>
          </div>
        )}
      </Panel>
    </li>
  );
}

/**
 * End an open correction with a reason. The correction is read again before the write, and
 * one that is no longer open gets no call: the dialog closes on the correction as it is.
 * One write runs at a time, and nothing is sent again without a press. A refusal is one
 * alert in the dialog, in the server's words, and the dialog stays open with what was typed.
 */
function CancelDialog({
  org,
  namespace,
  correctionId,
  onClose,
  onDone,
}: {
  org: string;
  namespace: string;
  correctionId: string;
  onClose: () => void;
  onDone: () => void;
}) {
  const [reason, setReason] = useState("");
  // The field error shows from the first press on.
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [line, setLine] = useState<string | null>(null);
  // Set before the first render that shows `busy`: a second press in the same turn sends nothing.
  const inFlight = useRef(false);
  const mounted = useMounted();
  const id = useId();
  const typed = reason.trim();

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (inFlight.current) return;
    if (!typed) {
      setChecked(true);
      document.getElementById(`${id}reason`)?.focus();
      return;
    }
    inFlight.current = true;
    setBusy(true);
    setLine(null);
    let sent = false;
    try {
      // The server judges the correction as it is now, and on one that closed with a plan
      // the same call rejects that plan: nothing is sent unless it is still open.
      const now = await getCorrection({ org, namespace }, correctionId);
      if (now.found && now.correction?.state === "open") {
        sent = true;
        await cancelCorrection({ org, namespace }, correctionId, typed);
      }
      // Either way the detail and the list behind it read again.
      if (mounted.current) onDone();
    } catch (error) {
      // A failure of the read before the write left nothing behind.
      if (mounted.current) setLine(errorLine(error, { read: !sent }));
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      // Escape, Close and a press beside the dialog do nothing while the write runs.
      onOpenChange={(open) => !open && !busy && onClose()}
      title="Cancel this correction"
      description="The correction ends as cancelled, with the reason stored on it. Opening the same inputs again starts a new attempt."
      className="w-full max-w-[520px]"
    >
      <form noValidate className="space-y-4" onSubmit={(e) => void submit(e)}>
        <TextAreaField
          id={`${id}reason`}
          label="Reason"
          value={reason}
          onChange={setReason}
          readOnly={busy}
          maxLength={REASON_MAX}
          rows={3}
          {...fieldError(`${id}error`, checked && !typed ? "Enter a reason." : null)}
        />
        {line && <Alert role="alert" state="danger" text={line} />}
        <ModalFooter>
          <Unavailable reason={busy ? "Wait for the cancel to finish." : null}>
            <Button type="secondary" htmlType="button" onClick={onClose}>
              Keep it open
            </Button>
          </Unavailable>
          <BusyButton type="danger" htmlType="submit" busy={busy}>
            Cancel correction
          </BusyButton>
        </ModalFooter>
      </form>
    </Modal>
  );
}
