import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  TIER_HINT,
  TIER_LABEL,
  TIER_OPTIONS,
  TIER_REASON_CHARS,
  TIER_REASON_HINT,
  TIER_REASON_LABEL,
  tierAdminOnly,
  tierNeedsReason,
  type TierOverrideView,
} from "../lib/environmentTiers";

/**
 * An environment tier select and, once the picked tier differs from the deployment's, its
 * override reason (`tierNeedsReason`). The reason field stays hidden while the deployment's
 * tier is not known: the add form learns it from its check's answer or from a refusal. A
 * person who is no admin of the namespace reads `tierAdminOnly` in its place, so nothing
 * leads them to a refusal.
 */
export function TierField({
  id,
  value,
  onValue,
  reason,
  onReason,
  admin,
  namespace,
  deploymentTier,
  override,
  hint = TIER_HINT,
  reasonHint = TIER_REASON_HINT,
}: {
  /** The prefix of the controls' ids. */
  id: string;
  /** The select's value: `INHERIT` or a tier. */
  value: string;
  onValue: (value: string) => void;
  reason: string;
  onReason: (value: string) => void;
  /** The person administers the namespace: only an admin records an override. */
  admin: boolean;
  /** The namespace's title, which the line for a person who is no admin names. */
  namespace: string;
  /** The deployment's tier; empty while it is not known or the deployment sets none. */
  deploymentTier?: string;
  /** The source's stored override: its pair of tiers needs no new reason. */
  override?: TierOverrideView | null;
  /** The line under the select. */
  hint?: string;
  /** The line under the reason field. */
  reasonHint?: string;
}) {
  const needed = tierNeedsReason(value, deploymentTier, override);
  return (
    <div className="space-y-2">
      <div>
        <Select
          label={TIER_LABEL}
          value={value}
          onSelect={onValue}
          options={[...TIER_OPTIONS]}
          aria-describedby={`${id}-help`}
        />
        <p id={`${id}-help`} className="mt-1 text-xs text-text-muted">
          {hint}
        </p>
      </div>
      {needed && admin && (
        <div>
          <TextField
            id={`${id}-reason`}
            label={TIER_REASON_LABEL}
            value={reason}
            maxLength={TIER_REASON_CHARS}
            onChange={onReason}
            aria-describedby={`${id}-reason-help`}
          />
          <p id={`${id}-reason-help`} className="mt-1 text-xs text-text-muted">
            {reasonHint}
          </p>
        </div>
      )}
      {needed && !admin && deploymentTier && (
        <p className="text-xs text-text-muted" role="status">
          {tierAdminOnly(namespace, deploymentTier)}
        </p>
      )}
    </div>
  );
}
