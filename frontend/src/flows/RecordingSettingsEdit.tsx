import { useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { updateKnowledgeSource } from "../api/knowledgeSources";
import type { ModalProps } from "../components/ui/Modal";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useMounted } from "../lib/hooks";
import {
  actorScope,
  EDIT_RECORDING_LABEL,
  recordingConfig,
  recordingFormOf,
  recordingProblems,
  recordingRefusal,
  type KnowledgeSource,
  type SetField,
} from "../lib/knowledgeSources";
import { notApplied, notAppliedLine } from "../lib/notApplied";
import { useStore } from "../lib/state";
import { RecordingAttestation } from "./SlackNotice";
import { RecordingFields } from "./SourceRegistrationFields";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

interface Props {
  org: string;
  namespace: string;
  source: KnowledgeSource;
  canManage: boolean;
  onClose: () => void;
  onUpdated: () => void;
  onCloseAutoFocus?: (event: Event) => void;
  /** `confirm` where it opens over the source's details. */
  layer?: ModalProps["layer"];
}

/** A recording update the server answered with the notice: the change reads more people or
 *  days, or shows them to more readers, than the notice given for the source said. */
function noticeAsked(e: unknown): e is ApiError {
  return e instanceof ApiError && e.code === "BAD_CONFIG" && e.detail.reason === "notice_required";
}

/** A recording source's settings, edited by a namespace admin: the add form's fields filled
 *  from its stored config and saved whole as `knowledge.source.update` `config`. Who reads
 *  the copies is shown and never changed. A change the server answers with the notice shows
 *  it, and Save sends the config again with the person's statement that it was given, which
 *  holds for that config alone. */
export function RecordingSettingsEdit({
  org,
  namespace,
  source,
  canManage,
  onClose,
  onUpdated,
  onCloseAutoFocus,
  layer,
}: Props) {
  const mounted = useMounted();
  // An ended session keeps the dialog and its input; a save waits for sign-in.
  const expired = useStore((s) => s.sessionExpired);
  const actor = actorScope(useStore.getState());
  const current = () => mounted.current && actor === actorScope(useStore.getState());
  const allowed = canManage && !expired;
  const running = useRef(false);
  const [stored] = useState(() => recordingFormOf(source.config));
  const [form, setForm] = useState(stored);
  const set: SetField = (key, value) => setForm((f) => ({ ...f, [key]: value }));
  const config = recordingConfig(form);
  const stamp = JSON.stringify(config);
  const changed = stamp !== JSON.stringify(recordingConfig(stored));
  const problems = changed ? recordingProblems(form) : [];
  // The notice the server answered for the config `stamp` names, and whether the person
  // said it was given; another config needs its own.
  const [asked, setAsked] = useState<{ stamp: string; notice: string } | null>(null);
  const [ticked, setTicked] = useState(false);
  const noticed = asked?.stamp === stamp;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    if (!current() || !allowed || running.current || !changed || problems.length || (noticed && !ticked)) return;
    running.current = true;
    setBusy(true);
    setError(null);
    try {
      const sent = noticed ? { ...config, participants_notified: true } : config;
      const out = await updateKnowledgeSource({ org, namespace }, source.name, { config: sent });
      if (!current()) return;
      const missed = notApplied(out, ["config"]);
      if (missed.length) {
        setError(notAppliedLine(missed, { labels: { config: "the settings" } }));
        return;
      }
      onUpdated();
      onClose();
    } catch (e) {
      if (!current()) return;
      if (noticeAsked(e)) {
        setAsked({ stamp, notice: typeof e.detail.notice === "string" ? e.detail.notice : "" });
        setTicked(false);
      } else {
        setError(recordingRefusal(e, form) ?? humanizeError(e));
      }
    } finally {
      running.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <DialogFrame
      open
      layer={layer}
      onCloseAutoFocus={onCloseAutoFocus}
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
      title={`${EDIT_RECORDING_LABEL} · ${source.name}`}
      description="Change whose meetings this source reads, how far back, and what it copies of them."
      footer={
        <>
          <CancelButton disabled={busy} />
          <Button
            type="primary"
            htmlType="button"
            loading={busy}
            disabled={busy || !allowed || !changed || problems.length > 0 || (noticed && !ticked)}
            onClick={() => void save()}
          >
            Save changes
          </Button>
        </>
      }
    >
      {expired ? (
        <ErrorNote>Your session ended: sign in again to save these changes. They stay here.</ErrorNote>
      ) : (
        !canManage && (
          <ErrorNote>You no longer have access to edit this source. Close it and refresh sources.</ErrorNote>
        )
      )}
      <fieldset disabled={busy || !allowed} className="space-y-4" aria-label="Recording settings">
        <RecordingFields form={form} set={set} edit />
      </fieldset>
      {problems.length > 0 && <ErrorNote>{problems.join(" ")}</ErrorNote>}
      {noticed && <RecordingAttestation notice={asked.notice} checked={ticked} onChange={setTicked} disabled={busy} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
