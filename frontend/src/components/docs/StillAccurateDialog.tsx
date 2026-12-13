import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import type { MarkOut } from "../../api/knowledge";
import { CONFIRM_NOTE_MAX, confirmSections } from "../../api/livingDocs";
import { docsText } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { notApplied } from "../../lib/notApplied";
import { declaration, openParts, partLine } from "../../lib/trust";
import { toast } from "../Toast";
import { Alert } from "../ui";
import { BusyButton } from "../ui/BusyButton";
import { Modal, ModalFooter } from "../ui/Modal";

/** The document a confirm is sent for, at the revision the person read. */
export interface ConfirmTarget {
  org: string;
  namespace: string;
  sourceUri: string;
  revision?: number;
}

/** What the dialog confirms: the mark's open parts (Still accurate), or only its missing
 *  anchors, which a confirm stops tracking (Ignore the missing anchors). */
export type ConfirmMode = "confirm" | "ignore";

export interface StillAccurateDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  target: ConfirmTarget;
  mark: MarkOut;
  mode: ConfirmMode;
  /** The mark was closed: the view reads the document again. */
  onConfirmed: () => void;
  /** A conflict: the person reads the document again before confirming. */
  onReload: () => void;
}

/**
 * Still accurate, or Ignore the missing anchors: one section confirm of the mark at the
 * commit the person read (`seen_commit`), with a required note. A confirm closes every open
 * part of the mark, so the dialog lists each one first. A section whose code changed again
 * since is a conflict: nothing is written and the server's note says what changed.
 */
export function StillAccurateDialog({
  open,
  onOpenChange,
  target,
  mark,
  mode,
  onConfirmed,
  onReload,
}: StillAccurateDialogProps) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState("");
  const parts = openParts(mark);
  const title = docsText(mode === "ignore" ? "ui.callout.ignore_missing" : "ui.callout.still_accurate");

  const submit = async () => {
    if (!note.trim()) {
      setError(docsText("ui.still_accurate.note_required"));
      return;
    }
    setBusy(true);
    setError("");
    try {
      const answer = await confirmSections(target, target.sourceUri, {
        confirm: [{ section: mark.section, seen_commit: mark.latest_commit ?? "" }],
        note: note.trim(),
        expected_revision: target.revision,
      });
      const ignored = notApplied(answer, ["confirm"]);
      if (ignored.length) {
        setError(docsText("ui.not_supported_write", { field: ignored[0] }));
        return;
      }
      const conflicted = answer.conflict || answer.confirm_results?.some((r) => r.result === "conflict");
      if (conflicted) {
        setConflict(answer.note || docsText("ui.still_accurate.changed"));
        return;
      }
      toast(docsText("ui.still_accurate.done"), "ok");
      onOpenChange(false);
      onConfirmed();
    } catch (e) {
      setError(errorLine(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal open={open} onOpenChange={onOpenChange} title={title} description={mark.section || undefined}>
      <div className="space-y-3 text-sm">
        {mode === "ignore" ? (
          <p className="m-0">{docsText("ui.ignore.text")}</p>
        ) : (
          <>
            <p className="m-0">{docsText("ui.still_accurate.text")}</p>
            <p className="m-0">{docsText("ui.still_accurate.parts")}</p>
          </>
        )}
        <ul className="m-0 list-disc space-y-1 pl-5 text-xs">
          {parts.map((p) => (
            <li key={p.key}>{mode === "ignore" ? <code>{declaration(p)}</code> : partLine(p)}</li>
          ))}
        </ul>
        <TextAreaField
          id={`still-accurate-note-${mark.mark_id}`}
          label={docsText("ui.still_accurate.note")}
          value={note}
          onChange={setNote}
          rows={3}
          maxLength={CONFIRM_NOTE_MAX}
          disabled={busy || !!conflict}
        />
        {conflict && (
          <Alert
            role="alert"
            state="warning"
            text={
              <span className="flex flex-wrap items-center gap-2">
                <span>{conflict}</span>
                <Button type="secondary" htmlType="button" onClick={onReload}>
                  {docsText("ui.still_accurate.reload")}
                </Button>
              </span>
            }
          />
        )}
        {error && <Alert role="alert" state="danger" text={error} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={() => onOpenChange(false)}>
          {docsText("ui.dialog.cancel")}
        </Button>
        {!conflict && (
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={submit}>
            {title}
          </BusyButton>
        )}
      </ModalFooter>
    </Modal>
  );
}
