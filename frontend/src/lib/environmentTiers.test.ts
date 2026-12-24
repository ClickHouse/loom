/** The words a source's tier check reads as, and the field values the tier controls send. */
import { describe, expect, it } from "vitest";
import { INHERIT, sentTier, tierLine, tierValue } from "./environmentTiers";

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
      /^Sync stopped: tier staging doesn't match this production deployment\./,
    );
    expect(tierLine(check("override", { by: "user:ann", at: "2026-01-02T03:04:05.000Z" }))).toBe(
      "Tier staging on this production deployment, by an override recorded by user:ann on Jan 2, 2026, 03:04 UTC.",
    );
    expect(tierLine(null)).toBe("");
    expect(tierLine(check("later"))).toBe("");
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
