/**
 * A source row's retention actions, for a namespace admin: stop a pending deletion, and
 * save the retention settings again when Loom couldn't read them (which stops the
 * source's sync until they read). Loaded on first use, behind `lazy()`.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { setSourceRetention } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { momentAhead } from "../lib/format";
import {
  KEEP_PENDING,
  STOP_DELETION,
  STOP_DELETION_TITLE,
  stopDeletionBody,
  typedCounts,
  type PendingChange,
} from "../lib/knowledgeSources";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

/** Stops one pending change: nothing it would delete is deleted, and the values in force
 *  before it stay. The toast is the server's own sentence of what it kept. */
export function StopDeletionDialog({
  org,
  namespace,
  name,
  change,
  onClose,
  onDone,
}: {
  org: string;
  namespace: string;
  name: string;
  change: PendingChange;
  onClose: () => void;
  /** The server answered: the list is read again. */
  onDone: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await setSourceRetention({ org, namespace }, name, { cancel_pending: change.id });
      toast(out.restored || `Stopped the pending deletion of ${name}.`, "ok");
      onDone();
      onClose();
    } catch (e) {
      setError(humanizeError(e));
      // A change that applied or went in the meantime is no longer on the row.
      if (e instanceof ApiError && (e.code === "RESOURCE_NOT_FOUND" || e.detail.reason === "change_applied")) onDone();
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      width={460}
      title={STOP_DELETION_TITLE}
      description={stopDeletionBody(change)}
      footer={
        <>
          <CancelButton label={KEEP_PENDING} disabled={busy} />
          <Button type="primary" htmlType="button" loading={busy} onClick={() => void submit()}>
            {STOP_DELETION}
          </Button>
        </>
      }
    >
      <p className="text-sm">
        {typedCounts(change.by_type, change.documents)} from <span className="font-mono">{name}</span> would be deleted{" "}
        {momentAhead(change.deletes_at)}.
      </p>
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

const SAVE_AGAIN =
  "Save the retention settings again? Loom couldn't read them, so they are saved as 'no retention'. Set the retention you want afterwards.";
const CHANGE_UNREADABLE =
  "Loom couldn't read a pending change of this source. Cancel it? Nothing it would delete is deleted.";

/** The ids a `change_unreadable` refusal names; null for any other error. */
function unreadableIds(e: unknown): string[] | null {
  if (!(e instanceof ApiError) || e.code !== "PRECONDITION_FAILED" || e.detail.reason !== "change_unreadable")
    return null;
  const ids = e.detail.change_ids;
  return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === "string") : [];
}

/** Saves a blocked source's retention again. An unreadable settings row is rewritten as
 *  "no retention", which clears the block; a pending change Loom couldn't read is
 *  cancelled first, one call per id the refusal names, and the save is sent again. */
export function SaveRetentionAgainDialog({
  org,
  namespace,
  name,
  settingsUnreadable,
  onClose,
  onDone,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The row answered `retention_unreadable`: the settings row itself does not read. When
   *  false, what does not read is a pending change. */
  settingsUnreadable: boolean;
  onClose: () => void;
  onDone: () => void;
}) {
  const id = { org, namespace };
  // The unreadable changes, once a refusal named them; null before.
  const [changes, setChanges] = useState<string[] | null>(settingsUnreadable ? null : []);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const finish = (sentence: string) => {
    toast(sentence || `The retention settings of ${name} read again.`, "ok");
    onDone();
    onClose();
  };
  const save = async (): Promise<string> => {
    const out = await setSourceRetention(id, name, {});
    return out.changed ? `Saved the retention settings of ${name} as no retention.` : "";
  };
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      if (changes === null) {
        finish(await save());
        return;
      }
      // The refusal names the ids; a row that did not name them yet asks once.
      let ids = changes;
      if (!ids.length) {
        try {
          const said = await save();
          finish(said);
          return;
        } catch (e) {
          const named = unreadableIds(e);
          if (named === null) throw e;
          ids = named;
        }
      }
      let restored = "";
      for (const changeId of ids)
        restored = (await setSourceRetention(id, name, { cancel_pending: changeId })).restored;
      const said = await save();
      finish(said || restored);
    } catch (e) {
      const named = unreadableIds(e);
      if (named !== null) setChanges(named);
      else setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  const changeStep = changes !== null;
  return (
    <DialogFrame
      open
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      width={460}
      title={changeStep ? "Cancel the unreadable change?" : "Save the retention settings again?"}
      description={changeStep ? CHANGE_UNREADABLE : SAVE_AGAIN}
      footer={
        <>
          <CancelButton label="Not now" disabled={busy} />
          <Button type="primary" htmlType="button" loading={busy} onClick={() => void submit()}>
            {changeStep ? "Cancel the unreadable change" : "Save the retention settings again"}
          </Button>
        </>
      }
    >
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
