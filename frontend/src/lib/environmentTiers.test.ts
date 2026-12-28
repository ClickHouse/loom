/** The words a source's tier check reads as, and the field values the tier controls send. */
import { describe, expect, it } from "vitest";
import { ApiError } from "./errors";
import { INHERIT, sentTier, tierLine, tierNeedsReason, tierRefusal, tierValue } from "./environmentTiers";

const check = (state: string, override?: { by: string; at: string; reason?: string | null }) => ({
  state,
  tier: state === "inherited" ? "production" : "staging",
  deployment_tier: state === "unchecked" ? "" : "production",
  ...(override ? { override: { tier: "staging", deployment_tier: "production", ...override } } : {}),
});

describe("environment tiers", () => {
  // Fails when a state reads as another, or a held source's line names neither tier.
  it("words each check state, and nothing for none or one it does not know", () => {
    expect(tierLine(check("unchecked"))).toBe("Tier staging. This deployment sets no tier, so nothing is checked.");
    expect(tierLine(check("inherited"))).toBe("Takes this deployment's tier (production).");
    expect(tierLine({ state: "match", tier: "production", deployment_tier: "production" })).toBe(
      "Tier production, the same as this deployment's.",
    );
    expect(tierLine(check("mismatch"))).toMatch(
      /^Sync stopped: tier staging does not match this production deployment\./,
    );
    expect(tierLine(check("override", { by: "user:ann", at: "2026-01-02T03:04:05.000Z" }))).toBe(
      "Tier staging on this production deployment, by an override recorded by user:ann on Jan 2, 2026, 03:04 UTC.",
    );
    expect(tierLine(null)).toBe("");
    expect(tierLine(check("later"))).toBe("");
  });

  // Fails when a live registration's held line reads as a sync that stopped.
  it("words a held registration as not serving", () => {
    expect(tierLine(check("mismatch"), "registration")).toMatch(
      /^Not serving: tier staging does not match this production deployment\./,
    );
    expect(tierLine(check("match"), "registration")).toBe(tierLine(check("match")));
  });

  // Fails when a reason is asked for where no override applies, or not asked where one does.
  it("asks a reason only for a tier other than a known deployment tier", () => {
    expect(tierNeedsReason("staging", "production")).toBe(true);
    expect(tierNeedsReason("production", "production")).toBe(false);
    expect(tierNeedsReason(INHERIT, "production")).toBe(false);
    expect(tierNeedsReason("staging", "")).toBe(false);
    const override = { tier: "staging", deployment_tier: "production", by: "user:ann", at: "2026-01-02T03:04:05Z" };
    expect(tierNeedsReason("staging", "production", override)).toBe(false);
    expect(tierNeedsReason("development", "production", override)).toBe(true);
    expect(tierNeedsReason("staging", "development", override)).toBe(true);
  });

  // Fails when the alert repeats the server's text, or another refusal reads as a tier one.
  it("composes a tier refusal's alert from its tiers, whatever the server's text", () => {
    const refused = (detail: Record<string, unknown>, status = 422) =>
      new ApiError({ status, code: "VALIDATION_FAILED", message: "server text", detail });
    const tiers = { reason: "tier_mismatch", tier: "staging", deployment_tier: "production" };
    expect(tierRefusal(refused(tiers))).toEqual({
      tier: "staging",
      deploymentTier: "production",
      text: "This source's tier is staging and this deployment's tier is production. Choose tier production, or record why it belongs here.",
    });
    expect(tierRefusal(refused({ ...tiers, reason: "tier_alone" }))).toBeNull();
    expect(tierRefusal(refused(tiers, 409))).toBeNull();
    expect(tierRefusal(refused({ reason: "tier_mismatch" }))).toBeNull();
    expect(tierRefusal(new Error("tier_mismatch"))).toBeNull();
  });

  // Fails when the deployment's tier is sent as the field's own value, which the server
  // refuses, or a stored tier shows as the deployment's.
  it("sends the deployment's tier as empty and shows an empty one as the deployment's", () => {
    expect(sentTier(INHERIT)).toBe("");
    expect(sentTier("staging")).toBe("staging");
    expect(tierValue("")).toBe(INHERIT);
    expect(tierValue(null)).toBe(INHERIT);
    expect(tierValue("development")).toBe("development");
  });
});
