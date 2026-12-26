/** The environment tier field: its select's choices, the override reason shown only for a tier
 *  that differs from a known deployment tier and not covered by the stored override, and
 *  the line in its place for a person who is no admin of the namespace. */
import { useState } from "react";
import { afterEach, describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { INHERIT, TIER_REASON_HINT, type TierOverrideView } from "../lib/environmentTiers";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, within } from "../test/rtl";
import { TierField } from "./TierField";

const ONLY_ADMINS = "Only an admin of Acme docs can record a tier override. Choose tier production, or ask an admin.";

function Field({
  admin = true,
  deploymentTier = "production",
  override = null,
  start = INHERIT,
}: {
  admin?: boolean;
  deploymentTier?: string;
  override?: TierOverrideView | null;
  start?: string;
}) {
  const [value, setValue] = useState(start);
  const [reason, setReason] = useState("");
  return (
    <TierField
      id="t"
      value={value}
      onValue={setValue}
      reason={reason}
      onReason={setReason}
      admin={admin}
      namespace="Acme docs"
      deploymentTier={deploymentTier}
      override={override}
    />
  );
}

async function pick(label: string) {
  await userEvent.click(screen.getByLabelText("Environment tier"));
  const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await userEvent.click(within(options).getByText(label));
}

const reasonField = () => screen.queryByLabelText(/^Override reason/);

afterEach(cleanup);

describe("TierField", () => {
  // Fails when a choice is missing, or the deployment's tier is not the first.
  it("offers the deployment's tier and the three tiers", async () => {
    render(<Field />);
    expect(screen.getByLabelText("Environment tier")).toHaveTextContent("This deployment's tier");
    await userEvent.click(screen.getByLabelText("Environment tier"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    for (const label of ["This deployment's tier", "Production", "Staging", "Development"])
      expect(within(options).getByText(label)).toBeInTheDocument();
  });

  // Fails when the reason is asked for a tier that needs none, or not asked for one that does.
  it("shows the reason field for an admin once the tier differs from the deployment's", async () => {
    const { container } = render(<Field />);
    expect(reasonField()).toBeNull();
    await pick("Staging");
    expect(reasonField()).toBeInTheDocument();
    expect(screen.getByText(TIER_REASON_HINT)).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    await pick("Production");
    expect(reasonField()).toBeNull();
  });

  // Fails when a person who cannot record an override is offered the field, which the
  // server would refuse with 403.
  it("tells a person who is no admin who records an override, with no reason field", async () => {
    render(<Field admin={false} />);
    await pick("Development");
    expect(reasonField()).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent(ONLY_ADMINS);
  });

  // Fails when the field asks for a reason before the deployment's tier is known, or on a
  // deployment that sets none, where nothing is checked.
  it("asks nothing while the deployment's tier is not known", async () => {
    render(<Field deploymentTier="" start="staging" admin={false} />);
    expect(reasonField()).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });

  // Fails when the stored override for the picked pair of tiers is asked for again.
  it("asks no reason for the pair the stored override covers", () => {
    const override = { tier: "staging", deployment_tier: "production", by: "user:ann", at: "2026-01-02T03:04:05Z" };
    render(<Field start="staging" override={override} />);
    expect(reasonField()).toBeNull();
  });
});
