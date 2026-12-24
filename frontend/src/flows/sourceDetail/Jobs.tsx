import { useEffect, useId, useState } from "react";
import type { Identity } from "../../api";
import { setSourceDerivation } from "../../api/knowledgeSources";
import { Alert } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { humanizeError } from "../../lib/errorWords";
import type { KnowledgeSourceDetail } from "../../lib/knowledgeSources";
import {
  DERIVATION_CANCEL_HELP,
  derivationCancelled,
  derivationLine,
  derivationRunning,
  type SourceDerivation,
} from "../../lib/sourceDerivation";
import { ArchiveImportJob } from "./ArchiveImportJob";

/** What the Jobs section says while the source has no import or retry to show. */
export const JOBS_EMPTY = "No imports or retries for this source yet.";
/** A server from before history imports answers no job list. */
export const IMPORTS_NOT_REPORTED = "This server does not report history imports yet. Try again after the upgrade.";

/** The kinds whose platform's workspace export a source imports. */
const IMPORTS_HISTORY = new Set(["slack"]);

/** A source's imports and retries: the backfill a change of its link profile started, while
 *  it runs or waits on a resume, and a chat source's history imports, drawn only when it has
 *  one; the empty line only while no part of the section shows anything. */
export function Jobs({
  place,
  detail,
  reload,
  onChanged,
  onDerivation,
}: {
  place: Pick<Identity, "org" | "namespace">;
  detail: KnowledgeSourceDetail;
  /** Reads the details again. */
  reload: () => void;
  /** The server took a history import's stop or undo. */
  onChanged: () => void;
  /** The server took a backfill's cancel or resume. */
  onDerivation: (derivation: SourceDerivation) => void;
}) {
  const backfill = derivationRunning(detail.derivation) || derivationCancelled(detail.derivation);
  const jobs = IMPORTS_HISTORY.has(detail.kind) ? detail.archive_imports : [];
  if (!backfill && jobs?.length === 0) return <p className="text-sm text-text-muted">{JOBS_EMPTY}</p>;
  return (
    <div className="space-y-4">
      {backfill && (
        <Backfill place={place} name={detail.name} derivation={detail.derivation} onChanged={onDerivation} />
      )}
      {jobs === undefined ? (
        <p className="text-sm text-text-muted">{IMPORTS_NOT_REPORTED}</p>
      ) : (
        jobs.length > 0 && (
          <ArchiveImportJob place={place} source={detail.name} jobs={jobs} reload={reload} onChanged={onChanged} />
        )
      )}
    </div>
  );
}

/** The backfill a change of the source's link profile started, which the place's
 *  administrator cancels while it runs and resumes once cancelled. Each change is sent
 *  once and shows the backfill as the server answers it; a refusal shows its words. */
function Backfill({
  place,
  name,
  derivation,
  onChanged,
}: {
  place: Pick<Identity, "org" | "namespace">;
  name: string;
  derivation?: SourceDerivation | null;
  /** The server took a cancel or a resume. */
  onChanged: (derivation: SourceDerivation) => void;
}) {
  const [shown, setShown] = useState(derivation);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const helpId = useId();
  useEffect(() => setShown(derivation), [derivation]);
  const running = derivationRunning(shown);
  const cancelled = derivationCancelled(shown);
  if (!shown || (!running && !cancelled)) return null;
  const action = running ? "cancel" : "resume";
  const send = async () => {
    setBusy(true);
    setError(null);
    try {
      const answer = await setSourceDerivation(place, name, action);
      setShown(answer);
      onChanged(answer);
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
