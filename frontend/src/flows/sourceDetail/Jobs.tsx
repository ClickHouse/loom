import { useEffect, useId, useState } from "react";
import { setSourceDerivation } from "../../api/knowledgeSources";
import { Alert } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { humanizeError } from "../../lib/errorWords";
import {
  DERIVATION_CANCEL_HELP,
  derivationCancelled,
  derivationLine,
  derivationRunning,
  type SourceDerivation,
} from "../../lib/sourceDerivation";

/** What the Jobs section says while the source has no import or retry to show. */
export const JOBS_EMPTY = "No imports or retries for this source yet.";

/** A source's jobs: the backfill a change of its link profile started, which the place's
 *  administrator cancels while it runs and resumes once cancelled. Each change is sent
 *  once and shows the backfill as the server answers it; a refusal shows its words. Empty
 *  while no backfill runs or waits on a resume. */
export function Jobs({
  org,
  namespace,
  name,
  derivation,
  onChanged,
}: {
  org: string;
  namespace: string;
  name: string;
  derivation?: SourceDerivation | null;
  /** The server took a cancel or a resume. */
  onChanged?: (derivation: SourceDerivation) => void;
}) {
  const [shown, setShown] = useState(derivation);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const helpId = useId();
  useEffect(() => setShown(derivation), [derivation]);
  const running = derivationRunning(shown);
  const cancelled = derivationCancelled(shown);
  if (!shown || (!running && !cancelled)) return <p className="text-sm text-text-muted">{JOBS_EMPTY}</p>;
  const action = running ? "cancel" : "resume";
  const send = async () => {
    setBusy(true);
    setError(null);
    try {
      const answer = await setSourceDerivation({ org, namespace }, name, action);
      setShown(answer);
      onChanged?.(answer);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-2">
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1 space-y-0.5">
          <p className="text-sm">{derivationLine(shown)}</p>
          {running && (
            <p id={helpId} className="text-xs text-text-muted">
              {DERIVATION_CANCEL_HELP}
            </p>
          )}
        </div>
        <BusyButton
          type="secondary"
          htmlType="button"
          className="shrink-0"
          busy={busy}
          aria-describedby={running ? helpId : undefined}
          onClick={() => void send()}
        >
          {running ? "Cancel" : "Resume"}
        </BusyButton>
      </div>
      {error !== null && <Alert role="alert" state="danger" text={humanizeError(error)} />}
    </div>
  );
}
