import { useEffect, useId, useState } from "react";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { Alert } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import {
  INHERIT,
  SAVE_TIER,
  TIER_HINT,
  TIER_LABEL,
  TIER_OPTIONS,
  TIER_REASON_CHARS,
  TIER_REASON_HINT,
  TIER_REASON_LABEL,
  TIER_SAVED,
  sentTier,
  tierValue,
} from "../../lib/environmentTiers";
import { humanizeError } from "../../lib/errorWords";
import { SOURCE_FIELD_LABELS } from "../../lib/knowledgeSources";
import { requireApplied } from "../../lib/notApplied";

/**
 * A source's environment tier as its place's administrator sets it: the field sends `tier`
 * alone ("" takes the deployment's), with the override reason when one is typed, and only
 * when the tier or a reason changes what is stored. The server stores a tier that differs
 * from the deployment's without a reason too, and the source is then held until an admin
 * records one; the details are read again for the check it left. A server a release behind that
 * names the field in `ignored_args` stored nothing: that is shown as not applied.
 */
export function TierSetting({
  org,
  namespace,
  name,
  tier,
  onSaved,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The source's tier as stored; "" when it takes the deployment's. */
  tier: string;
  /** The server stored the tier. */
  onSaved: () => void;
}) {
  const id = useId();
  const [picked, setPicked] = useState(() => tierValue(tier));
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [saved, setSaved] = useState(false);
  // A reloaded tier replaces what the field shows.
  useEffect(() => setPicked(tierValue(tier)), [tier]);
  const typed = reason.trim();
  const own = picked !== INHERIT;
  const changed = sentTier(picked) !== tier || (own && !!typed);

  const save = async () => {
    if (!changed) return;
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const withReason = own && !!typed;
      const answer = await updateKnowledgeSource({ org, namespace }, name, {
        tier: sentTier(picked),
        ...(withReason ? { tier_override_reason: typed } : {}),
      });
      const sent = withReason ? ["tier", "tier_override_reason"] : ["tier"];
      requireApplied("knowledge.source.update", answer, sent, { labels: SOURCE_FIELD_LABELS });
      onSaved();
      setReason("");
      setSaved(true);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-2">
      <Select
        label={TIER_LABEL}
        value={picked}
        options={[...TIER_OPTIONS]}
        aria-describedby={`${id}hint`}
        onSelect={(value) => {
          setPicked(value);
          setSaved(false);
        }}
      />
      <p id={`${id}hint`} className="text-xs text-text-muted">
        {TIER_HINT}
      </p>
      {own && (
        <>
          <TextField
            id={`${id}reason`}
            label={TIER_REASON_LABEL}
            value={reason}
            maxLength={TIER_REASON_CHARS}
            aria-describedby={`${id}reasonhint`}
            onChange={(value) => {
              setReason(value);
              setSaved(false);
            }}
          />
          <p id={`${id}reasonhint`} className="text-xs text-text-muted">
            {TIER_REASON_HINT}
          </p>
        </>
      )}
      {!!error && <Alert role="alert" state="danger" text={humanizeError(error)} />}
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
        {saved && (
          <span role="status" className="text-sm text-text-muted">
            {TIER_SAVED}
          </span>
        )}
      </div>
    </div>
  );
}
