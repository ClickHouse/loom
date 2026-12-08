import { useId, useRef, useState, type FormEvent } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  applyCorrection,
  cancelCorrection,
  type CorrectionDetail as Correction,
  type CorrectionOutcome,
  type CorrectionPlanCitation,
  type CorrectionPlanItem,
  type CorrectionPlanReference,
  type CorrectionReportLine,
} from "../../api/corrections";
import { NameBadge } from "../../components/AgentBadge";
import { DiffView } from "../../components/DiffView";
import { Alert, fieldError, MetaList, MetaRow, Panel, SectionHeading, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { citationReason, FOUND_NOTE } from "../../lib/citationReasons";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { fmtInt, formatValue } from "../../lib/format";
import { useMounted } from "../../lib/hooks";
import { Passage } from "./CuratorDraftReview";

const ACTION: Record<string, string> = { revise: "Revise", add: "Add", procedure: "Revise procedure" };
const READERS: Record<string, string> = { namespace: "Everyone who reads this namespace", user: "One user" };
const VERDICT: Record<string, string> = {
  found: "found",
  not_in_cited_revision: "not in the cited revision",
  unchecked: "not checked",
};
const AFFECTED: Record<string, string> = {
  memory: "Memory",
  shared_definition: "Shared definition",
  procedure: "Procedure",
};
/** Why Accept is unavailable, by the reason code the server gives for it. */
const ACCEPT_REFUSAL: Record<string, string> = {
  signed_out: "Sign-in is off on this server, so nobody can accept.",
  service_account: "A service account cannot accept.",
  role: "Only an admin of this namespace can accept.",
  actor: "You prepared this plan.",
  filer: "This plan rests on your report; another admin must accept it.",
};
/** The sentence for a reason code; for one this build does not know, that the caller cannot. */
const acceptRefusal = (code: string) =>
  Object.hasOwn(ACCEPT_REFUSAL, code) ? ACCEPT_REFUSAL[code] : "You cannot accept this plan.";
/** Why an accept stored an item stale: its target moved; any other code is a citation's. */
const STALE: Record<string, string> = {
  target_changed: "the target changed since the plan was prepared",
  target_not_found: "the procedure is no longer there",
  key_holds_row: "the key now holds a memory",
  not_in_cited_revision: "the quote is not in the cited revision",
};
/** Why a report the plan resolves stays open after an accept. */
const REPORT_OPEN: Record<string, string> = {
  under_test: "the procedure revision is still under test",
  awaits_promotion: "the corrected fact is not promoted yet",
  not_served_revision: "readers are served another revision",
  revision_replaced: "the procedure serves another graph",
  resolve_failed: "resolving failed; accept again to retry",
};
/** The reasons with which an unchecked citation makes an accept store the plan stale. */
const SOURCE_CHANGED = new Set(["superseded", "missing", "too_large"]);
/** The plan states that still take a decision. */
const DECIDABLE = new Set(["awaiting_review", "partly_applied"]);

export const PLAN_STALE_WARNING =
  "A target or a source changed since this plan was prepared. Accepting will mark it stale and publish nothing.";
export const PLAN_CHANGED = "The plan changed since you opened it. Read it again before accepting.";
/** The op's bound on a stored reason. */
const REASON_MAX = 500;

/** A code in words; one this build does not know, as the server sent it. */
const worded = (words: Record<string, string>, code: string) => (Object.hasOwn(words, code) ? words[code] : code);
/** A revision's name: the head of its content hash. */
const short = (sha256: string) => sha256.slice(0, 12);
const counted = (n: number, one: string, many: string) => `${fmtInt(n)} ${n === 1 ? one : many}`;

/** What an accept did with one item. A published row is named by its content hash: its
 *  version is above 2^53, which a parsed JSON number rounds. */
function outcomeWords(outcome: CorrectionOutcome): string {
  if (outcome.state === "applied") {
    if (outcome.under_test) return "Published, under test";
    return outcome.content_sha256 ? `Published ${short(outcome.content_sha256)}` : "Published";
  }
  if (outcome.state === "refused") return `Refused: ${outcome.code ?? ""}`;
  if (outcome.state === "stale") {
    const reason = outcome.reason ?? "";
    return `Stale: ${Object.hasOwn(STALE, reason) ? STALE[reason] : citationReason(reason)}`;
  }
  return outcome.state;
}

/** What an accept did with one report the plan resolves. */
function reportWords(line: CorrectionReportLine): string {
  if (line.state === "resolved")
    return `Report ${line.report_id} resolved on revision ${line.resolution_revision ?? ""}`;
  if (line.state === "dismissed") return `Report ${line.report_id} was dismissed`;
  const why =
    line.reason === "item_refused"
      ? `item ${line.item ?? ""} was not published`
      : worded(REPORT_OPEN, line.reason ?? "");
  return `Report ${line.report_id} stays open: ${why}`;
}

/** Whether an accept would store the plan stale for `item`: its target moved, or a source
 *  it cites changed. A citation that reads `not_in_cited_revision` is left out: one the
 *  plan was stored with reads so on every read and holds no accept back. */
const staleNow = (item: CorrectionPlanItem) =>
  item.target_changed === true ||
  (item.citations ?? []).some((c) => c.verdict === "unchecked" && SOURCE_CHANGED.has(c.reason ?? ""));

export interface CorrectionPlanProps {
  org: string;
  namespace: string;
  correction: Correction;
  /** The plan's state in the list's words, with how many of its changes are published. */
  state: string;
  /** An accept or a rejection ran, or a refusal says the plan is not as shown: the
   *  correction and the list behind it are out of date. */
  onChanged: () => void;
}

/**
 * The change plan of a correction: what each item replaces and what it says instead, the
 * citations it rests on as the server checked them for this reader on this read, and what
 * an accept did. Everything shown is the correction the detail holds.
 *
 * Accept sends the hash of the plan that is shown, so a plan that changed since is refused
 * and not published. The server decides who may accept: the button works only where its
 * `actions` names the call, and stays in view with the reason where they do not. A plan
 * whose target or source changed can still be sent: the server stores it stale and
 * publishes nothing. Every value, passage and reference is drawn as text.
 */
export function CorrectionPlan({ org, namespace, correction, state, onChanged }: CorrectionPlanProps) {
  const [busy, setBusy] = useState(false);
  const [line, setLine] = useState<string | null>(null);
  // A 409 that named no stale plan: the sentence shows unless the plan read again is stale.
  const [changed, setChanged] = useState(false);
  // What the accept sent from here answered, shown until the next one.
  const [answer, setAnswer] = useState<Pick<Correction, "outcomes" | "reports"> | null>(null);
  const [rejecting, setRejecting] = useState(false);
  // Set before the first render that shows `busy`: a second press in the same turn sends nothing.
  const inFlight = useRef(false);
  const mounted = useMounted();

  const planState = correction.plan_state ?? "";
  const decidable = DECIDABLE.has(planState);
  const actions = correction.actions ?? [];
  const items = correction.plan ?? [];
  const outcomes = (answer ?? correction).outcomes ?? [];
  const reports = (answer ?? correction).reports ?? [];
  const published = new Set(outcomes.filter((o) => o.state === "applied").map((o) => o.item));
  // An accept judges only the items it has not published.
  const warned = decidable && items.some((item) => !published.has(item.item) && staleNow(item));

  const accept = async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setLine(null);
    setChanged(false);
    setAnswer(null);
    try {
      const out = await applyCorrection({ org, namespace }, correction.correction_id, correction.plan_sha256 ?? "");
      if (!mounted.current) return;
      setAnswer({ outcomes: out.outcomes ?? [], reports: out.reports ?? [] });
      onChanged();
    } catch (error) {
      if (!mounted.current) return;
      const refusal = error instanceof ApiError ? error : null;
      if (refusal?.status === 409 && refusal.code === "PRECONDITION_FAILED") {
        // The plan is not the one shown: read it again. A stale plan says why by item.
        setChanged(refusal.detail.reason !== "stale");
        onChanged();
      } else if (refusal?.code === "AUTH_INSUFFICIENT" && typeof refusal.detail.item === "string") {
        setLine(`You cannot read a document item ${refusal.detail.item} cites; an admin who can must accept.`);
      } else setLine(errorLine(error));
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <section className="space-y-3">
      <SectionHeading label="Plan" />
      <MetaList>
        <MetaRow label="State">{state}</MetaRow>
        {correction.decided_by && (
          <MetaRow label="Decided by">
            <NameBadge name={correction.decided_by} />
          </MetaRow>
        )}
        <MetaRow label="Hash" mono>
          {short(correction.plan_sha256 ?? "")}
        </MetaRow>
      </MetaList>
      {(outcomes.length > 0 || reports.length > 0) && (
        <div>
          <p className="section-label m-0">What the accept did</p>
          <ul className="m-0 list-none space-y-1 p-0 text-sm">
            {outcomes.map((outcome) => (
              <li key={`item:${outcome.item}`} className="flex flex-wrap items-baseline gap-x-2">
                <span className="min-w-0 break-all font-mono">{outcome.item}</span>
                <span className="min-w-0 break-words">{outcomeWords(outcome)}</span>
              </li>
            ))}
            {reports.map((report) => (
              <li key={`report:${report.report_id}`} className="min-w-0 break-words">
                {reportWords(report)}
              </li>
            ))}
          </ul>
        </div>
      )}
      <ol className="m-0 list-none space-y-3 p-0">
        {items.map((item) => (
          <Item key={item.item} item={item} published={published.has(item.item)} />
        ))}
      </ol>
      {changed && planState !== "stale" && <Alert role="alert" state="warning" text={PLAN_CHANGED} />}
      {line && <Alert role="alert" state="danger" text={line} />}
      {decidable && (
        <div className="space-y-2">
          {warned && <Alert state="warning" text={PLAN_STALE_WARNING} />}
          <div className="flex flex-wrap gap-2">
            <Unavailable
              reason={actions.includes("apply") ? null : acceptRefusal(correction.action_reasons?.apply ?? "")}
            >
              <BusyButton type="primary" htmlType="button" busy={busy} onClick={() => void accept()}>
                Accept and publish
              </BusyButton>
            </Unavailable>
            {actions.includes("cancel") && (
              <Unavailable reason={busy ? "Wait for the accept to finish." : null}>
                <Button type="secondary" htmlType="button" onClick={() => setRejecting(true)}>
                  Reject plan…
                </Button>
              </Unavailable>
            )}
          </div>
        </div>
      )}
      {rejecting && (
        <RejectDialog
          org={org}
          namespace={namespace}
          correctionId={correction.correction_id}
          onClose={() => setRejecting(false)}
          onDone={() => {
            setRejecting(false);
            // What an accept sent before left here is about the plan as it was.
            setLine(null);
            setChanged(false);
            setAnswer(null);
            onChanged();
          }}
        />
      )}
    </section>
  );
}

/** A value as text in a box of its own, under what it is. */
function Content({ label, text }: { label: string; text: string }) {
  return (
    <div>
      <p className="section-label m-0">{label}</p>
      <div className="rounded-sm border border-border bg-surface-2 px-3 py-2 font-mono text-xs whitespace-pre-wrap break-words">
        {text}
      </div>
    </div>
  );
}

/** One item's existing and proposed content: a string as it is, any other value as JSON
 *  with two spaces of indentation, on both sides. */
function Change({ item }: { item: CorrectionPlanItem }) {
  if (item.proposed == null)
    return <p className="m-0 text-text-muted">The proposed content was removed by a redaction.</p>;
  const proposed = formatValue(item.proposed);
  if (item.action === "add") return <Content label="New" text={proposed} />;
  if (!item.existing)
    return (
      <>
        <p className="m-0 text-warn">You cannot read the current content.</p>
        <Content label="Proposed" text={proposed} />
      </>
    );
  const existing = item.action === "procedure" ? item.existing.graph : item.existing.value;
  return <DiffView prev={formatValue(existing)} next={proposed} prevLabel="Current" nextLabel="Proposed" />;
}

/** A citation of a document this reader is told of: where it points and how it reads now. */
function Citation({ citation }: { citation: CorrectionPlanCitation }) {
  const why = citation.reason ? citationReason(citation.reason) : worded(VERDICT, citation.verdict);
  return (
    <li className="space-y-1">
      <div className="flex flex-wrap items-baseline gap-x-2">
        <span className="min-w-0 break-all font-mono">{citation.key}</span>
        {(citation.version ?? 0) > 0 && (
          <span className="tabular text-text-muted">{`revision ${citation.version}`}</span>
        )}
        {citation.verdict !== "found" && <span className="text-warn">{why}</span>}
      </div>
      {citation.verdict === "found" && <Passage passage={citation.passage ?? ""} spans={citation.quote_spans ?? []} />}
    </li>
  );
}

function References({ label, references }: { label: string; references: CorrectionPlanReference[] }) {
  if (references.length === 0) return null;
  return (
    <div>
      <p className="section-label m-0">{label}</p>
      <ul className="m-0 list-none space-y-1 p-0">
        {references.map((reference, i) => (
          <li key={`${i}:${reference.ref}`}>
            {reference.ref ? (
              <span className="min-w-0 break-all font-mono">{reference.ref}</span>
            ) : (
              <span className="text-text-muted">{`A ${reference.kind} that is not shown to you`}</span>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

function Item({ item, published }: { item: CorrectionPlanItem; published: boolean }) {
  const citations = item.citations ?? [];
  // A document this reader cannot read arrives unnamed: it is counted, never drawn.
  const named = citations.filter((c) => c.key);
  const unnamed = citations.length - named.length;
  const verdicts = Object.entries(item.verdict_counts ?? {});
  const reasons = Object.entries(item.reason_counts ?? {}).filter(([, n]) => n > 0);
  return (
    <li data-plan-item="">
      <Panel padding="sm" bodyClassName="space-y-2 text-sm">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <span className="min-w-0 break-all font-mono">{item.item}</span>
          <span>{worded(ACTION, item.action)}</span>
          <span className="text-text-muted">{worded(READERS, item.readers)}</span>
          {/* A row this plan published is at another revision than the plan was written on. */}
          {item.target_changed === true && !published && (
            <Badge text="Changed since the plan" state="warning" size="sm" />
          )}
        </div>
        <Change item={item} />
        {citations.length === 0 ? (
          <p className="m-0 text-text-muted">No citations</p>
        ) : (
          <div className="space-y-1">
            <p className="section-label m-0">Citations</p>
            <ul className="m-0 list-none space-y-2 p-0">
              {named.map((citation, i) => (
                <Citation key={`${i}:${citation.key}`} citation={citation} />
              ))}
              {unnamed > 0 && (
                <li className="text-text-muted">{`${counted(unnamed, "citation", "citations")} you cannot read`}</li>
              )}
            </ul>
            <p className="m-0 tabular">
              {verdicts.map(([verdict, n]) => `${fmtInt(n)} ${worded(VERDICT, verdict)}`).join(", ")}
              {reasons.length > 0 &&
                `: ${reasons.map(([code, n]) => `${citationReason(code)} (${fmtInt(n)})`).join(", ")}`}
            </p>
            <p className="m-0 text-xs text-text-muted">{FOUND_NOTE}</p>
          </div>
        )}
        <References label="Conflicts with" references={item.conflicting ?? []} />
        <References label="Supported by" references={item.supports ?? []} />
        {(item.resolves ?? []).length > 0 && (
          <div>
            <p className="section-label m-0">Resolves</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {(item.resolves ?? []).map((report) => (
                <li key={report} className="min-w-0 break-all font-mono">
                  {report}
                </li>
              ))}
            </ul>
          </div>
        )}
        {(item.affects ?? []).length > 0 && (
          <div>
            <p className="section-label m-0">Changes</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {(item.affects ?? []).map((affected, i) => (
                <li key={`${i}:${affected.kind}`} className="flex flex-wrap items-baseline gap-x-2">
                  <span>{worded(AFFECTED, affected.kind ?? "memory")}</span>
                  <span className="min-w-0 break-all font-mono">{affected.memory_key}</span>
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
 * Reject a plan that awaits review or is published in part, with a reason. One write runs
 * at a time, and nothing is sent again without a press. A refusal is one alert in the
 * dialog, in the server's words, and the dialog stays open with what was typed.
 */
function RejectDialog({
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
    try {
      await cancelCorrection({ org, namespace }, correctionId, typed);
      if (mounted.current) onDone();
    } catch (error) {
      if (mounted.current) setLine(errorLine(error));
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
      title="Reject this plan"
      description="Nothing more of the plan is published, and what it published stays. The reason is stored on the correction."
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
          <Unavailable reason={busy ? "Wait for the rejection to finish." : null}>
            <Button type="secondary" htmlType="button" onClick={onClose}>
              Keep the plan
            </Button>
          </Unavailable>
          <BusyButton type="danger" htmlType="submit" busy={busy}>
            Reject plan
          </BusyButton>
        </ModalFooter>
      </form>
    </Modal>
  );
}
