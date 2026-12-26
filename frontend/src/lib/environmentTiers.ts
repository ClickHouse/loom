// A document source's environment tier against the deployment's
// (docs/architecture/security.md#environment-tiers): the words the add form, a source's
// details and its list row show for the server's `tier_check`, and the alert of an add the
// server refused for its tier.
import { ApiError } from "./errors";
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
/** The tier select's line on a live source, which a mismatch stops serving. */
export const LIVE_TIER_HINT =
  "A live source of another tier than this deployment's serves calls only with a namespace admin's override reason, recorded with who gave it and when.";
export const TIER_REASON_LABEL = "Override reason (when the tiers differ)";
export const TIER_REASON_HINT =
  "Only a namespace admin gives it. Used only when this tier differs from the deployment's; kept with the source and shown to the namespace's admins.";
/** Under the reason field of a stored source's tier: an update without one is stored. */
export const TIER_STOPS_SYNC = "Without a reason this source stops syncing until its tier matches this deployment.";
/** In place of the reason field for a person who is no admin of the namespace. */
export const tierAdminOnly = (namespace: string, deploymentTier: string): string =>
  `Only an admin of ${namespace} can record a tier override. Choose tier ${deploymentTier}, or ask an admin.`;
/** The confirmation of a tier saved with no reason, which stops the source's sync. */
export const tierStopConfirm = (tier: string, deploymentTier: string) => ({
  title: `Save tier ${tier} without a reason?`,
  message: `This source stops syncing until its tier matches this ${deploymentTier} deployment.`,
  confirmLabel: "Save and stop sync",
});
export const SAVE_TIER = "Save tier";
/** A held source's list row opens its details, whose Access section sets the tier. */
export const SET_THE_TIER = "Set the tier";
export const TIER_SAVED = "Tier saved.";
/** The longest reason the server stores. */
export const TIER_REASON_CHARS = 500;

/** What a tier line names: a document source, which a mismatch stops syncing, or a live
 *  registration, which a mismatch stops serving. */
export type TierSubject = "source" | "registration";

/** The clause that opens every line of a mismatched tier: what stopped, and the two tiers. */
export function tierMismatch(check: Pick<TierCheck, "tier" | "deployment_tier">, what: TierSubject): string {
  return `${what === "registration" ? "Not serving" : "Sync stopped"}: tier ${check.tier} does not match this ${check.deployment_tier} deployment`;
}

/** One line for a source's tier check; "" for none, or a state this build does not know. */
export function tierLine(check: TierCheck | null | undefined, what: TierSubject = "source"): string {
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
      return `${tierMismatch(check, what)}. Set the tier, or have a namespace admin record an override reason.`;
    default:
      return "";
  }
}

/** Whether the field's value `picked` needs an override reason on a deployment of
 *  `deploymentTier`: a tier of its own that differs from it, unless `override` is the
 *  stored one for that pair, which still holds. None while the deployment's tier is not
 *  known or it sets none: nothing is checked then. */
export function tierNeedsReason(
  picked: string,
  deploymentTier: string | null | undefined,
  override?: TierOverrideView | null,
): boolean {
  if (!deploymentTier || picked === INHERIT || picked === deploymentTier) return false;
  return !(override && override.tier === picked && override.deployment_tier === deploymentTier);
}

/** An add the server refused for a tier that differs from the deployment's (422
 *  `tier_mismatch`): its two tiers and the alert composed from them, never the server's
 *  own words. */
export interface TierRefusal {
  tier: string;
  deploymentTier: string;
  text: string;
}

/** The tier refusal `e` is, or null for any other error. */
export function tierRefusal(e: unknown): TierRefusal | null {
  if (!(e instanceof ApiError) || e.status !== 422 || e.detail.reason !== "tier_mismatch") return null;
  const tier = typeof e.detail.tier === "string" ? e.detail.tier : "";
  const deploymentTier = typeof e.detail.deployment_tier === "string" ? e.detail.deployment_tier : "";
  if (!tier || !deploymentTier) return null;
  return {
    tier,
    deploymentTier,
    text: `This source's tier is ${tier} and this deployment's tier is ${deploymentTier}. Choose tier ${deploymentTier}, or record why it belongs here.`,
  };
}
