// Publish to <namespace>: the preview of disclosing a row's restricted items to the readers of
// its own target, read on open, then its confirm with the preview's hash; or, from the memory
// editor before a save, of a new write to the readers of the namespace it is written in. The
// server names the target (the row's label view, or the write's namespace), fills the items
// and counts the readers; the dialog shows its answer and offers no other target. A preview
// whose readers or items changed before the confirm is refused, and the dialog reads the
// preview again for the person to review. A row whose label also names namespaces keeps
// them, so only the target's readers who read them will read it.
import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import {
  confirmDisclosure,
  confirmWriteDisclosure,
  DISCLOSURE_GONE,
  previewDisclosure,
  previewWriteDisclosure,
  type DisclosurePreview,
} from "../api/labels";
import { Skeleton } from "./Skeleton";
import { toast } from "./Toast";
import { Alert } from "./ui";
import { BusyButton } from "./ui/BusyButton";
import { Modal, ModalFooter } from "./ui/Modal";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { andList, fmtInt } from "../lib/format";

export const CHANGED = "The readers or the items changed since the preview; review the new preview before publishing.";

/** A confirm the server refused because the preview is no longer current: it read again. */
const stale = (e: unknown) =>
  e instanceof ApiError &&
  ((e.code === "PRECONDITION_FAILED" && e.detail.reason === "preview_changed") ||
    (e.code === "VALIDATION_FAILED" && e.detail.reason === "disclosure_incomplete"));

const items = (n: number) => `${fmtInt(n)} restricted item${n === 1 ? "" : "s"}`;

/** What the preview says of the target's readers. `keeps`: the namespaces the row's label keeps,
 *  which a reader of the target must also read, so the server's counts are an upper bound. */
export function readersLine(p: DisclosurePreview, target: string, keeps: readonly string[] = []): string {
  if (p.target_readers === null) {
    const who = keeps.length ? `each of them who also reads ${andList(keeps)}` : "every one of them";
    return `Too many readers of ${target} to count; ${who} will read it.`;
  }
  const people = `${fmtInt(p.target_readers)} ${p.target_readers === 1 ? "person reads" : "people read"} ${target}`;
  if (p.newly_reading === null) return `${people}; who among them reads it now could not be checked.`;
  if (p.newly_reading === 0) return `${people}; each of them can already read every item.`;
  return `${people}; ${keeps.length ? "up to " : ""}${fmtInt(p.newly_reading)} of them will read it for the first time.`;
}

/** What is published: a stored row by its id (the drawer's), or a new write by the memory.set
 *  body its save would send (`memorySetBody`), which only the confirm stores. */
export type PublishSubject = { memoryId: string } | { write: Record<string, unknown> };

export function PublishDialog({
  org,
  subject,
  memoryKey,
  target,
  keeps = [],
  read = null,
  beforeConfirm,
  onClose,
  onDone,
}: {
  org: string;
  subject: PublishSubject;
  memoryKey: string;
  /** The row's own target, `label.disclosure_target`, or the namespace a new write is written
   *  in: fixed, never picked here. */
  target: string;
  /** The namespaces the row's label names (`label.namespaces`), which publishing keeps. */
  keeps?: readonly string[];
  /** A preview already read for the subject, shown on open in place of reading one; a confirm
   *  whose preview went stale is refused, and the dialog reads it again. */
  read?: DisclosurePreview | null;
  /** Run at each confirm before anything is published: false publishes nothing and closes
   *  the dialog, and the caller says why. */
  beforeConfirm?: () => Promise<boolean>;
  onClose: () => void;
  /** The row is published: the drawer reads it again. `version`: what a new write stored. */
  onDone: (version?: number) => void;
}) {
  const [preview, setPreview] = useState<DisclosurePreview | null>(read);
  const [error, setError] = useState<unknown>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [reads, setReads] = useState(0);
  const held = useRef({ subject, read });
  held.current = { subject, read };
  const memoryId = "memoryId" in subject ? subject.memoryId : "";

  useEffect(() => {
    let live = true;
    setError(null);
    const { subject: s, read: first } = held.current;
    setPreview(reads === 0 ? first : null);
    if (reads === 0 && first !== null) return;
    ("write" in s ? previewWriteDisclosure(s.write) : previewDisclosure(org, s.memoryId, target)).then(
      (p) => live && setPreview(p),
      (e: unknown) => live && setError(e),
    );
    return () => {
      live = false;
    };
  }, [org, memoryId, target, reads]);

  const confirm = async () => {
    if (preview === null || busy) return;
    setBusy(true);
    setError(null);
    try {
      if (beforeConfirm && !(await beforeConfirm())) {
        onClose();
        return;
      }
      const s = held.current.subject;
      let version: number | undefined;
      if ("write" in s) version = await confirmWriteDisclosure(s.write, preview);
      else if (!(await confirmDisclosure(org, s.memoryId, target, preview))) {
        setError(new Error(DISCLOSURE_GONE));
        return;
      }
      toast(`Published ${memoryKey} to ${target}`);
      onDone(version);
      onClose();
    } catch (e) {
      if (stale(e)) {
        setNote(CHANGED);
        setReads((n) => n + 1);
      } else setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={`Publish to ${target}`}
      className="w-full max-w-[640px]"
    >
      <div className="space-y-4">
        {note && <Alert role="status" state="warning" text={note} />}
        {error !== null && (
          <Alert role="alert" state="danger" text={humanizeError(error, { read: preview === null })} />
        )}
        {preview === null && error === null && <Skeleton className="h-16 w-full" />}
        {preview !== null && (
          <>
            <p className="m-0 text-sm">
              {keeps.length ? "Readers" : "Every reader"} of <span className="font-mono">{target}</span>
              {keeps.length ? ` who also read ${andList(keeps)}` : ""} will read this memory, with the{" "}
              {items(preview.item_count)} it draws on, whatever those items' lists say.
            </p>
            <p className="m-0 text-sm">{readersLine(preview, target, keeps)}</p>
            {preview.items.length > 0 && (
              <ul
                className="m-0 max-h-48 list-disc space-y-1 overflow-y-auto pl-5 font-mono text-xs"
                aria-label="Restricted items"
              >
                {preview.items.map((i) => (
                  <li key={i} className="break-all">
                    {i}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        {preview !== null && (
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={() => void confirm()}>
            Publish to {target}
          </BusyButton>
        )}
      </ModalFooter>
    </Modal>
  );
}
