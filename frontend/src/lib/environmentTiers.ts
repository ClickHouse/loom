// A document source's environment tier against the deployment's
// (docs/architecture/security.md#environment-tiers): the words the add form, a source's
// details and its list row show for the server's `tier_check`.
import { listTimeTitle } from "./format";

/** `unchecked`: the deployment sets no tier; `inherited`: the source takes the
 *  deployment's; `match`; `override`: a namespace admin recorded an override for this pair
 *  of tiers; `mismatch`: the source does not sync. A later server may send another. */
export type TierState = "unchecked" | "inherited" | "match" | "override" | "mismatch";

export interface TierOverrideView {
  tier: string;
  deployment_tier: string;
  by: string;
  at: string;
  /** Answered to a namespace admin alone. */
  reason?: string | null;
}

export interface TierCheck {
  state: TierState | string;
  /** The source's tier as checked: the deployment's when the source takes it. */
  tier: string;
  deployment_tier: string;
  override?: TierOverrideView | null;
}

/** A tier field's value for "no tier of its own": a Select takes no empty value. */
export const INHERIT = "inherit";

/** A tier field's value for a stored tier ("" takes the deployment's). */
export const tierValue = (tier: string | null | undefined): string => tier || INHERIT;

/** The tier a field's value sends: "" for the deployment's. */
export const sentTier = (value: string): string => (value === INHERIT ? "" : value);

export const TIER_LABEL = "Environment tier";
export const TIER_OPTIONS: readonly { value: string; label: string }[] = [
  { value: INHERIT, label: "This deployment's tier" },
  { value: "production", label: "Production" },
  { value: "staging", label: "Staging" },
  { value: "development", label: "Development" },
];
export const TIER_HINT =
  "A source of another tier than this deployment's syncs only with a namespace admin's override reason, recorded with who gave it and when.";
export const TIER_REASON_LABEL = "Override reason (when the tiers differ)";
export const TIER_REASON_HINT =
  "Only a namespace admin gives it. Used only when this tier differs from the deployment's; kept with the source and shown to the namespace's admins.";
export const SAVE_TIER = "Save tier";
/** A held source's list row opens its details, whose Access section sets the tier. */
export const SET_THE_TIER = "Set the tier";
export const TIER_SAVED = "Tier saved.";
/** The longest reason the server stores. */
export const TIER_REASON_CHARS = 500;

/** One line for a source's tier check; "" for none, or a state this build does not know. */
export function tierLine(check: TierCheck | null | undefined): string {
  if (!check) return "";
  const { tier, deployment_tier: deployment } = check;
  switch (check.state) {
    case "unchecked":
      return `Tier ${tier}. This deployment sets no tier, so nothing is checked.`;
    case "inherited":
      return `Takes this deployment's tier (${deployment}).`;
    case "match":
      return `Tier ${tier}, the same as this deployment's.`;
    case "override": {
      const o = check.override;
      const when = o ? listTimeTitle(o.at) : "";
      const who = o?.by ? ` by ${o.by}${when ? ` on ${when}` : ""}` : "";
      return `Tier ${tier} on this ${deployment} deployment, by an override recorded${who}.`;
    }
    case "mismatch":
      return `Sync stopped: tier ${tier} doesn't match this ${deployment} deployment. Set the tier, or have a namespace admin record an override reason.`;
    default:
      return "";
  }
}
