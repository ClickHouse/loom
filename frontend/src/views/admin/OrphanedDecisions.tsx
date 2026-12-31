import { useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { WorklistEntry } from "../../api/assistant";
import { type OrphanedPurge, purgeOrphanedDecisions } from "../../api/reviewQueue";
import { toast, toastError } from "../../components/Toast";
import { Alert, Loading } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { ORPHANS_MAX } from "../../lib/decisionWords";
import { ApiError } from "../../lib/errors";
import { fmtInt } from "../../lib/format";

// A collection's per-item decisions that no one can read: the item each came from is no
// longer listed. Its admin deletes them from the Decisions tab: the dialog counts them (a
// dry run, which names no decision), and Delete hands the counted set to the decision
// cascade, which removes every version and copy in the background.

const MAX = fmtInt(ORPHANS_MAX);
export const ORPHANS_CASCADE_OFF =
  "Decisions are deleted by the decision cascade, which does not run on this deployment; ask an operator to turn it on.";
export const ORPHANS_CHANGED = "The number of decisions changed; check again.";
export const ORPHANS_NONE_LEFT = "No orphaned decisions are left.";
export const ORPHANS_TITLE = "Delete orphaned decisions";

const decisions = (n: number) => `${fmtInt(n)} decision${n === 1 ? "" : "s"}`;

/** The entry's line, from its `open_count`: a floor when its `state` is `capped`. */
export function orphanedLine(e: WorklistEntry): string {
  if (e.state === "capped")
    return `More than ${MAX} decisions can't be served to anyone: the item each came from is no longer listed.`;
  if (e.open_count === 1) return "1 decision can't be served to anyone: the item it came from is no longer listed.";
  const n = e.open_count === undefined ? "Some decisions" : decisions(e.open_count);
  return `${n} can't be served to anyone: the item each came from is no longer listed.`;
}

/** The dialog's question for a dry run's answer. */
export function orphanedQuestion(p: OrphanedPurge): string {
  if (p.capped)
    return `Delete the first ${MAX} decisions that no one can read? This cannot be undone; delete again for the rest.`;
  return `Delete ${decisions(p.count)} that no one can read? This cannot be undone.`;
}

/** The toast after a purge: what was handed to the background delete, then what changed
 *  since the count and was left for another Delete. */
export function orphanedDeleting(p: OrphanedPurge): string {
  const deleting =
    p.queued === 1
      ? "Deleting 1 orphaned decision; it is removed in the background."
      : `Deleting ${fmtInt(p.queued)} orphaned decisions; they are removed in the background.`;
  const left = p.count - p.queued;
  if (left <= 0) return deleting;
  return `${deleting} ${fmtInt(left)} changed and ${left === 1 ? "was" : "were"} left; delete again.`;
}

const refused = (e: unknown, reason: string) =>
  e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === reason;

type Step =
  | { at: "counting"; changed: boolean }
  | { at: "counted"; preview: OrphanedPurge; changed: boolean; deleting: boolean }
  | { at: "off" }
  | { at: "none" };

/** The orphaned decisions' entry, with Delete…. `onDone` reads the worklist again, fresh:
 *  after a purge, and after a count that found none left. */
export function OrphanedEntry({
  entry,
  scope,
  onDone,
}: {
  entry: WorklistEntry;
  scope: { org: string; namespace: string };
  onDone: () => void;
}) {
  const [step, setStep] = useState<Step | null>(null);
  // Bumped by each open and close: an answer for a dialog closed since is dropped.
  const generation = useRef(0);
  // A count found none left: the worklist is read again once the dialog closes, which
  // removes this entry and the dialog with it.
  const reread = useRef(false);

  const count = (changed: boolean) => {
    const asked = generation.current;
    setStep({ at: "counting", changed });
    purgeOrphanedDecisions(scope)
      .then((p) => {
        if (asked !== generation.current) return;
        if (p.count === 0) {
          reread.current = true;
          setStep({ at: "none" });
        } else setStep({ at: "counted", preview: p, changed, deleting: false });
      })
      .catch((e) => {
        if (asked !== generation.current) return;
        if (refused(e, "cascade_off")) return setStep({ at: "off" });
        generation.current += 1;
        setStep(null);
        toastError("Couldn't count the orphaned decisions", e, { read: true });
      });
  };

  const close = () => {
    generation.current += 1;
    setStep(null);
    if (reread.current) {
      reread.current = false;
      onDone();
    }
  };

  const confirm = (preview: OrphanedPurge) => {
    const asked = generation.current;
    setStep({ at: "counted", preview, changed: false, deleting: true });
    purgeOrphanedDecisions(scope, preview.preview_sha256)
      .then((p) => {
        if (asked !== generation.current) return;
        // Every decision's sources were rewritten since the count: none was handed over.
        if (p.queued === 0) return count(true);
        generation.current += 1;
        setStep(null);
        toast(orphanedDeleting(p), "ok");
        onDone();
      })
      .catch((e) => {
        if (asked !== generation.current) return;
        if (refused(e, "preview_changed")) return count(true);
        if (refused(e, "cascade_off")) return setStep({ at: "off" });
        setStep({ at: "counted", preview, changed: false, deleting: false });
        toastError("Couldn't delete the orphaned decisions", e);
      });
  };

  const deleting = step?.at === "counted" && step.deleting;
  return (
    <div className="space-y-2">
      <p className="m-0 flex flex-wrap items-center gap-2 text-sm">
        <span>{orphanedLine(entry)}</span>
        <Button
          type="secondary"
          htmlType="button"
          onClick={() => {
            generation.current += 1;
            count(false);
          }}
        >
          Delete…
        </Button>
      </p>
      <Modal
        open={step !== null}
        onOpenChange={(open) => !open && close()}
        title={ORPHANS_TITLE}
        className="w-full max-w-[520px]"
        closeDisabled={deleting}
      >
        <div className="space-y-4">
          {(step?.at === "counting" || step?.at === "counted") && step.changed && (
            <Alert role="status" state="warning" text={ORPHANS_CHANGED} />
          )}
          {step?.at === "counting" && <Loading label="Counting the decisions" />}
          {step?.at === "counted" && <p className="m-0 text-sm">{orphanedQuestion(step.preview)}</p>}
          {step?.at === "off" && <p className="m-0 text-sm">{ORPHANS_CASCADE_OFF}</p>}
          {step?.at === "none" && <p className="m-0 text-sm">{ORPHANS_NONE_LEFT}</p>}
        </div>
        <ModalFooter>
          {step?.at === "off" || step?.at === "none" ? (
            <Button type="secondary" htmlType="button" onClick={close}>
              Close
            </Button>
          ) : (
            <>
              <Button type="secondary" htmlType="button" onClick={close} disabled={deleting}>
                Cancel
              </Button>
              {step?.at === "counted" && (
                <BusyButton type="danger" htmlType="button" busy={deleting} onClick={() => confirm(step.preview)}>
                  Delete
                </BusyButton>
              )}
            </>
          )}
        </ModalFooter>
      </Modal>
    </div>
  );
}
