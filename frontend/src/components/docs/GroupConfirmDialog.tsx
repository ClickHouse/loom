import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import type { MarkOut } from "../../api/knowledge";
import { CONFIRM_MAX, CONFIRM_NOTE_MAX, confirmSections } from "../../api/livingDocs";
import { docsText } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { notApplied } from "../../lib/notApplied";
import { toast } from "../Toast";
import { Alert, Unavailable } from "../ui";
import { BusyButton } from "../ui/BusyButton";
import { Modal, ModalFooter } from "../ui/Modal";
import { sectionName } from "./MarkCallout";

/** One marked section of a group, in its document. */
export interface GroupItem {
  org: string;
  namespace: string;
  sourceUri: string;
  title: string;
  mark: MarkOut;
}

/** The items by document, at most `CONFIRM_MAX` to a call, each confirm entry with the
 *  commit of its own mark. */
function byDocument(items: readonly GroupItem[]): GroupItem[][] {
  const docs = new Map<string, GroupItem[]>();
  for (const it of items) {
    const key = `${it.namespace}\n${it.sourceUri}`;
    docs.set(key, [...(docs.get(key) ?? []), it]);
  }
  return [...docs.values()].flatMap((doc) =>
    Array.from({ length: Math.ceil(doc.length / CONFIRM_MAX) }, (_, i) =>
      doc.slice(i * CONFIRM_MAX, (i + 1) * CONFIRM_MAX),
    ),
  );
}

/** Why one document's confirm did not close its marks, or "" when it did. */
async function confirmDocument(doc: GroupItem[], note: string): Promise<string> {
  const { org, namespace, sourceUri } = doc[0];
  try {
    const answer = await confirmSections({ org, namespace }, sourceUri, {
      confirm: doc.map((it) => ({ section: it.mark.section, seen_commit: it.mark.latest_commit ?? "" })),
      note,
    });
    const ignored = notApplied(answer, ["confirm"]);
    if (ignored.length) return docsText("ui.not_supported_write", { field: ignored[0] });
    if (answer.confirm_results?.some((r) => r.result === "conflict")) return answer.note || sourceUri;
    return "";
  } catch (e) {
    return errorLine(e);
  }
}

export interface GroupConfirmDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The action's words, which title the dialog and its button. */
  title: string;
  items: readonly GroupItem[];
  /** `needsRole("writer", ns)` for a namespace the caller is known not to write, else null. */
  writerReason: (namespace: string) => string | null;
  onDone: () => void;
}

/**
 * A group confirm: the marked sections it closes, listed first, then one
 * `knowledge.update_metadata` per document with each section's own commit as its
 * `seen_commit`. Only documents the caller may write are sent; the others are named as
 * left out for want of the writer role. A required note goes with every document.
 */
export function GroupConfirmDialog({
  open,
  onOpenChange,
  title,
  items,
  writerReason,
  onDone,
}: GroupConfirmDialogProps) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const writable = items.filter((it) => writerReason(it.namespace) === null);
  const leftOut = [...new Set(items.filter((it) => writerReason(it.namespace) !== null).map((it) => it.title))];

  const submit = async () => {
    if (!note.trim()) {
      setError(docsText("ui.still_accurate.note_required"));
      return;
    }
    setBusy(true);
    setError("");
    const docs = byDocument(writable);
    const failures = (await Promise.all(docs.map((d) => confirmDocument(d, note.trim())))).filter(Boolean);
    setBusy(false);
    const done = docs.length - failures.length;
    if (done) toast(docsText("ui.still_accurate.done_many", { n: String(done) }), "ok");
    if (failures.length) {
      setError(docsText("ui.still_accurate.failed_some", { n: String(failures.length), reason: failures[0] }));
      if (done) onDone();
      return;
    }
    onOpenChange(false);
    onDone();
  };

  return (
    <Modal open={open} onOpenChange={onOpenChange} title={title}>
      <div className="space-y-3 text-sm">
        <p className="m-0">{docsText("ui.still_accurate.text")}</p>
        <p className="m-0">{docsText("ui.still_accurate.sections")}</p>
        <ul className="m-0 list-disc space-y-1 pl-5 text-xs">
          {writable.map((it) => (
            <li key={`${it.namespace}\n${it.sourceUri}\n${it.mark.mark_id}`}>
              <span className="text-text-muted">{it.title}</span> <span>{sectionName(it.mark)}</span>
            </li>
          ))}
        </ul>
        {leftOut.length > 0 && (
          <p className="m-0 text-xs text-text-muted">{docsText("ui.repo.others", { names: leftOut.join(", ") })}</p>
        )}
        <TextAreaField
          id="group-confirm-note"
          label={docsText("ui.still_accurate.note")}
          value={note}
          onChange={setNote}
          rows={3}
          maxLength={CONFIRM_NOTE_MAX}
          disabled={busy}
        />
        {error && <Alert role="alert" state="danger" text={error} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={() => onOpenChange(false)}>
          {docsText("ui.dialog.cancel")}
        </Button>
        <Unavailable reason={writable.length ? null : docsText("ui.repo.none_writable")}>
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={submit}>
            {title}
          </BusyButton>
        </Unavailable>
      </ModalFooter>
    </Modal>
  );
}
