// The tune card's rejects, held while their Undo toast is on screen. A toast with an action
// has no clock (components/Toast.tsx), so a reject is held for the toast's lifetime and never
// a timer's, and Undo is true for as long as it shows. A draft names no stored entry, so no
// later write could undo a sent reject: it is held instead. Each batch is settled once: by
// Undo, which sends nothing, or by the first of these, which sends it one write at a time:
// its toast leaving, a read of its card, the card going away, and the page going away. A
// later decision of a name drops it from every batch, so no held reject is sent after it.
import { decideOntologyDraft, type TuneProposal } from "../../../api";
import { dismissToast } from "../../../components/Toast";

export interface HeldBatch {
  /** The card's turn: a read of the card sends its batches first. */
  turnId: string;
  /** Read again as the batch is sent: a decision made meanwhile takes its draft out. */
  drafts: TuneProposal[];
  toastId: number;
  /** A write that failed: its draft gets its buttons back. */
  failed: (p: TuneProposal, e: unknown) => void;
}

/** Every batch held or being sent; `waiting` the held ones, not yet settled. */
const batches = new Set<HeldBatch>();
const waiting = new Set<HeldBatch>();

/** The name a draft decides, in the namespace it was read in. */
export function draftKey(p: TuneProposal): string {
  const a = p.apply.args;
  return JSON.stringify([a.org, a.namespace, a.kind, a.name]);
}

export function hold(batch: HeldBatch): void {
  batches.add(batch);
  waiting.add(batch);
}

/** Settle `batch`: true the first time only. */
function take(batch: HeldBatch): boolean {
  return waiting.delete(batch);
}

/** The batches turn `turnId` still holds. */
export const heldOf = (turnId: string) => [...waiting].filter((b) => b.turnId === turnId);

/** The draft of `key` is decided again: no batch sends its reject any more. */
export function release(key: string): void {
  for (const b of batches) b.drafts = b.drafts.filter((p) => draftKey(p) !== key);
}

/** Undo: the batch is dropped unsent; its drafts, or null when it was settled already. */
export function undo(batch: HeldBatch): TuneProposal[] | null {
  if (!take(batch)) return null;
  batches.delete(batch);
  return batch.drafts;
}

/** Send `batch`'s rejects, one at a time, and remove its toast; nothing when it was
 *  settled already. */
export async function send(batch: HeldBatch): Promise<void> {
  if (!take(batch)) return;
  dismissToast(batch.toastId);
  try {
    for (let p = batch.drafts.shift(); p; p = batch.drafts.shift()) {
      if (!p.reject) continue;
      try {
        await decideOntologyDraft(p.reject);
      } catch (e) {
        batch.failed(p, e);
      }
    }
  } finally {
    batches.delete(batch);
  }
}

// A page's keepalive requests share 64 KiB of body.
const KEEPALIVE_BYTES = 64 * 1024;

/** The page is going: every held reject is started at once with keepalive, in order until
 *  the keepalive budget is used (a reject not sent costs its draft coming back on the next
 *  read), and its toast is removed, so a page restored from the back-forward cache shows no
 *  Undo for writes already sent. */
function sendOnPageHide(): void {
  const writes = [...waiting].flatMap((batch) => {
    take(batch);
    batches.delete(batch);
    dismissToast(batch.toastId);
    return batch.drafts.flatMap((p) => (p.reject ? [p.reject] : []));
  });
  let room = KEEPALIVE_BYTES;
  for (const write of writes) {
    // The body sent: the args and the dashboard's `consumer`.
    room -= new Blob([JSON.stringify(write.args)]).size + 32;
    if (room < 0) return;
    decideOntologyDraft(write, { keepalive: true }).catch(() => {
      // The page is gone: the draft comes back on the next read.
    });
  }
}

window.addEventListener("pagehide", sendOnPageHide);
