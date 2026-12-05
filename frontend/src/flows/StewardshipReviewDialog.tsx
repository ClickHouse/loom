import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { getMemory, type MemoryDetail } from "../api";
import {
  getStewardship,
  reviewStewardship,
  type ReviewResult,
  type StewardshipReview,
  type StewardTarget,
} from "../api/stewardship";
import { Alert, Loading } from "../components/ui";
import { ChoiceGroup, type ChoiceOption } from "../components/ui/ChoiceGroup";
import { ListTime } from "../components/ui/ListTime";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { formatValue } from "../lib/format";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import { useStore } from "../lib/state";
import { ABSENT, NEEDS_PERSON, resultLabel, stewardName } from "../lib/stewardship";
import { useOpReason } from "../lib/useOpReason";

type MemoryTarget = Extract<StewardTarget, { kind: "memory" }>;

const CHOICES: readonly ChoiceOption<ReviewResult>[] = [
  {
    value: "confirmed",
    label: "Still right",
    hint: "Records your review of this content and marks the memory verified by you.",
  },
  {
    value: "correction_requested",
    label: "Needs a correction",
    hint: "Records that this content needs a correction and removes its verification. A review holds no text: edit the memory if you know the fix, or tell a writer of this namespace.",
  },
  {
    value: "needs_evidence",
    label: "Needs evidence",
    hint: "Records that this content needs evidence and removes its verification. A review holds no text: add the source to the memory if you have it, or tell a writer of this namespace.",
  },
];

const CHANGED = "This content changed while you were reading. Read it again, then record your review.";

/** Who verified the content shown, in one line. */
function attestation(memory: MemoryDetail): string {
  if (memory.verification === "human" || memory.verification === "process")
    return `Verified by ${stewardName((memory.verified_by ?? "").replace(/^(human|process):/, ""))}.`;
  return memory.verification === "stale" ? "Edited since it was verified." : "Not verified.";
}

const reviewer = (by: string) => stewardName(by.replace(/^(human|process):/, ""));

/**
 * A person's review of one shared memory under stewardship. It reads the memory and shows
 * its whole content, who verified it and the reviews recorded so far; the person picks one
 * result and records it. The review binds the hash of the text on screen and no other: when
 * the memory changed meanwhile the server refuses, the new text replaces the old, and the
 * choice is cleared so the person reads before choosing again.
 *
 * A writer of the namespace records a review; a role below it and a service account see the
 * content and why the control is not theirs.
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
  target: MemoryTarget;
  onClose: () => void;
  onReviewed?: () => void;
}) {
  const mounted = useMounted();
  const serviceAccount = useStore((s) => s.whoami?.is_service_account === true);
  const roleReason = useOpReason("stewardship.review", namespace);
  const reason = roleReason ?? (serviceAccount ? NEEDS_PERSON : null);
  const [memory, setMemory] = useState<MemoryDetail | null>(null);
  const [reviews, setReviews] = useState<StewardshipReview[]>([]);
  const [readError, setReadError] = useState<unknown>(null);
  const [choice, setChoice] = useState<ReviewResult | "">("");
  const [changed, setChanged] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Bumped to read the memory again after the server refused the hash on screen.
  const [again, setAgain] = useState(0);
  const scope = { org, namespace };
  // The shared row the target names: a review is of no one user's or session's row.
  const row = { org, namespace, agent: target.agent, user_id: "-", session_id: "-" };

  useAbortableEffect(
    (signal, live) => {
      Promise.all([getMemory(row, target.key, { signal }), getStewardship(scope, target, { signal })])
        .then(([m, s]) => {
          if (!live()) return;
          setMemory(m);
          setReviews(s.reviews ?? []);
        })
        .catch((e: unknown) => live() && setReadError(e));
    },
    [org, namespace, target.agent, target.key, again],
  );

  const shown = memory?.found ? memory : null;
  const record = async () => {
    // The hash sent is the one served with the text on screen, never one read later.
    const sha = shown?.content_sha256;
    if (!sha || !choice || busy || reason) return;
    setBusy(true);
    setFailure(null);
    try {
      await reviewStewardship(scope, target, choice, sha);
      onReviewed?.();
      if (!mounted.current) return;
      toast("Review recorded", "ok");
      onClose();
    } catch (e) {
      if (!mounted.current) return;
      if (e instanceof ApiError && e.code === "PRECONDITION_FAILED") {
        setChanged(true);
        setChoice("");
        setAgain((n) => n + 1);
      } else setFailure(isOpAbsent(e) ? ABSENT : errorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={`Review · ${target.key}`}
      description="Read the content, then record what you found."
      className="w-full max-w-[640px]"
      initialFocus="dialog"
    >
      <div className="space-y-4">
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
        ) : !memory ? (
          <Loading label="Loading the content" />
        ) : !shown ? (
          <p className="m-0 text-sm">
            This item is unavailable: the memory was deleted, renamed or replaced. A namespace admin can end its
            stewardship.
          </p>
        ) : (
          <>
            {changed && <Alert role="alert" state="warning" text={CHANGED} />}
            {/* A named, focusable region: a keyboard reaches and scrolls the whole text. */}
            {/* biome-ignore lint/a11y/noNoninteractiveTabindex: a scrolling region takes focus so its text scrolls from the keyboard */}
            <section
              tabIndex={0}
              aria-label="Content under review"
              className="max-h-[40vh] overflow-y-auto rounded border border-border p-3"
            >
              <pre className="m-0 whitespace-pre-wrap break-words font-mono text-sm">{formatValue(shown.value)}</pre>
            </section>
            <p className="m-0 text-sm text-text-muted">{attestation(shown)}</p>
            {reviews.length > 0 && (
              <ul aria-label="Reviews" className="m-0 list-none space-y-1 p-0 text-sm">
                {reviews.map((r) => (
                  <li key={`${r.reviewed_at}/${r.reviewed_by}`}>
                    {resultLabel(r.result)} by {reviewer(r.reviewed_by)}, <ListTime time={r.reviewed_at} />
                    {r.of_current_content === false && <span className="text-text-muted"> · of earlier content</span>}
                  </li>
                ))}
              </ul>
            )}
            <p className="m-0 text-xs text-text-muted">
              Verify attests the content. A review also records the result and sets the next review date.
            </p>
            {reason ? (
              <p className="m-0 text-sm text-text-muted">{reason}</p>
            ) : (
              <ChoiceGroup<ReviewResult | "">
                label="Your review"
                value={choice}
                onChange={(v) => {
                  setChoice(v);
                  setChanged(false);
                }}
                options={CHOICES}
                disabled={busy}
              />
            )}
          </>
        )}
        {failure && <Alert role="alert" state="danger" text={failure} />}
      </div>
      {!reason && shown && (
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="button" onClick={() => void record()} disabled={busy || !choice} loading={busy}>
            Record review
          </Button>
        </ModalFooter>
      )}
    </Modal>
  );
}
