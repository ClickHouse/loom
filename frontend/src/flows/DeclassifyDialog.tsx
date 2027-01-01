// Declassify: the dry run of one selection of a target's rows, read on open, then its
// confirm with the dry run's hash. The server selects, counts and refuses; the dialog shows
// its answer. A selection that changed since the dry run is refused, and the dialog reads
// the dry run again for the caller to review. A run with more rows than one call takes is
// declassified in parts, each the run's rows written in a time range. Its reviewed form
// marks one run's Declared complete writes reviewed instead, the same way.
import { useEffect, useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { declassify, type DeclassifyAnswer, type DeclassifyBody, type DeclassifyItem } from "../api/labels";
import { Skeleton } from "../components/Skeleton";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { LoadingSkeleton } from "../components/ui/Loading";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { fmtInt } from "../lib/format";
import { unreadableLabels } from "../lib/labelWords";
import { isoFromLocal } from "../lib/tasks";
import { DateTimeField } from "./TaskDialogFrame";

/** What the dialog declassifies: a target's items or one run's rows, and the
 *  namespaces dropped from their labels; with `reviewed`, the run's Declared complete
 *  writes to mark reviewed. */
export interface DeclassifySelection {
  target: string;
  drop: string[];
  items?: DeclassifyItem[];
  run?: string;
  reviewed?: boolean;
}

export const CHANGED = "The selection changed; review the new count before confirming.";
export const IN_PARTS = "Declassify the run in parts: each part is its rows written in the time range below.";

const changed = (e: unknown) =>
  e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "preview_changed";
const tooLarge = (e: unknown) => e instanceof ApiError && e.code === "SCOPE_TOO_LARGE";

/** When a part of a run's rows was written, as two local times of `datetime-local` fields;
 *  "" for no bound. */
interface Written {
  since: string;
  until: string;
}
const WHOLE_RUN: Written = { since: "", until: "" };

/** The request of `selection`, as a dry run: a run's rows written in `written` when it
 *  bounds them, which the server takes as a filter. */
function bodyOf(s: DeclassifySelection, written: Written = WHOLE_RUN): DeclassifyBody {
  const since = isoFromLocal(written.since);
  const until = isoFromLocal(written.until);
  const bounds = { ...(since ? { since } : {}), ...(until ? { until } : {}) };
  const run = s.run === undefined ? {} : since || until ? { filter: { run: s.run, ...bounds } } : { run: s.run };
  return {
    namespace: s.target,
    ...(s.items?.length ? { items: s.items } : {}),
    ...run,
    ...(s.reviewed ? { reviewed: true } : { drop_namespaces: s.drop }),
    dry_run: true,
  };
}

const rows = (n: number) => `${fmtInt(n)} row${n === 1 ? "" : "s"}`;

/** A confirm's words: the rows it rewrote, and those that changed after its selection was
 *  read, which it left as they were for the next dry run. */
export function doneWords(done: DeclassifyAnswer, target: string): string {
  const left = done.count - done.declassified;
  const declassified = `Declassified ${rows(done.declassified)} in ${target}`;
  return left > 0
    ? `${declassified}; ${rows(left)} changed since and ${left === 1 ? "was" : "were"} left as before`
    : declassified;
}

export function DeclassifyDialog({
  org,
  selection,
  onClose,
  onDone,
}: {
  org: string;
  selection: DeclassifySelection;
  onClose: () => void;
  /** The confirm went through: the lists read again. */
  onDone: () => void;
}) {
  const id = useId();
  const [preview, setPreview] = useState<DeclassifyAnswer | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [note, setNote] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [reads, setReads] = useState(0);
  const reviewed = selection.reviewed === true;
  // The part of a run's rows the dry run selects, and the range typed for the next one.
  const [written, setWritten] = useState(WHOLE_RUN);
  const [draft, setDraft] = useState(WHOLE_RUN);
  const inParts = selection.run !== undefined && !reviewed && (written !== WHOLE_RUN || tooLarge(error));

  useEffect(() => {
    let live = true;
    setPreview(null);
    setError(null);
    declassify(org, bodyOf(selection, written)).then(
      (answer) => live && setPreview(answer),
      (e: unknown) => live && setError(e),
    );
    return () => {
      live = false;
    };
  }, [org, selection, written, reads]);

  const confirm = async () => {
    if (preview === null || busy) return;
    setBusy(true);
    setError(null);
    try {
      const done = await declassify(org, {
        ...bodyOf(selection, written),
        ...(reason.trim() ? { reason: reason.trim() } : {}),
        dry_run: false,
        preview_sha256: preview.preview_sha256,
      });
      toast(
        reviewed ? `Marked ${fmtInt(done.count)} Declared complete writes reviewed` : doneWords(done, selection.target),
      );
      onDone();
      onClose();
    } catch (e) {
      if (changed(e)) {
        setNote(CHANGED);
        setReads((n) => n + 1);
      } else setError(e);
    } finally {
      setBusy(false);
    }
  };

  const title = reviewed ? "Mark reviewed" : "Declassify";
  const nothing = preview !== null && preview.count === 0;
  return (
    <Modal open onOpenChange={(open) => !open && !busy && onClose()} title={title} className="w-full max-w-[640px]">
      <div className="space-y-4">
        {note && <Alert role="status" state="warning" text={note} />}
        {error !== null && (
          <Alert role="alert" state="danger" text={humanizeError(error, { read: preview === null })} />
        )}
        {inParts && (
          <fieldset aria-label="Written" disabled={busy} className="m-0 min-w-0 space-y-2 border-0 p-0">
            <p className="m-0 text-sm">{IN_PARTS}</p>
            <div className="flex flex-wrap items-end gap-x-3 gap-y-1 text-sm">
              <DateTimeField
                id={`${id}since`}
                label="Written from"
                step={1}
                value={draft.since}
                onChange={(since) => setDraft((d) => ({ ...d, since }))}
              />
              <DateTimeField
                id={`${id}until`}
                label="Written before"
                step={1}
                value={draft.until}
                onChange={(until) => setDraft((d) => ({ ...d, until }))}
              />
              <Button
                type="secondary"
                htmlType="button"
                disabled={!draft.since && !draft.until}
                onClick={() => setWritten(draft)}
              >
                Show this part
              </Button>
            </div>
          </fieldset>
        )}
        {preview === null && error === null && (
          <LoadingSkeleton label="Loading the dry run">
            <Skeleton className="h-16 w-full" />
          </LoadingSkeleton>
        )}
        {preview !== null &&
          (reviewed ? (
            <p className="m-0 text-sm">
              {fmtInt(preview.count)} Declared complete write{preview.count === 1 ? "" : "s"} of{" "}
              {selection.run ? `run ${selection.run}` : "no run"} in {selection.target}
            </p>
          ) : (
            <>
              <p className="m-0 text-sm">
                Dropping: <span className="font-mono">{preview.dropped_namespaces.join(", ") || "—"}</span>
              </p>
              <p className="m-0 text-sm">
                {nothing ? "No row matches." : `${rows(preview.count)} of ${selection.target} would be declassified.`}
              </p>
              {preview.titles.length > 0 && (
                <ul className="m-0 max-h-48 list-disc space-y-1 overflow-y-auto pl-5 text-sm" aria-label="Rows">
                  {preview.titles.map((t) => (
                    <li key={`${t.kind}:${t.id}`} className="break-words">
                      {t.title}
                    </li>
                  ))}
                </ul>
              )}
              {preview.titles_truncated && (
                <p className="m-0 text-xs text-text-muted">More rows match than are listed here.</p>
              )}
              {preview.unreadable.map((g) => (
                <p key={g.unreadable_namespaces} className="m-0 text-sm text-text-muted">
                  {rows(g.rows)} with {unreadableLabels(g.unreadable_namespaces)}
                </p>
              ))}
            </>
          ))}
        {preview !== null && !nothing && (
          <TextField
            id={`${id}reason`}
            label="Reason (optional)"
            value={reason}
            onChange={setReason}
            readOnly={busy}
            maxLength={500}
          />
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        {preview !== null && !nothing && (
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={() => void confirm()}>
            {reviewed ? "Mark reviewed" : `Declassify ${rows(preview.count)}`}
          </BusyButton>
        )}
      </ModalFooter>
    </Modal>
  );
}
