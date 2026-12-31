import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { getMemory, type MemoryDetail } from "../api";
import { getKnowledge, type KnowledgeDocument } from "../api/knowledge";
import { CLOSED_STATES, PROBLEM_MAX } from "../api/reports";
import {
  getStewardship,
  reportCorrection,
  reviewStewardship,
  type ItemTarget,
  type ReviewedWrite,
  type ReviewResult,
  type StewardshipRead,
  type StewardshipReview,
} from "../api/stewardship";
import { Alert, Loading, Summary } from "../components/ui";
import { ChoiceGroup, type ChoiceOption } from "../components/ui/ChoiceGroup";
import { ListTime } from "../components/ui/ListTime";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { toast } from "../components/Toast";
import { parseChTime } from "../lib/chTime";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { formatValue, listTimeTitle, utcDate, utcTime } from "../lib/format";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import {
  ABSENT,
  coverageLine,
  DOCUMENT_REVIEW_COVERS,
  resultLabel,
  reviewWriter,
  stewardName,
  targetName,
} from "../lib/stewardship";
import { versionTime } from "../lib/versionTime";
import { queueReadSignal } from "../views/admin/queueReadSignal";

const CHOICES: readonly ChoiceOption<ReviewResult>[] = [
  {
    value: "confirmed",
    label: "Still right",
    hint: "Records your review of this content and marks the memory verified by you.",
  },
  {
    value: "correction_requested",
    label: "Needs a correction",
    hint: "Records that this content needs a correction and removes its verification. What you write below is filed as a report on this content for the namespace's admins.",
  },
  {
    value: "needs_evidence",
    label: "Needs evidence",
    hint: "Records that this content needs evidence and removes its verification. A review holds no text: add the source to the memory if you have it, or tell a writer of this namespace.",
  },
];

function reviewTime(at: Date): string {
  return `${utcDate(at)} at ${utcTime(at, { seconds: true })} UTC`;
}

const PERIOD_CHANGED = "The review period changed or ended while you were reading. Check the dates and choose again.";

function emptyPeriod({ validAt, validTo }: Shown): boolean {
  return !!validTo && !!validAt && validAt >= validTo;
}

function periodNotice(shown: Shown): string {
  const { validAt: start, validTo: end, ended } = shown;
  if (!end) return start ? `Valid from ${reviewTime(start)}. No end date is set.` : "No end date is set.";
  const until = reviewTime(end);
  if (start && emptyPeriod(shown)) {
    const search = ended ? "Current searches skip it." : "Current searches may still show it.";
    if (start > end) {
      return `The end is before the start. It starts on ${reviewTime(start)} and ends on ${until}. ${search} Choose Needs a correction to fix the dates.`;
    }
    return `This version has no remaining period. Its start and end are both ${until}. ${search} Check memory history for earlier dates.`;
  }
  if (ended) {
    const period = start
      ? `This memory applied from ${reviewTime(start)} until ${until}.`
      : `This memory stopped applying on ${until}.`;
    return `${period} Current searches skip it. If it still applies, choose Needs a correction and explain what should change.`;
  }
  const from = start ? ` from ${reviewTime(start)}` : "";
  return `This memory applies${from} until ${until}. Confirming it keeps that end date.`;
}

function withConfirmation(label: string, hint: string): readonly ChoiceOption<ReviewResult>[] {
  return CHOICES.map((choice) => (choice.value === "confirmed" ? { ...choice, label, hint } : choice));
}

const HISTORICAL_CHOICES = withConfirmation(
  "Accurate for that period",
  "Verifies this version and sets the next review date. The end date stays the same.",
);
const TEXT_ONLY_CHOICES = withConfirmation(
  "Confirm stored text",
  "Verifies the stored text and sets the next review date. The dates stay the same.",
);

// A document has no verification: its review records the result and nothing else.
const DOCUMENT_CHOICES: readonly ChoiceOption<ReviewResult>[] = [
  { value: "confirmed", label: "Still right", hint: "Records your review of this content." },
  {
    value: "correction_requested",
    label: "Needs a correction",
    hint: "Records that this content needs a correction. What you write below is filed as a report on this content for the namespace's admins.",
  },
  {
    value: "needs_evidence",
    label: "Needs evidence",
    hint: "Records that this content needs evidence. A review holds no text: add the source to the document if you have it, or tell a writer of this namespace.",
  },
];

// Before a server that serves no reports a correction request records the review alone, so
// its hint says where the fix goes instead.
const UNREPORTED_HINT = {
  memory:
    "Records that this content needs a correction and removes its verification. A review holds no text: edit the memory if you know the fix, or tell a writer of this namespace.",
  document:
    "Records that this content needs a correction. A review holds no text: replace the document's content if you know the fix, or tell a writer of this namespace.",
};
const unreported = (options: readonly ChoiceOption<ReviewResult>[], hint: string) =>
  options.map((o) => (o.value === "correction_requested" ? { ...o, hint } : o));

const CHANGED = "This content changed while you were reading. Read it again, then record your review.";
const NO_HASH = "This content takes no review here: the server sent no content hash with it.";
const NO_REPORTS =
  "Reports are not available on this deployment yet. Nothing was recorded: a review can still be recorded without one.";
const CLOSED_REPORT =
  "A report you filed in these words before is closed. Nothing was recorded: say what is wrong now in other words to file a new report.";

/** Who verified the content shown, in one line. */
function attestation(memory: MemoryDetail): string {
  if (memory.verification === "human" || memory.verification === "process")
    return `Verified by ${stewardName((memory.verified_by ?? "").replace(/^(human|process):/, ""))}.`;
  return memory.verification === "stale" ? "Edited since it was verified." : "Not verified.";
}

const reviewer = (by: string) => stewardName(by.replace(/^(human|process):/, ""));

/** The content under review as it was read: its text, the hash served with it (null when the
 *  server sent none, which offers no review), what names that write to a report, and the
 *  lines under it. */
interface Shown {
  text: string;
  sha: string | null;
  write: ReviewedWrite;
  notes: string[];
  validAt?: Date | null;
  validTo?: Date | null;
  ended?: boolean;
}

// A stopped schedule still has a history and a successful read.
function canReview({ found, item }: StewardshipRead): boolean {
  return found && !!item && (item.review_every_days ?? 0) > 0 && !!item.state && item.state !== "missing";
}

/** What a read found: the content, or null for an item with nothing live to read. */
function shownMemory(memory: MemoryDetail, namespace: string, agent: string): Shown | null {
  // A key lookup can find another writer's row or a private note after the shared row disappears.
  if (
    !memory.found ||
    memory.agent !== agent ||
    memory.user_id !== "-" ||
    memory.session_id !== "-" ||
    (memory.namespace && memory.namespace !== namespace) ||
    memory.private ||
    memory.private_to ||
    memory.sensitivity === "high" ||
    memory.canonical_key ||
    memory.resolved_from
  )
    return null;
  const sha = memory.content_sha256 || null;
  const validTo = parseChTime(memory.valid_to);
  return {
    text: formatValue(memory.value),
    sha,
    write: { kind: "memory", version: memory.version_text ?? undefined, sha256: sha ?? "" },
    notes: [attestation(memory)],
    validAt: parseChTime(memory.valid_at),
    validTo,
    // A choice made at the boundary must still refer to the period the person saw.
    ended: !!validTo && validTo.getTime() <= Date.now(),
  };
}

function readSharedMemory(
  org: string,
  namespace: string,
  target: Extract<ItemTarget, { kind: "memory" }>,
  signal?: AbortSignal,
) {
  // A review only covers a shared row by this writer.
  return getMemory({ org, namespace, agent: target.agent, user_id: "-", session_id: "-" }, target.key, { signal }).then(
    (memory) => shownMemory(memory, namespace, target.agent),
  );
}

function shownDocument(doc: KnowledgeDocument, namespace: string, uri: string): Shown | null {
  if (!doc.found || doc.source_uri !== uri || (doc.namespace && doc.namespace !== namespace)) return null;
  // An older server sends the extraction report only as `coverage`.
  const partial = coverageLine(doc.extraction === undefined ? doc.coverage : doc.extraction);
  return {
    // The title is part of what the hash covers, so it is part of what is read.
    text: doc.title ? `${doc.title}\n\n${doc.content ?? ""}` : (doc.content ?? ""),
    sha: doc.content_sha256 || null,
    write: { kind: "document", docId: doc.doc_id ?? "", revision: doc.revision ?? 0 },
    notes: [DOCUMENT_REVIEW_COVERS, ...(partial ? [partial] : [])],
  };
}

/**
 * A person's review of one item under stewardship: a shared memory or a document of the
 * namespace. It reads the item and shows its whole content, what the review covers and the
 * reviews recorded so far; the person picks one result and records it. The review binds the
 * hash of the text on screen and no other: when the content changed meanwhile the server
 * refuses, the old text and the choice are taken away, and the choices come back with the
 * new text, so the person reads before choosing again. A document served without a hash
 * shows its text and offers no review.
 *
 * A correction request asks what is wrong and files those words as a report on the write
 * that was read, then records the review: a refused report records no review, and one
 * refused because the content changed reads it again as a refused review does. Words the
 * reviewer used about the item before return that report: one that is resolved or
 * dismissed records no review and asks what is wrong now. Before a server that serves no
 * reports the request says so, and the review is recorded alone on the next press.
 *
 * Its caller opens it only for a person who can write the namespace; the server refuses
 * anyone else.
 */
export function StewardshipReviewDialog({
  org,
  namespace,
  target,
  onClose,
  onReviewed,
}: {
  org: string;
  namespace: string;
  target: ItemTarget;
  onClose: () => void;
  onReviewed?: () => void;
}) {
  const mounted = useMounted();
  // undefined while the content is read; null for an item with nothing live to read.
  const [content, setContent] = useState<Shown | null | undefined>(undefined);
  const [reviews, setReviews] = useState<StewardshipReview[]>([]);
  const [readError, setReadError] = useState<unknown>(null);
  const [choice, setChoice] = useState<ReviewResult | "">("");
  const [changed, setChanged] = useState("");
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // What a correction request says is wrong, and whether this server answered that it
  // serves no reports.
  const [problem, setProblem] = useState("");
  const [noReports, setNoReports] = useState(false);
  // Bumped to read the content again after the server refused the hash on screen.
  const [again, setAgain] = useState(0);
  const scope = { org, namespace };
  const document = target.kind === "document";
  const name = targetName(target);

  useAbortableEffect(
    (cancel, live) => {
      const signal = queueReadSignal(cancel);
      const read =
        target.kind === "document"
          ? getKnowledge(scope, target.uri, { signal }).then((doc) => shownDocument(doc, namespace, target.uri))
          : readSharedMemory(org, namespace, target, signal);
      Promise.all([read, getStewardship(scope, target, { signal })])
        .then(([c, s]) => {
          if (!live()) return;
          setContent(canReview(s) ? c : null);
          setReviews(s.reviews ?? []);
        })
        .catch((e: unknown) => live() && setReadError(e));
    },
    [org, namespace, target.kind, name, target.kind === "memory" ? target.agent : "", again],
  );

  const shown = content ?? null;
  const end = shown?.validTo;
  const ended = !!shown?.ended;
  const textOnly = !!shown && emptyPeriod(shown);
  const options = document ? DOCUMENT_CHOICES : textOnly ? TEXT_ONLY_CHOICES : ended ? HISTORICAL_CHOICES : CHOICES;
  const reporting = choice === "correction_requested" && !noReports;
  const words = problem.trim();
  const reread = (message: string) => {
    setContent(undefined);
    setChanged(message);
    setChoice("");
    setAgain((n) => n + 1);
  };
  const record = async () => {
    // The hash sent is the one served with the text on screen, never one read later.
    const sha = shown?.sha;
    if (!shown || !sha || !choice || busy || (reporting && !words)) return;
    setBusy(true);
    setFailure(null);
    // Whose refusal a failure is: the report's is never worded as the review's.
    let reported = false;
    try {
      // A correction to an earlier period can move the start without changing the text.
      // A writer can also add an end date to an open-ended memory.
      if (target.kind === "memory") {
        let current: Shown | null;
        try {
          current = await readSharedMemory(org, namespace, target);
        } catch (e) {
          if (mounted.current) setFailure(errorLine(e, { read: true }));
          return;
        }
        if (!mounted.current) return;
        if (!current) {
          setContent(null);
          return;
        }
        if (current.sha !== sha) {
          reread(CHANGED);
          return;
        }
        if (
          current.validAt?.getTime() !== shown.validAt?.getTime() ||
          current.validTo?.getTime() !== end?.getTime() ||
          current.ended !== ended
        ) {
          reread(PERIOD_CHANGED);
          return;
        }
      }
      // The report first: a review that asks for a correction always has its report, and
      // a refused report records no review.
      if (reporting) {
        // A report has its own lifetime. Check the schedule before filing it if an
        // admin could have stopped reviews while the person wrote the report.
        let current: StewardshipRead;
        try {
          current = await getStewardship(scope, target);
        } catch (e) {
          if (mounted.current) setFailure(errorLine(e, { read: true }));
          return;
        }
        if (!mounted.current) return;
        if (!canReview(current)) {
          setContent(null);
          return;
        }
        const report = await reportCorrection(scope, target, shown.write, words);
        // Words the reviewer used about this item before answer with that report and file
        // nothing. A closed one asks nothing of a maintainer, so no review is recorded on it.
        if (CLOSED_STATES.includes(report.state)) {
          if (mounted.current) setFailure(CLOSED_REPORT);
          return;
        }
      }
      reported = true;
      await reviewStewardship(scope, target, choice, sha);
      onReviewed?.();
      if (!mounted.current) return;
      toast(reporting ? "Review recorded and report filed" : "Review recorded", "ok");
      onClose();
    } catch (e) {
      if (!mounted.current) return;
      if (e instanceof ApiError && e.code === "PRECONDITION_FAILED") {
        reread(CHANGED);
      } else if (reported) setFailure(isOpAbsent(e) ? ABSENT : errorLine(e));
      else if (isOpAbsent(e)) setNoReports(true);
      else setFailure(errorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={`Review · ${name}`}
      description={content === null ? undefined : "Read the content, then record what you found."}
      className="w-full max-w-[640px]"
      initialFocus="dialog"
    >
      <div className="grid grid-cols-1 gap-3">
        {target.kind === "memory" && (
          <p className="m-0 break-all text-sm text-text-muted">Written by {reviewWriter(target.agent)}</p>
        )}
        {readError ? (
          isOpAbsent(readError) ? (
            <p className="m-0 text-sm text-text-muted">{ABSENT}</p>
          ) : (
            <Alert
              role="alert"
              state="danger"
              text={`Couldn't load the review: ${errorLine(readError, { read: true })}`}
            />
          )
        ) : content === undefined ? (
          <Loading label="Loading the content" />
        ) : !shown ? (
          <p className="m-0 text-sm">
            {document
              ? "This shared document is unavailable for review. Refresh the list or ask a namespace admin to check the assignment."
              : "This shared memory is unavailable for review. Refresh the list or ask a namespace admin to check the assignment."}
          </p>
        ) : (
          <>
            {changed && <Alert role="alert" state="warning" text={changed} />}
            {(end || shown.validAt || changed === PERIOD_CHANGED) && (
              <Alert role="status" state={ended || textOnly ? "warning" : "info"} text={periodNotice(shown)} />
            )}
            {/* A named, focusable region: a keyboard reaches and scrolls the whole text. */}
            <section
              // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrolling region takes focus so its text scrolls from the keyboard
              tabIndex={0}
              aria-label="Content under review"
              className="max-h-[40vh] overflow-y-auto rounded border border-border p-3"
            >
              <pre className="m-0 whitespace-pre-wrap break-words font-mono text-sm">{shown.text}</pre>
            </section>
            {shown.notes.map((note) => (
              <p key={note} className="m-0 text-sm text-text-muted">
                {note}
              </p>
            ))}
            {reviews.length > 0 && <ReviewRecords reviews={reviews} kind={target.kind} />}
            {shown.sha ? (
              <>
                <p className="m-0 text-xs text-text-muted">
                  {ended || textOnly
                    ? "Review history shows who checked this version and when. An admin can stop future reviews."
                    : document
                      ? "Review history shows who checked this version and when. Only Still right sets the next review date."
                      : "Verify marks a memory as checked. A review also records who checked this version and when. Only Still right sets the next review date."}
                </p>
                <ChoiceGroup<ReviewResult | "">
                  label="Your review"
                  value={choice}
                  onChange={(v) => {
                    setChoice(v);
                    setChanged("");
                  }}
                  options={noReports ? unreported(options, UNREPORTED_HINT[target.kind]) : options}
                  disabled={busy}
                />
                {reporting && (
                  <TextAreaField
                    id="stewardship-review-problem"
                    label="What needs correcting (required)"
                    value={problem}
                    onChange={setProblem}
                    rows={3}
                    maxLength={PROBLEM_MAX}
                    disabled={busy}
                  />
                )}
                {noReports && choice === "correction_requested" && (
                  <Alert role="status" state="info" text={NO_REPORTS} />
                )}
              </>
            ) : (
              <p className="m-0 text-sm">{NO_HASH}</p>
            )}
          </>
        )}
        {failure && <Alert role="alert" state="danger" text={failure} />}
      </div>
      {shown?.sha && (
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button
            type="primary"
            htmlType="button"
            onClick={() => void record()}
            disabled={busy || !choice || (reporting && !words)}
            loading={busy}
          >
            Record review
          </Button>
        </ModalFooter>
      )}
    </Modal>
  );
}

function ReviewedVersion({ review, kind }: { review: StewardshipReview; kind: ItemTarget["kind"] }) {
  if (kind === "document" && review.target_revision != null)
    return <div className="text-text-muted">Revision {review.target_revision}</div>;
  const version = review.target_version_text;
  if (!version || version === "0") return null;
  const written = kind === "memory" ? versionTime(version) : null;
  if (!written) return <div className="break-all text-text-muted">Version {version}</div>;
  return (
    <details className="text-text-muted">
      <Summary>
        <span>
          Version written <time dateTime={written}>{listTimeTitle(written)}</time>
        </span>
      </Summary>
      <span className="break-all font-mono">{version}</span>
    </details>
  );
}

function ReviewRecords({ reviews, kind }: { reviews: StewardshipReview[]; kind: ItemTarget["kind"] }) {
  return (
    <ul aria-label="Reviews" className="m-0 list-none space-y-1 p-0 text-sm">
      {reviews.map((r) => (
        <li key={`${r.reviewed_at}/${r.reviewed_by}`}>
          {resultLabel(r.result)} by {reviewer(r.reviewed_by)}, <ListTime time={r.reviewed_at} />
          {r.of_current_content === false && <span className="text-text-muted"> · of earlier content</span>}
          <ReviewedVersion review={r} kind={kind} />
        </li>
      ))}
    </ul>
  );
}

/** A viewer can read the records without opening the form for a writer. */
export function ReviewHistory({
  org,
  namespace,
  target,
  onClose,
}: {
  org: string;
  namespace: string;
  target: ItemTarget;
  onClose: () => void;
}) {
  const [reviews, setReviews] = useState<StewardshipReview[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await getStewardship({ org, namespace }, target, { signal: queueReadSignal(signal) });
        if (live()) setReviews(answer.reviews ?? []);
      } catch (e) {
        if (live()) setError(errorLine(e, { read: true }));
      }
    },
    [org, namespace, target],
  );
  return (
    <Modal
      open
      title="Review history"
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <div className="space-y-3 text-sm">
        <p className="m-0 wrap-anywhere">{targetName(target)}</p>
        {target.kind === "memory" && (
          <p className="m-0 break-all text-sm text-text-muted">Written by {reviewWriter(target.agent)}</p>
        )}
        {error ? (
          <Alert role="alert" state="danger" text={error} />
        ) : reviews === null ? (
          <Loading label="Loading review history" />
        ) : reviews.length ? (
          <ReviewRecords reviews={reviews} kind={target.kind} />
        ) : (
          <p className="m-0">
            No reviews recorded. A writer can choose Review from this item's menu to check the content and record the
            outcome.
          </p>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Close
        </Button>
      </ModalFooter>
    </Modal>
  );
}
