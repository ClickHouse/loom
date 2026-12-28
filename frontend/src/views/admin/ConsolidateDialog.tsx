import { useCallback, useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  consolidateSources,
  type ConsolidateAnswer,
  type ConsolidateOffer,
  type ConsolidateRetiring,
  type SourceAt,
} from "../../api/knowledgeSources";
import { createGrant } from "../../api/grants";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { humanizeError } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { isOpAbsent } from "../../lib/opAbsent";

const NOT_SERVED = "This server does not consolidate registrations yet. Try again once the upgrade completes.";
// The people the dialog names before it counts the rest.
const NAMED = 20;

const path = (s: SourceAt) => `${s.namespace}/${s.name}`;

/** What the confirm does with one retiring registration, and what it holds. */
function retiringLine(r: ConsolidateRetiring): string {
  const held = `${fmtInt(r.items)} items, ${fmtInt(r.shared)} also in the survivor, ${fmtInt(r.only_here)} only here`;
  const what =
    r.outcome === "keep"
      ? "kept with your reason"
      : r.outcome === "extend"
        ? "kept until the survivor's next listing holds its items, which are added to the survivor's"
        : "retired, with its copies";
  return `${path(r)}: ${held}; ${what}.`;
}

function decisionsLine(r: ConsolidateRetiring): string {
  return `${fmtInt(r.decisions)} decisions mined from its copies; ${fmtInt(r.decisions_kept)} that people confirmed, pinned or recorded an outcome for stay.`;
}

function labelledLine(r: ConsolidateRetiring): string | null {
  if (!r.labelled_rows || r.outcome !== "retire") return null;
  const n = `${fmtInt(r.labelled_rows)}${r.labelled_rows_truncated ? "+" : ""}`;
  return `${n} labelled or kept rows carry an item only it holds: after it retires they are served to nobody and listed for deletion.`;
}

function offerLine(o: ConsolidateOffer): string {
  const opens = o.opens.map((s) => `${s.namespace}/${s.name} (${fmtInt(s.items)} items)`);
  if (o.opens_truncated) opens.push("more");
  const renewals = o.renewal.renewals.length
    ? ` Renews the acknowledgement of ${o.renewal.renewals.map((r) => `${r.namespace}/${r.name}`).join(", ")}.`
    : "";
  return `Grant ${o.subject} reader on ${o.namespace}: keeps ${fmtInt(o.keeps)} reading.${opens.length ? ` Also opens ${opens.join(", ")}.` : ""}${renewals}`;
}

/**
 * Consolidate… from Health → Sources → Duplicates: `survivor` stays and `retiring` retire
 * into it. The dry run runs as the dialog opens and again after each change: who would lose
 * reach, the grants that keep it (each confirmed on its own, then the dry run runs again),
 * what each retiring registration holds and what the confirm does with it. Items only a
 * retiring registration holds are extended into the survivor's, kept with a reason, or left
 * to go with it. The confirm sends the dry run's hash. `onClose` says whether it ran.
 */
export function ConsolidateDialog({
  org,
  survivor,
  retiring,
  onClose,
}: {
  org: string;
  survivor: SourceAt;
  retiring: SourceAt[];
  onClose: (done: boolean) => void;
}) {
  const [extend, setExtend] = useState(false);
  // The reason as typed, and as the dry run last read it: it is read once typing leaves it.
  const [draft, setDraft] = useState("");
  const [reason, setReason] = useState("");
  const [answer, setAnswer] = useState<ConsolidateAnswer | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const keepReason = reason.trim();

  const preview = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      setAnswer(
        await consolidateSources({
          org,
          survivor,
          retiring,
          dry_run: true,
          ...(extend ? { extend: true } : {}),
          ...(keepReason ? { keep_reason: keepReason } : {}),
        }),
      );
    } catch (e) {
      setAnswer(null);
      setError(isOpAbsent(e) ? NOT_SERVED : humanizeError(e));
    } finally {
      setBusy(false);
    }
  }, [org, survivor, retiring, extend, keepReason]);

  useEffect(() => {
    void preview();
  }, [preview]);

  const grant = async (offer: ConsolidateOffer) => {
    setBusy(true);
    setError(null);
    try {
      await createGrant({ org, namespace: offer.namespace }, offer.subject, "viewer", {
        ...(offer.renewal.preview_sha256 ? { previewSha256: offer.renewal.preview_sha256 } : {}),
      });
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
      return;
    }
    await preview();
  };

  const confirm = async () => {
    if (!answer) return;
    const losing = answer.losing_reach.length;
    const ok = await confirmAction({
      title: `Consolidate into ${path(survivor)}?`,
      message: losing
        ? `${fmtInt(losing)}${answer.losing_reach_truncated ? "+" : ""} people stop reading what the retiring copies held. Registrations retired go with their copies.`
        : "Registrations retired go with their copies.",
      confirmLabel: "Consolidate",
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    setError(null);
    try {
      const out = await consolidateSources({
        org,
        survivor,
        retiring,
        dry_run: false,
        preview_sha256: answer.preview_sha256,
        ...(extend ? { extend: true } : {}),
        ...(keepReason ? { keep_reason: keepReason } : {}),
      });
      setAnswer(out);
      setDone(true);
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };

  const onlyHere = answer?.retiring.some((r) => r.only_here > 0) ?? false;
  const losing = answer?.losing_reach ?? [];
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose(done)}
      title="Consolidate registrations"
      className="w-full max-w-[720px]"
    >
      <div className="space-y-4 text-sm">
        <p className="m-0 text-text-muted leading-relaxed">
          {`${path(survivor)} stays. ${retiring.map(path).join(", ")} retire into it once it holds what they hold.`}
        </p>
        {answer && (
          <>
            <section aria-label="Who loses reach" className="space-y-1">
              {losing.length === 0 ? (
                <p className="m-0">No reader of a retiring copy loses reach.</p>
              ) : (
                <p className="m-0">
                  {`${fmtInt(losing.length)}${answer.losing_reach_truncated ? "+" : ""} people would lose reach: ${losing.slice(0, NAMED).join(", ")}${losing.length > NAMED ? ", …" : ""}`}
                </p>
              )}
              {answer.offers.map((o) => (
                <div key={o.subject} className="flex items-start justify-between gap-2">
                  <p className="m-0">{offerLine(o)}</p>
                  <Button type="secondary" htmlType="button" disabled={busy || done} onClick={() => void grant(o)}>
                    Grant
                  </Button>
                </div>
              ))}
            </section>
            <section aria-label="Retiring registrations" className="space-y-2">
              {answer.retiring.map((r) => (
                <div key={path(r)} className="space-y-1">
                  <p className="m-0">{retiringLine(r)}</p>
                  {r.only_here_named.length > 0 && (
                    <p className="m-0 text-text-muted">
                      {`Only here: ${r.only_here_named.slice(0, NAMED).join(", ")}${r.only_here_named_truncated || r.only_here_named.length > NAMED ? ", and more you are not shown" : ""}`}
                    </p>
                  )}
                  <p className="m-0 text-text-muted">{decisionsLine(r)}</p>
                  {labelledLine(r) && <p className="m-0 text-warn">{labelledLine(r)}</p>}
                  {done && <p className="m-0">{r.done ? "Done." : "Waiting for the survivor's next listing."}</p>}
                </div>
              ))}
            </section>
          </>
        )}
        {onlyHere && !done && (
          <section aria-label="Items only a retiring copy holds" className="space-y-2">
            <Checkbox
              label="Add their items to the survivor's"
              checked={extend}
              disabled={busy || !!keepReason}
              onCheckedChange={(v) => setExtend(v === true)}
            />
            <TextField
              label="Or keep them, because"
              value={draft}
              disabled={busy || extend}
              onChange={(v: string) => setDraft(v)}
              onBlur={() => setReason(draft)}
              placeholder="a second permission path"
            />
          </section>
        )}
        {error && <Alert role="alert" state="danger" text={error} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={() => onClose(done)}>
          Close
        </Button>
        <Button type="danger" htmlType="button" disabled={busy || done || !answer} onClick={() => void confirm()}>
          Consolidate
        </Button>
      </ModalFooter>
    </Modal>
  );
}
