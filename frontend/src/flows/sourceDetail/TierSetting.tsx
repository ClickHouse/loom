import { useEffect, useId, useState } from "react";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import {
  SAVE_TIER,
  TIER_SAVED,
  TIER_STOPS_SYNC,
  type TierCheck,
  sentTier,
  tierLine,
  tierNeedsReason,
  tierStopConfirm,
  tierValue,
} from "../../lib/environmentTiers";
import { humanizeError } from "../../lib/errorWords";
import { listTimeTitle } from "../../lib/format";
import { SOURCE_FIELD_LABELS } from "../../lib/knowledgeSources";
import { requireApplied } from "../../lib/notApplied";
import { TierField } from "../TierField";

/**
 * A source's environment tier as its place's administrator sets it, with the override a
 * namespace admin recorded (its reason, who and when). The field sends `tier` alone ("" takes
 * the deployment's), with the override reason when the tier differs from the deployment's
 * (`check.deployment_tier`) and one is typed, and only when that changes what is stored. The
 * server stores a differing tier without a reason too and stops the source's sync, so such a
 * save asks first, and an answer whose check is `mismatch` says the sync stopped; the details
 * are read again for the check it left. A server a release behind that names the field in
 * `ignored_args` stored nothing: that is shown as not applied.
 */
export function TierSetting({
  org,
  namespace,
  name,
  tier,
  check,
  onSaved,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The source's tier as stored; "" when it takes the deployment's. */
  tier: string;
  /** The source's tier check; absent while neither the source nor the deployment states a tier. */
  check: TierCheck | null | undefined;
  /** The server stored the tier. */
  onSaved: () => void;
}) {
  const id = useId();
  const [picked, setPicked] = useState(() => tierValue(tier));
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // What the last save stored: its check's line when it stopped the sync, else saved.
  const [answered, setAnswered] = useState<{ stopped: string } | null>(null);
  // A reloaded tier replaces what the field shows.
  useEffect(() => setPicked(tierValue(tier)), [tier]);
  const deploymentTier = check?.deployment_tier ?? "";
  const override = check?.state === "override" ? check.override : null;
  const needed = tierNeedsReason(picked, deploymentTier, override);
  const typed = needed ? reason.trim() : "";
  const changed = sentTier(picked) !== tier || !!typed;

  const save = async () => {
    if (!changed) return;
    if (needed && !typed && !(await confirmAction({ ...tierStopConfirm(picked, deploymentTier), danger: true })))
      return;
    setBusy(true);
    setError(null);
    setAnswered(null);
    try {
      const answer = await updateKnowledgeSource({ org, namespace }, name, {
        tier: sentTier(picked),
        ...(typed ? { tier_override_reason: typed } : {}),
      });
      const sent = typed ? ["tier", "tier_override_reason"] : ["tier"];
      requireApplied("knowledge.source.update", answer, sent, { labels: SOURCE_FIELD_LABELS });
      onSaved();
      setReason("");
      setAnswered({ stopped: answer.tier_check?.state === "mismatch" ? tierLine(answer.tier_check) : "" });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-2">
      {override?.reason && (
        <p className="text-sm break-words">
          {`Override reason: ${override.reason}`}
          <span className="block text-xs text-text-muted">{`Recorded by ${override.by} on ${listTimeTitle(override.at)}`}</span>
        </p>
      )}
      <TierField
        id={`${id}tier`}
        value={picked}
        onValue={(value) => {
          setPicked(value);
          setAnswered(null);
        }}
        reason={reason}
        onReason={(value) => {
          setReason(value);
          setAnswered(null);
        }}
        admin
        namespace={namespace}
        deploymentTier={deploymentTier}
        override={override}
        reasonHint={TIER_STOPS_SYNC}
      />
      {!!error && <Alert role="alert" state="danger" text={humanizeError(error)} />}
      {answered?.stopped && <Alert role="alert" state="warning" text={answered.stopped} />}
      <div className="flex items-center gap-3">
        <BusyButton
          type="primary"
          htmlType="button"
          busy={busy}
          aria-disabled={!changed || undefined}
          onClick={() => void save()}
        >
          {SAVE_TIER}
        </BusyButton>
        {answered && !answered.stopped && (
          <span role="status" className="text-sm text-text-muted">
            {TIER_SAVED}
          </span>
        )}
      </div>
    </div>
  );
}
