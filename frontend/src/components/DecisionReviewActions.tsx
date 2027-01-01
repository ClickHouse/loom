import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { DecisionCheckFlag, DecisionConfirmation, DecisionOrigin, DecisionProposedRevision } from "../api";
import { readDecisionForReview } from "../api/decisions";
import {
  previewCorrection,
  reviewDecision,
  type CorrectedFields,
  type EditVersions,
  type ReviewAction,
  type ReviewedPeople,
  type ReviewResult,
} from "../api/decisionReview";
import { chipLabel, flagGroups } from "../lib/checkFlags";
import { ORIGIN_WORDS, isDiscussion } from "../lib/decisionWords";
import { ApiError } from "../lib/errors";
import { refusalLine } from "../lib/errorWords";
import { drawnFromLine } from "../lib/labelWords";
import { navigationHref } from "../lib/state";
import { CopyButton } from "./CopyButton";
import { BEING_UPDATED, queueQuery, reviewNotice, waitsInQueue } from "./DecisionTrust";
import { ProposedRevisionView, RevisionChanges } from "./ProposedRevision";
import { toast, toastError, toastErrorLine } from "./Toast";
import { Modal, ModalFooter } from "./ui/Modal";
import { Alert, Unavailable } from "./ui";

function skippedVersion(ignored: unknown): boolean {
  return Array.isArray(ignored) && (ignored.includes("if_version") || ignored.includes("if_record_version"));
}

// A person's review of a decision: Confirm, Edit and confirm…, Mark as wrong…, Withdraw my
// confirmation (Withdraw my mark where their mark stands on an active decision, as a person's
// edit after it leaves it, and Reopen on a decision marked wrong), and Accept… or Decline… of
// a proposed revision. What the caller may do, and why an action is closed to them, is the server's
// (`review_actions`, `review_refusals`, `review_refusal_text`): the dashboard keeps no
// refusal sentence of its own, and Edit and confirm… is offered wherever the read offers
// `correct`, whatever the decision's origin.

const ORDER = ["confirm", "correct", "reject", "withdraw"] as const;
type RowAction = (typeof ORDER)[number];
const LABELS: Record<RowAction, string> = {
  confirm: "Confirm",
  correct: "Edit and confirm…",
  reject: "Mark as wrong…",
  withdraw: "Withdraw my confirmation",
};
const ICONS = { confirm: "check", correct: "pencil", reject: "cross", withdraw: "cross" } as const;
export const CHANGED_LINE =
  "Someone changed this decision since you opened it. Reload it to check the current details.";
// decision.review's 409 reason while the decision's remaining sources state it again.
const REDERIVING = "rederiving";
export const WITHDRAWN = "Confirmation withdrawn.";
// A correction's withdraw keeps the edit, which Edit and confirm… changes again.
export const WITHDRAWN_EDIT_STAYS = "Confirmation withdrawn. Your edit stays; use Edit and confirm… to change it.";
export const WITHDRAW_EDIT_STAYS = "Withdraw my confirmation (your edit stays)";
// The withdraw of the caller's own mark on a decision that is not marked wrong: it reopens nothing.
export const WITHDRAW_MARK = "Withdraw my mark";
export const MARK_WITHDRAWN = "Mark withdrawn.";
export const MARKED_WRONG = "Marked as wrong.";
export const REOPENED = "Decision reopened.";
export const REOPENED_AS_ADMIN = "Decision reopened as namespace admin.";
export const REOPEN = "Reopen";
export const COPY_LINK = "Copy link to this decision";
export const ACCEPTED = "Accepted: the decision now reads as proposed.";
export const DECLINED = "Declined: the decision stays as it is.";
export const ACCEPT_LINE = "Accepting makes this the current decision, confirmed as written.";
export const DECLINE_QUESTION = "Decline this proposed revision? The decision stays as it is.";
export const PERSON_HELP =
  "Use a verified Loom email or an address from a profile you can see to link a person. Loom saves other entries as names.";
export const CONFIRMS_LINE =
  "Saving confirms this version. If the source changes later, you can review the proposed changes before they take effect.";
export const LINKED = "Linked to a person";
export const NOT_LINKED = "Not linked to a person";
const REASON_MAX = 500;
export const RECORD_UNREAD =
  "Couldn't open this version for editing. Reload the decision and check that you still have access to its source.";
// A review's text that the person's recent reads of restricted documents may have drawn on
// (`derived_from_mirror`): the server's sentence names API calls, so it is said here instead.
// A decision of a namespace is shown across it, and one mined from a restricted document to
// the people that document's list admits, whatever the lists of the documents read admit:
// those lists may leave out some of its readers.
export const DRAWN_FROM_ITEMS_LINE =
  "Nothing was saved. This edit may include details from restricted documents you opened recently. Some readers of this decision may lack access. Save the text as a memory with the same restrictions or try again later.";
// The same before Edit and confirm…'s save, when the correction's dry run is refused so.
export const EDIT_DRAWN_FROM_ITEMS_NOTICE =
  "Loom can’t save this edit yet. It may include details from restricted documents that some readers of this decision can’t open. Save the text as a memory with the same restrictions or try again later.";
// The same for a mark's reason, which the mark itself does not need.
export const REASON_DRAWN_FROM_ITEMS_LINE =
  "Nothing was saved. The reason may include details from restricted documents that some readers can’t open. Mark the decision wrong without a reason, save the text as a restricted memory or try again later.";

/** Whether `e` refuses a review's text as drawn from restricted documents. */
const drawnFromItems = (e: unknown): e is ApiError =>
  e instanceof ApiError && e.detail.reason === "derived_from_mirror";
/** "Drawn from: …", the documents such a refusal names (at most `write_label_max_items`,
 *  counted in `items_total`), only to a person every one of their lists admits. */
const refusalDrawnFrom = (e: ApiError) =>
  drawnFromLine(e.detail.items as string[] | undefined, e.detail.items_total as number | undefined);

export interface ReviewFields {
  review_actions?: string[];
  review_refusals?: Record<string, string>;
  review_refusal_text?: Record<string, string>;
  caller_review?: string;
  degraded?: string[];
  confirmation?: DecisionConfirmation;
  source_gone?: boolean;
  check_flags?: DecisionCheckFlag[];
  review_kinds?: string[];
}

/** What Confirm asks first when words of the decision wait to be checked: "Confirming
 *  marks 2 check flags as checked: 18 · number, Russia · name. Check them against the quote
 *  and the recording first."; '' when none waits, and Confirm sends at once. */
export function confirmFlagsLine(flags: DecisionCheckFlag[] | undefined): string {
  const open = flagGroups(flags ?? []).filter((g) => !g.reviewed);
  if (open.length === 0) return "";
  const n = open.length === 1 ? "1 check flag" : `${open.length} check flags`;
  return `Confirming marks ${n} as checked: ${open.map(chipLabel).join(", ")}. Check them against the quote and the recording first.`;
}

/** The link to the decision a person who can edit there opens, in its namespace: while it
 *  waits (`waitsInQueue`), the Review queue's Decisions tab pinned to it (`queueQuery` over
 *  what it waits for), which lists it at every date; otherwise the Memories page with it
 *  open, which reads it in any state. */
export function decisionLink(namespace: string, memoryKey: string, waits: boolean, kinds?: readonly string[]): string {
  const path = waits
    ? navigationHref("admin:review_queue", queueQuery(memoryKey, kinds), namespace)
    : navigationHref("memories", { memory: memoryKey }, namespace);
  return typeof window === "undefined" ? path : new URL(path, window.location.origin).toString();
}

/** The review actions of one decision, from a read that serves them; nothing from a server
 *  a release behind. A read that could not decide them says so in their place. `onReviewed`
 *  reads the decision again after a review, sent or refused. `compact` (a list's row): the
 *  actions the caller may take as buttons, and why the others are closed as one line of the
 *  server's sentences, never a disabled button per action. `revision`, the pending proposed
 *  revision the read serves, shows above the actions with its Accept… and Decline…; a read
 *  that serves no words of the decision (`revisionMasked`) names its changed fields and
 *  offers neither, saying why with the server's sentence. `editFocus` is the field Edit and
 *  confirm… opens on. */
export function DecisionReviewActions({
  org,
  namespace,
  memoryId,
  memoryKey,
  origin,
  status,
  contentSha256,
  fields,
  revision = null,
  revisionMasked = false,
  editFocus,
  onReviewed,
  compact = false,
}: {
  org: string;
  namespace: string;
  memoryId: string;
  memoryKey: string;
  origin: DecisionOrigin;
  status?: string | null;
  contentSha256: string;
  fields: ReviewFields;
  revision?: DecisionProposedRevision | null;
  revisionMasked?: boolean;
  editFocus?: PersonField;
  onReviewed: () => void;
  compact?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [marking, setMarking] = useState(false);
  const [editing, setEditing] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [deciding, setDeciding] = useState<"accept" | "decline" | null>(null);
  if (!fields.review_actions) return null;
  const notice = reviewNotice(fields.degraded);
  if (notice) return <p className="mt-2 mb-0 text-xs text-text-muted">{notice.line}</p>;
  const offered = new Set(fields.review_actions);
  const refusal = (a: string) => (fields.review_refusals?.[a] && fields.review_refusal_text?.[a]) || "";
  const shown = ORDER.filter((a) => offered.has(a) || refusal(a));
  // A participant who may not edit sends the decision to someone who can.
  const writerRequired = (["correct", "reject"] as const).some(
    (a) => fields.review_refusals?.[a] === "writer_required",
  );
  const copyLink = isDiscussion(origin) && writerRequired;
  if (shown.length === 0 && !copyLink && !revision) return null;
  const rejected = status === "rejected";
  const waits = waitsInQueue({
    origin,
    status,
    confirmation: fields.confirmation,
    source_gone: fields.source_gone,
    review_kinds: fields.review_kinds,
  });

  /** Send one review; the answer, or null when it was refused. `quiet` leaves a refusal to
   *  the dialog that sent it, and the read again to its close. */
  const send = async (
    action: ReviewAction,
    opts: { fields?: CorrectedFields; versions?: EditVersions; reason?: string; proposedRevisionId?: string } = {},
    quiet = false,
  ): Promise<ReviewResult | null> => {
    if (busy) return null;
    setBusy(true);
    let answer: ReviewResult | null = null;
    try {
      const hashed = action !== "withdraw" && action !== "decline";
      const { versions, ...review } = opts;
      answer = await reviewDecision({ org, namespace }, memoryId, action, {
        ifMatch: hashed ? contentSha256 : undefined,
        ...review,
        ...versions,
      });
      if (versions && skippedVersion(answer.ignored_args))
        toast(
          "The server skipped the version check. Reload the decision and verify the result before trying again.",
          "info",
        );
      else toastDone(action, answer);
    } catch (e) {
      if (quiet) throw e;
      if (e instanceof ApiError && e.status === 409)
        toast(e.detail.reason === REDERIVING ? BEING_UPDATED : CHANGED_LINE, "info");
      // Only a mark's reason is text sent here: the editor answers its own refusals.
      else if (drawnFromItems(e)) toastErrorLine(REASON_DRAWN_FROM_ITEMS_LINE, e);
      else toastError(`${failedLabel(action, rejected)} failed`, e);
    } finally {
      setBusy(false);
    }
    if (!quiet) onReviewed();
    return answer;
  };
  const toastDone = (action: ReviewAction, r: ReviewResult) => {
    const undo = { action: { label: "Undo", run: () => void send("withdraw") } };
    const participant = r.participant ? " (participant)" : "";
    if (action === "withdraw") {
      if (r.reopened) toast(r.as_admin ? REOPENED_AS_ADMIN : REOPENED, "ok");
      else if (fields.caller_review === "reject") toast(MARK_WITHDRAWN, "ok");
      else toast(fields.caller_review === "correct" ? WITHDRAWN_EDIT_STAYS : WITHDRAWN, "ok");
    } else if (action === "accept") toast(ACCEPTED, "ok");
    else if (action === "decline") toast(DECLINED, "ok");
    else if (action === "reject") toast(MARKED_WRONG, "ok", undo);
    else if (r.actor?.startsWith("process:")) toast("Checked by a process.", "ok");
    // No Undo after an edit: a withdraw takes back the confirmation, never the edit.
    else if (action === "correct") toast(`Edited and confirmed. Shown as confirmed by you${participant}.`, "ok");
    else toast(`Confirmed. Shown as confirmed by you${participant}.`, "ok", undo);
  };

  const label = (action: RowAction) => {
    if (action !== "withdraw") return LABELS[action];
    if (rejected) return REOPEN;
    if (fields.caller_review === "reject") return WITHDRAW_MARK;
    return fields.caller_review === "correct" ? WITHDRAW_EDIT_STAYS : LABELS.withdraw;
  };
  const flagsLine = confirmFlagsLine(fields.check_flags);
  const open = (action: RowAction) => {
    if (action === "reject") setMarking(true);
    else if (action === "correct") setEditing(true);
    else if (action === "confirm" && flagsLine) setConfirming(true);
    else void send(action);
  };

  const button = (action: RowAction) => (
    <Button
      type={action === "confirm" ? "primary" : action === "reject" ? "danger" : "secondary"}
      htmlType="button"
      iconLeft={ICONS[action]}
      disabled={busy}
      onClick={() => open(action)}
    >
      {label(action)}
    </Button>
  );
  // A list's row says each refusal once, in one line.
  const refused = compact ? [...new Set(shown.filter((a) => !offered.has(a)).map(refusal))] : [];
  const revisionBlock = revision && (
    <RevisionActions
      revision={revision}
      masked={revisionMasked}
      offered={offered}
      refusal={(a) => (refused.includes(refusal(a)) ? "" : refusal(a))}
      busy={busy}
      onAccept={() => setDeciding("accept")}
      onDecline={() => setDeciding("decline")}
    />
  );
  const after = (
    <>
      {copyLink && (
        <CopyButton text={() => decisionLink(namespace, memoryKey, waits, fields.review_kinds)} label={COPY_LINK} />
      )}
      {confirming && (
        <Modal open onOpenChange={(v) => !v && setConfirming(false)} title="Confirm" className="max-w-[520px]">
          <p className="m-0 text-sm">{flagsLine}</p>
          <ModalFooter>
            <Button type="secondary" htmlType="button" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
            <Button
              type="primary"
              htmlType="button"
              disabled={busy}
              onClick={async () => {
                if (await send("confirm")) setConfirming(false);
              }}
            >
              Confirm
            </Button>
          </ModalFooter>
        </Modal>
      )}
      {marking && (
        <MarkWrongDialog
          origin={origin}
          busy={busy}
          onClose={() => setMarking(false)}
          onMark={async (reason) => {
            if (await send("reject", { reason })) setMarking(false);
          }}
        />
      )}
      {editing && (
        <EditDialog
          key={JSON.stringify([org, namespace, memoryId, memoryKey, contentSha256])}
          memoryId={memoryId}
          contentSha256={contentSha256}
          org={org}
          namespace={namespace}
          memoryKey={memoryKey}
          busy={busy}
          focusOn={editFocus}
          onClose={(saved) => {
            setEditing(false);
            if (saved) onReviewed();
          }}
          onSave={async (changed, versions) => {
            const r = await send("correct", { fields: changed, versions }, true);
            return r?.stored_people ?? {};
          }}
          onPreview={(changed, versions, signal) =>
            previewCorrection({ org, namespace }, memoryId, contentSha256, versions, changed, signal)
          }
          onRefused={onReviewed}
        />
      )}
      {deciding && revision && (
        <DecideRevisionDialog
          action={deciding}
          revision={revision}
          busy={busy}
          onClose={(sent) => {
            setDeciding(null);
            if (sent) onReviewed();
          }}
          onSend={() => send(deciding, { proposedRevisionId: revision.proposed_revision_id }, true)}
        />
      )}
    </>
  );

  if (compact) {
    return (
      <>
        {revisionBlock}
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {shown
            .filter((a) => offered.has(a))
            .map((action) =>
              action === "confirm" ? (
                <Unavailable key={action} tip={ORIGIN_WORDS[origin].confirmTip}>
                  {button(action)}
                </Unavailable>
              ) : (
                <span key={action}>{button(action)}</span>
              ),
            )}
          {refused.length > 0 && <p className="m-0 text-xs text-text-muted">{refused.join(" ")}</p>}
          {after}
        </div>
      </>
    );
  }

  return (
    <>
      {revisionBlock}
      <div className="mt-2 flex flex-wrap items-center gap-2">
        {shown.map((action) => (
          // A refused action's tooltip is the served sentence alone: what a confirm means is
          // for someone who can make one.
          <Unavailable
            key={action}
            reason={offered.has(action) ? null : refusal(action)}
            tip={action === "confirm" && offered.has(action) ? ORIGIN_WORDS[origin].confirmTip : undefined}
          >
            {button(action)}
          </Unavailable>
        ))}
        {after}
      </div>
    </>
  );
}

function failedLabel(action: ReviewAction, rejected: boolean): string {
  if (action === "withdraw") return rejected ? "Reopen" : "Withdraw";
  if (action === "correct") return "Edit";
  if (action === "reject") return "Mark as wrong";
  return "Confirm";
}

/** The pending revision with Accept… and Decline…, each offered as the read says: a stale
 *  revision's Accept… shows closed with the server's sentence. A masked one (its words are
 *  not served here) offers neither: the server's sentence for `accept` says to open the
 *  decision, whose read serves the words. Neither shows unless the read offers or refuses it
 *  with a sentence. */
function RevisionActions({
  revision,
  masked,
  offered,
  refusal,
  busy,
  onAccept,
  onDecline,
}: {
  revision: DecisionProposedRevision;
  masked: boolean;
  offered: ReadonlySet<string>;
  refusal: (action: string) => string;
  busy: boolean;
  onAccept: () => void;
  onDecline: () => void;
}) {
  const accept = offered.has("accept") || !!refusal("accept");
  const decline = offered.has("decline") || !!refusal("decline");
  return (
    <div>
      <ProposedRevisionView revision={revision} masked={masked} />
      {masked ? (
        refusal("accept") && <p className="m-0 mt-2 text-xs text-text-muted">{refusal("accept")}</p>
      ) : (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {accept && (
            <Unavailable reason={offered.has("accept") ? null : refusal("accept")}>
              <Button type="primary" htmlType="button" iconLeft="check" disabled={busy} onClick={onAccept}>
                Accept…
              </Button>
            </Unavailable>
          )}
          {decline && (
            <Unavailable reason={offered.has("decline") ? null : refusal("decline")}>
              <Button type="secondary" htmlType="button" iconLeft="cross" disabled={busy} onClick={onDecline}>
                Decline…
              </Button>
            </Unavailable>
          )}
        </div>
      )}
    </div>
  );
}

/** Accept…'s dialog (the changes and what accepting does) or Decline…'s question. A refusal
 *  shows here in the server's words, `ROLLOUT_LINE` for a fleet mid-upgrade (`refusalLine`),
 *  and nothing is sent again on its own. */
function DecideRevisionDialog({
  action,
  revision,
  busy,
  onClose,
  onSend,
}: {
  action: "accept" | "decline";
  revision: DecisionProposedRevision;
  busy: boolean;
  onClose: (sent: boolean) => void;
  onSend: () => Promise<ReviewResult | null>;
}) {
  const [refused, setRefused] = useState("");
  const [tried, setTried] = useState(false);
  const accept = action === "accept";
  const run = async () => {
    setRefused("");
    setTried(true);
    try {
      if (await onSend()) onClose(true);
    } catch (e) {
      setRefused(refusalLine(e));
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose(tried)}
      title={accept ? "Accept the proposed revision" : "Decline the proposed revision"}
      className="max-w-[600px]"
    >
      <div className="space-y-3 text-sm">
        {refused && <Alert role="alert" state="danger" text={refused} />}
        {accept ? (
          <>
            <RevisionChanges revision={revision} masked={false} />
            <p className="m-0">{ACCEPT_LINE}</p>
          </>
        ) : (
          <p className="m-0">{DECLINE_QUESTION}</p>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={() => onClose(tried)}>
          Cancel
        </Button>
        <Button type={accept ? "primary" : "danger"} htmlType="button" disabled={busy} onClick={() => void run()}>
          {accept ? "Accept" : "Decline"}
        </Button>
      </ModalFooter>
    </Modal>
  );
}

/** The Mark as wrong dialog: what a mark does for a decision from `origin`, and an optional
 *  reason kept on the review record. */
function MarkWrongDialog({
  origin,
  busy,
  onClose,
  onMark,
}: {
  origin: DecisionOrigin;
  busy: boolean;
  onClose: () => void;
  onMark: (reason: string) => Promise<void>;
}) {
  const [reason, setReason] = useState("");
  return (
    <Modal open onOpenChange={(v) => !v && onClose()} title="Mark as wrong" className="max-w-[520px]">
      <div className="space-y-3 text-sm">
        <p className="m-0">{ORIGIN_WORDS[origin].markWrong}</p>
        <TextAreaField
          id="decision-mark-wrong-reason"
          label="Reason (optional, shown to writers of this namespace)"
          value={reason}
          onChange={setReason}
          rows={3}
          maxLength={REASON_MAX}
          disabled={busy}
        />
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Cancel
        </Button>
        <Button type="danger" htmlType="button" disabled={busy} onClick={() => void onMark(reason.trim())}>
          Mark as wrong
        </Button>
      </ModalFooter>
    </Modal>
  );
}

interface Draft {
  outcome: string;
  reasoning: string;
  alternatives: string;
  owner: string;
  due: string;
  decision_maker: string;
}

/** The people fields of the editor, in the order it shows them. */
const PEOPLE = [
  ["decision_maker", "Decision maker"],
  ["owner", "Owner"],
  ["due", "Due"],
] as const;
type PeopleField = (typeof PEOPLE)[number][0];

/** The fields of `draft` that differ from `was`, trimmed; alternatives one per line. A
 *  people field emptied is sent as '', which clears it. */
export function changedFields(was: Draft, draft: Draft): CorrectedFields {
  const out: CorrectedFields = {};
  const outcome = draft.outcome.trim();
  const reasoning = draft.reasoning.trim();
  if (outcome && outcome !== was.outcome.trim()) out.outcome = outcome;
  if (reasoning && reasoning !== was.reasoning.trim()) out.reasoning = reasoning;
  const lines = (t: string) =>
    t
      .split("\n")
      .map((l) => l.trim())
      .filter(Boolean);
  const alternatives = lines(draft.alternatives);
  if (alternatives.join("\n") !== lines(was.alternatives).join("\n")) out.alternatives = alternatives;
  for (const [name] of PEOPLE) {
    const value = draft[name].trim();
    if (value !== was[name].trim()) out[name] = value;
  }
  return out;
}

/** A people field that names a person. */
type PersonField = Exclude<PeopleField, "due">;

/** What a saved person field says of its link: "Linked to a person", or "Not linked to a
 *  person" for one the answer names in `unlinked`; '' for a field cleared. */
export function linkedWords(people: ReviewedPeople, name: PersonField): string {
  if (!people[name]) return "";
  return people.unlinked?.includes(name) ? NOT_LINKED : LINKED;
}

/** Edit and confirm…: the decision's outcome, reasoning, alternatives and people fields as
 *  its record holds them, read when the editor opens; Save and confirm sends only the fields
 *  changed. The category and scenario stay: a new key is a new decision. After a save that
 *  sent a person, each one sent says whether it was linked, and the editor closes on Done;
 *  `onClose(saved)` reads the decision again once something was saved. The first change
 *  sends the correction's dry run (`onPreview`) once, never at open, on a later change or on
 *  a save, since whether the text may be stored depends on what the person read, not on the
 *  text: a dry run refused as drawn from restricted documents says so until a save succeeds,
 *  and a skipped check or a stale version blocks a later save until the decision is reloaded. */
function EditDialog({
  org,
  namespace,
  memoryId,
  contentSha256,
  memoryKey,
  busy,
  focusOn,
  onClose,
  onSave,
  onPreview,
  onRefused,
}: {
  org: string;
  namespace: string;
  memoryId: string;
  contentSha256: string;
  memoryKey: string;
  busy: boolean;
  focusOn?: PersonField;
  onClose: (saved: boolean) => void;
  onSave: (changed: CorrectedFields, versions: EditVersions) => Promise<ReviewedPeople>;
  onPreview: (changed: CorrectedFields, versions: EditVersions, signal: AbortSignal) => Promise<ReviewResult>;
  onRefused: () => void;
}) {
  const id = useId();
  const [was, setWas] = useState<(Draft & { versions: EditVersions }) | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Set once the dry run is sent; aborted when the editor closes or a save succeeds.
  const preview = useRef<AbortController | null>(null);
  // The dry run refused the text as drawn from restricted documents.
  const [notice, setNotice] = useState(false);
  const [blocked, setBlocked] = useState<string | null>(null);
  // "Drawn from: …", the documents a refusal names, only to a person every list admits.
  const [drawnFrom, setDrawnFrom] = useState<string | null>(null);
  // The people the save stored, for the person fields it sent; null until a save.
  const [saved, setSaved] = useState<{ people: ReviewedPeople; sent: PersonField[] } | null>(null);
  useEffect(() => {
    let live = true;
    const unread = () => live && setError(RECORD_UNREAD);
    readDecisionForReview({ org, namespace, memoryId, memoryKey, contentSha256 }).then((d) => {
      if (!live) return;
      if (!d) return unread();
      const read = {
        outcome: d.outcome,
        reasoning: d.reasoning,
        alternatives: (d.alternatives ?? []).join("\n"),
        owner: d.owner ?? "",
        due: d.due ?? "",
        decision_maker: d.decision_maker ?? "",
      };
      setWas({ ...read, versions: { ifVersion: d.version_text, ifRecordVersion: d.review_record_version } });
      setDraft(read);
    }, unread);
    return () => {
      live = false;
    };
  }, [org, namespace, memoryId, memoryKey, contentSha256]);
  const loaded = draft !== null;
  useEffect(() => {
    if (loaded && focusOn) document.getElementById(`${id}${focusOn}`)?.focus();
  }, [loaded, focusOn, id]);
  useEffect(() => () => preview.current?.abort(), []);
  const changed = was && draft ? changedFields(was, draft) : {};
  const nothing = Object.keys(changed).length === 0;
  const ask = async (first: CorrectedFields, versions: EditVersions) => {
    const stop = new AbortController();
    preview.current = stop;
    const skipped =
      "This server cannot check for newer edits. Wait for the upgrade to finish, then reload the decision.";
    try {
      const result = await onPreview(first, versions, stop.signal);
      if (!stop.signal.aborted && skippedVersion(result.ignored_args)) setBlocked(skipped);
    } catch (e) {
      if (stop.signal.aborted || !(e instanceof ApiError)) return;
      const ignored = e.detail.ignored_args;
      if (skippedVersion(ignored)) setBlocked(skipped);
      else if (e.status === 409) setBlocked(e.detail.reason === REDERIVING ? BEING_UPDATED : CHANGED_LINE);
      else if (drawnFromItems(e)) {
        setNotice(true);
        setDrawnFrom(refusalDrawnFrom(e));
      }
    }
  };
  const set = (name: keyof Draft) => (value: string) => {
    if (!was || !draft) return;
    const next = { ...draft, [name]: value };
    setDraft(next);
    const first = changedFields(was, next);
    if (preview.current === null && Object.keys(first).length > 0) void ask(first, was.versions);
  };
  const save = async () => {
    if (!was || blocked) return;
    setError(null);
    try {
      const people = await onSave(changed, was.versions);
      // Saved: neither what the dry run said nor an answer still to come applies.
      preview.current?.abort();
      setError(null);
      setBlocked(null);
      setNotice(false);
      setDrawnFrom(null);
      const sent = (["decision_maker", "owner"] as const).filter((name) => changed[name] !== undefined);
      if (sent.length === 0) onClose(true);
      else setSaved({ people, sent });
    } catch (e) {
      // A text changed since it was read is the drawer's line; text drawn from restricted
      // documents stays here in the dashboard's words, any other refusal in the server's.
      if (e instanceof ApiError && e.status === 409) {
        toast(CHANGED_LINE, "info");
        onClose(false);
        onRefused();
      } else if (drawnFromItems(e)) {
        setError(DRAWN_FROM_ITEMS_LINE);
        setDrawnFrom(refusalDrawnFrom(e));
      } else setError(refusalLine(e));
    }
  };
  const personField = (name: PeopleField, label: string) => {
    const person = name !== "due";
    const help = `${id}people-help`;
    const linked = name !== "due" && saved?.sent.includes(name) ? linkedWords(saved.people, name) : "";
    return (
      <div key={name} className="space-y-1">
        <div className="flex items-end gap-2">
          <div className="min-w-0 flex-1">
            {person ? (
              <TextField
                id={`${id}${name}`}
                label={label}
                value={draft?.[name] ?? ""}
                onChange={set(name)}
                maxLength={200}
                disabled={busy || saved !== null}
                aria-describedby={help}
              />
            ) : (
              <label className="flex flex-col gap-1 text-sm" htmlFor={`${id}${name}`}>
                <span>{label}</span>
                <input
                  id={`${id}${name}`}
                  type="date"
                  value={draft?.due ?? ""}
                  disabled={busy || saved !== null}
                  onChange={(e) => set("due")(e.target.value)}
                />
              </label>
            )}
          </div>
          <Button
            type="secondary"
            htmlType="button"
            aria-label={`Clear ${label}`}
            disabled={busy || saved !== null || !draft?.[name]}
            onClick={() => set(name)("")}
          >
            Clear
          </Button>
        </div>
        {name === "owner" && (
          <p id={help} className="m-0 text-xs text-text-muted">
            {PERSON_HELP}
          </p>
        )}
        {linked && (
          <p role="status" className="m-0 text-xs">
            {linked}
          </p>
        )}
      </div>
    );
  };
  const message = blocked ?? error;
  return (
    <Modal open onOpenChange={(v) => !v && onClose(saved !== null)} title="Edit and confirm" className="max-w-[600px]">
      <div className="space-y-3 text-sm">
        {message && <Alert role="alert" state="danger" text={message} />}
        {notice && !message && (
          <div role="status">
            <Alert state="warning" size="small" text={EDIT_DRAWN_FROM_ITEMS_NOTICE} />
          </div>
        )}
        {drawnFrom && ((notice && !message) || message === DRAWN_FROM_ITEMS_LINE) && (
          <p className="m-0 text-xs text-text-muted break-words">{drawnFrom}</p>
        )}
        {draft && (
          <>
            <TextAreaField
              id="decision-edit-outcome"
              label="Outcome"
              value={draft.outcome}
              onChange={set("outcome")}
              rows={2}
              maxLength={1000}
              disabled={busy || saved !== null}
            />
            <TextAreaField
              id="decision-edit-reasoning"
              label="Reasoning"
              value={draft.reasoning}
              onChange={set("reasoning")}
              rows={3}
              maxLength={4000}
              disabled={busy || saved !== null}
            />
            <TextAreaField
              id="decision-edit-alternatives"
              label="Alternatives (one per line)"
              value={draft.alternatives}
              onChange={set("alternatives")}
              rows={3}
              disabled={busy || saved !== null}
            />
            {PEOPLE.map(([name, label]) => personField(name, label))}
            <p className="m-0 text-xs text-text-muted">{CONFIRMS_LINE}</p>
          </>
        )}
      </div>
      <ModalFooter>
        {saved ? (
          <Button type="primary" htmlType="button" onClick={() => onClose(true)}>
            Done
          </Button>
        ) : (
          <>
            <Button type="secondary" htmlType="button" onClick={() => onClose(false)}>
              Cancel
            </Button>
            <Unavailable reason={draft && nothing ? "Change a field first." : null}>
              <Button
                type="primary"
                htmlType="button"
                disabled={busy || !draft || nothing || !!blocked}
                onClick={() => void save()}
              >
                Save and confirm
              </Button>
            </Unavailable>
          </>
        )}
      </ModalFooter>
    </Modal>
  );
}
