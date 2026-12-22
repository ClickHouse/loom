import { useEffect, useId, useState } from "react";
import { TextField } from "@clickhouse/click-ui/TextField";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { Alert } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { humanizeError } from "../../lib/errorWords";
import {
  RECHECK_HINT,
  RECHECK_LABEL,
  RECHECK_SAVED,
  SAVE_RECHECK,
  SOURCE_FIELD_LABELS,
} from "../../lib/knowledgeSources";
import { requireApplied } from "../../lib/notApplied";

/** Whole minutes as typed, or null for anything else. */
function typedMinutes(text: string): number | null {
  const value = text.trim();
  return /^\d{1,7}$/.test(value) ? Number(value) : null;
}

/** The field's text for an age in seconds: whole minutes, rounded up. */
const shownMinutes = (seconds: number) => String(Math.ceil(seconds / 60));

/**
 * A per-item source's recheck age as its place's administrator sets it, in whole minutes:
 * the field sends `recheck_after_s` alone, and only when the minutes typed differ from the
 * age stored, which an age that is no whole number of minutes always does.
 * The server holds it to the bound a copy's list is read within and names that bound when
 * it refuses one. A server a release behind that names the field in `ignored_args` stored
 * nothing: that is shown as not applied, never as saved.
 */
export function RecheckAge({
  org,
  namespace,
  name,
  seconds,
  onSaved,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The age as stored, in seconds; 0 when off. */
  seconds: number;
  /** The server stored the age: the seconds sent. */
  onSaved: (seconds: number) => void;
}) {
  const id = useId();
  const [typed, setTyped] = useState(() => shownMinutes(seconds));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [saved, setSaved] = useState(false);
  // A reloaded age replaces what the field shows.
  useEffect(() => setTyped(shownMinutes(seconds)), [seconds]);
  const minutes = typedMinutes(typed);
  const changed = minutes !== null && minutes * 60 !== seconds;

  const save = async () => {
    if (!changed || minutes === null) return;
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const answer = await updateKnowledgeSource({ org, namespace }, name, { recheck_after_s: minutes * 60 });
      requireApplied("knowledge.source.update", answer, ["recheck_after_s"], { labels: SOURCE_FIELD_LABELS });
      onSaved(minutes * 60);
      setSaved(true);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-2">
      <TextField
        id={`${id}age`}
        label={RECHECK_LABEL}
        value={typed}
        inputMode="numeric"
        aria-describedby={`${id}hint`}
        error={minutes === null ? "Type a whole number of minutes." : undefined}
        onChange={(value) => {
          setTyped(value);
          setSaved(false);
        }}
      />
      <p id={`${id}hint`} className="text-xs text-text-muted">
        {RECHECK_HINT}
      </p>
      {!!error && <Alert role="alert" state="danger" text={humanizeError(error)} />}
      <div className="flex items-center gap-3">
        <BusyButton
          type="primary"
          htmlType="button"
          busy={busy}
          aria-disabled={!changed || undefined}
          onClick={() => void save()}
        >
          {SAVE_RECHECK}
        </BusyButton>
        {saved && (
          <span role="status" className="text-sm text-text-muted">
            {RECHECK_SAVED}
          </span>
        )}
      </div>
    </div>
  );
}
