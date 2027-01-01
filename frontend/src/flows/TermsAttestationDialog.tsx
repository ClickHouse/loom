import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import { updateKnowledgeSource } from "../api/knowledgeSources";
import { Alert, fieldError, Unavailable } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { toast } from "../components/Toast";
import { humanizeError } from "../lib/errorWords";
import { utcDate } from "../lib/format";
import { useMounted } from "../lib/hooks";
import {
  type KnowledgeSource,
  ROLLING_DAYS_ATTESTED_MAX,
  ROLLING_DAYS_MAX,
  ROLLING_DEFAULT_DAYS,
  rollingDaysProblem,
  rollingDaysValid,
  termsAttested,
} from "../lib/knowledgeSources";

/** The most characters of an attestation's reference the server takes. */
export const REFERENCE_MAX = 500;

export const RECORD_EFFECT = `The content owner's written permission lifts this source's ${ROLLING_DAYS_MAX}-day limit: Loom keeps its derived copies as it keeps any source's, or for the window Edit items sets, up to ${ROLLING_DAYS_ATTESTED_MAX} days. The audit log keeps the reference; the source keeps when it was recorded.`;
export const CONFIRM_LABEL = "I hold the content owner's written permission";
export const TICK_TO_RECORD = "Tick the confirmation to record";
export const ENTER_REFERENCE = "Enter the permission's reference to record";
export const DAYS_LABEL = "Keep derived copies (days)";

/** What withdrawing does once the source keeps each copy at most `days` days again. */
export function withdrawEffect(days: number): string {
  return `Withdrawing brings back this source's ${ROLLING_DAYS_MAX}-day limit: Loom keeps each derived copy at most ${days} days again, and copies older than that are re-derived or removed within the next ${days} days.`;
}

/** The days field's note on a source whose window is past the limit without the attestation. */
export function daysNote(stored: number): string {
  return `This source keeps copies ${stored} days; without the attestation the most is ${ROLLING_DAYS_MAX}.`;
}

/**
 * An org admin records, on a shared Drive source, the content owner's written permission
 * to keep its copies, or withdraws it (`kind_options.terms_attestation`). The server
 * decides who may: an org admin who also administers the namespace, so a refusal
 * (`org_admin_required` among them) is shown here with the dialog left open. A withdrawal
 * from a source whose window is past the limit sets a window within it in the same update,
 * as the server refuses one that leaves it past.
 */
export function TermsAttestationDialog({
  org,
  namespace,
  source,
  onClose,
  onDone,
}: {
  org: string;
  namespace: string;
  source: Pick<KnowledgeSource, "name" | "kind_options" | "terms_attested_at">;
  onClose: () => void;
  /** The server took the change: the list is read again. */
  onDone: () => void;
}) {
  const mounted = useMounted();
  const attested = termsAttested(source);
  const stored = source.kind_options?.rolling_days;
  const storedDays = typeof stored === "number" ? stored : null;
  // A window past the limit has to come down with the withdrawal.
  const lowers = attested && storedDays !== null && storedDays > ROLLING_DAYS_MAX;
  const [reference, setReference] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [days, setDays] = useState(String(ROLLING_DAYS_MAX));
  const [daysError, setDaysError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const daysShown = lowers && rollingDaysValid(days) ? Number(days) : null;
  const keeps = lowers ? (daysShown ?? ROLLING_DAYS_MAX) : (storedDays ?? ROLLING_DEFAULT_DAYS);
  const why = attested ? null : !reference.trim() ? ENTER_REFERENCE : !confirmed ? TICK_TO_RECORD : null;

  const submit = async () => {
    if (busy || why) return;
    if (lowers && !rollingDaysValid(days)) {
      setDaysError(rollingDaysProblem(false));
      setError(null);
      return;
    }
    const options = attested
      ? { terms_attestation: { reference: "" }, ...(lowers ? { rolling_days: Number(days) } : {}) }
      : { terms_attestation: { reference: reference.trim() } };
    setBusy(true);
    setError(null);
    try {
      await updateKnowledgeSource({ org, namespace }, source.name, { kind_options: options });
      if (!mounted.current) return;
      toast(
        attested
          ? `Withdrew the terms attestation of ${source.name}`
          : `Recorded the terms attestation of ${source.name}`,
        "ok",
      );
      onDone();
      onClose();
    } catch (e) {
      if (mounted.current) setError(humanizeError(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={`Terms attestation · ${source.name}`}
      className="w-full max-w-[520px]"
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          {attested ? (
            <>
              <p className="text-sm">Recorded {utcDate(source.terms_attested_at)}.</p>
              <p className="text-sm text-text-muted">{withdrawEffect(keeps)}</p>
              {lowers && (
                <>
                  <TextField
                    id="terms-days"
                    label={DAYS_LABEL}
                    inputMode="numeric"
                    {...fieldError("terms-days-error", daysError)}
                    aria-describedby={daysError ? "terms-days-error terms-days-note" : "terms-days-note"}
                    value={days}
                    onChange={(value: string) => {
                      setDays(value);
                      setDaysError(null);
                    }}
                    disabled={busy}
                  />
                  <p id="terms-days-note" className="mt-1.5 text-xs text-text-muted">
                    {daysNote(storedDays ?? ROLLING_DAYS_MAX)}
                  </p>
                </>
              )}
            </>
          ) : (
            <>
              <p id="terms-effect" className="text-sm text-text-muted">
                {RECORD_EFFECT}
              </p>
              <TextField
                id="terms-reference"
                label="Reference"
                aria-describedby="terms-reference-help"
                maxLength={REFERENCE_MAX}
                value={reference}
                onChange={setReference}
                disabled={busy}
              />
              <p id="terms-reference-help" className="mt-1.5 text-xs text-text-muted">
                Where the permission is written down, such as a contract or ticket number, in at most {REFERENCE_MAX}{" "}
                characters.
              </p>
              <Checkbox
                label={CONFIRM_LABEL}
                checked={confirmed}
                onCheckedChange={(value) => setConfirmed(value === true)}
                disabled={busy}
              />
            </>
          )}
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Unavailable reason={why}>
            <Button type={attested ? "danger" : "primary"} htmlType="submit" disabled={busy} loading={busy}>
              {attested ? "Withdraw" : "Record"}
            </Button>
          </Unavailable>
        </ModalFooter>
      </form>
    </Modal>
  );
}
