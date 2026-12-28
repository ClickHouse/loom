/** A source's environment tier in its Access section: the override a namespace admin recorded,
 *  the tier sent alone ("" for the deployment's), the reason field and its warning only for
 *  a tier that differs from the deployment's, a save without a reason confirmed first, an
 *  answer that stopped the sync said as an alert, nothing sent for the tier stored, the
 *  server's refusal shown in its words, and a server that ignored the field shown as not
 *  applied. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { ConfirmViewport } from "../../components/ConfirmDialog";
import { SAVE_TIER, TIER_SAVED, TIER_STOPS_SYNC, type TierCheck } from "../../lib/environmentTiers";
import { listTimeTitle } from "../../lib/format";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ROLE_NAMESPACE, roleState } from "../../test/renderAsRoles";
import { act, cleanup, render, screen, within } from "../../test/rtl";
import { TierSetting } from "./TierSetting";

const UPDATE = "/v1/knowledge.source.update";

type Answer = Record<string, unknown> | [number, unknown];
let answers: Answer[];
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path !== UPDATE) return json({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
  const next = answers.shift() ?? { name: "handbook" };
  return Array.isArray(next) ? json({ detail: next[1] }, next[0]) : json(next);
});
/** The bodies sent to the update op, without the dashboard's `consumer`. */
const sent = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === UPDATE)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));
const SOURCE = { org: "dev", namespace: ROLE_NAMESPACE, name: "handbook" };
const AT = "2026-01-02T03:04:05.000Z";
const OVERRIDE = { tier: "staging", deployment_tier: "production", by: "user:ann", at: AT };
const STOPPED = /^Sync stopped: tier staging does not match this production deployment\./;

/** The check of a source of `tier` ("" inherits) on a production deployment. */
function checked(tier: string): TierCheck {
  if (!tier) return { state: "inherited", tier: "production", deployment_tier: "production" };
  return { state: tier === "production" ? "match" : "mismatch", tier, deployment_tier: "production" };
}

function shown(tier = "", check: TierCheck | null = checked(tier)) {
  const onSaved = vi.fn();
  const view = render(
    <>
      <TierSetting org="dev" namespace={ROLE_NAMESPACE} name="handbook" tier={tier} check={check} onSaved={onSaved} />
      <ConfirmViewport />
    </>,
  );
  return { onSaved, ...view };
}

async function pick(label: string) {
  await userEvent.click(screen.getByLabelText("Environment tier"));
  const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await userEvent.click(within(options).getByText(label));
}

async function save() {
  await userEvent.click(screen.getByRole("button", { name: SAVE_TIER }));
  await settle();
}

const reasonField = () => screen.queryByLabelText(/^Override reason/);

beforeEach(() => {
  vi.clearAllMocks();
  answers = [];
  useStore.setState(roleState("admin"));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Environment tier", () => {
  // Fails when the stored override's reason, its actor or its time is not shown to the admin.
  it("shows the override recorded, with who recorded it and when", () => {
    shown("staging", {
      ...checked("staging"),
      state: "override",
      override: { ...OVERRIDE, reason: "kept for a drill" },
    });
    expect(screen.getByText(/^Override reason: kept for a drill/)).toHaveTextContent(
      `Recorded by user:ann on ${listTimeTitle(AT)}`,
    );
    // The stored override covers its pair: no new reason is asked for.
    expect(reasonField()).toBeNull();
  });

  // Fails when the reason field or its warning waits for a save, or shows where no
  // override applies.
  it("shows the reason field and its warning for a tier other than the deployment's", async () => {
    shown();
    expect(reasonField()).toBeNull();
    await pick("Staging");
    expect(reasonField()).toBeInTheDocument();
    expect(screen.getByText(TIER_STOPS_SYNC)).toBeInTheDocument();
    expect(sent()).toEqual([]);
    await pick("Production");
    expect(reasonField()).toBeNull();
    await pick("This deployment's tier");
    expect(reasonField()).toBeNull();
  });

  // Fails when a save that stops the sync is sent unasked, Cancel sends it anyway, or the
  // confirmed save sends anything but the tier.
  it("confirms a save with no reason, and sends the tier alone once confirmed", async () => {
    answers = [{ name: "handbook", tier_check: checked("staging") }];
    const { onSaved } = shown();
    await pick("Staging");
    await userEvent.click(screen.getByRole("button", { name: SAVE_TIER }));
    const confirm = await screen.findByRole("dialog", { name: "Save tier staging without a reason?" });
    expect(confirm).toHaveTextContent("This source stops syncing until its tier matches this production deployment.");
    await userEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    await settle();
    expect(sent()).toEqual([]);

    await userEvent.click(screen.getByRole("button", { name: SAVE_TIER }));
    const again = await screen.findByRole("dialog", { name: "Save tier staging without a reason?" });
    await userEvent.click(within(again).getByRole("button", { name: "Save and stop sync" }));
    await settle();
    expect(sent()).toEqual([{ ...SOURCE, tier: "staging" }]);
    // The answer stopped the sync: an alert says so, and the details are read again.
    expect(screen.getByRole("alert")).toHaveTextContent(STOPPED);
    expect(screen.queryByText(TIER_SAVED)).toBeNull();
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  // Fails when a save with a reason asks first, or leaves the reason out.
  it("sends the tier with the reason typed, with no confirmation", async () => {
    answers = [{ name: "handbook", tier_check: { ...checked("staging"), state: "override", override: OVERRIDE } }];
    const { onSaved } = shown();
    await pick("Staging");
    await userEvent.type(reasonField() as HTMLElement, "kept for a drill");
    await save();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(sent()).toEqual([{ ...SOURCE, tier: "staging", tier_override_reason: "kept for a drill" }]);
    expect(screen.getByRole("status")).toHaveTextContent(TIER_SAVED);
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  // Fails when the deployment's tier is sent as the field's own value.
  it("sends the deployment's tier as empty", async () => {
    shown("staging");
    await pick("This deployment's tier");
    await save();
    expect(sent()).toEqual([{ ...SOURCE, tier: "" }]);
  });

  // Fails when a deployment that sets no tier, where nothing can mismatch, asks for a reason.
  it("asks nothing on a deployment that sets no tier", async () => {
    shown("", null);
    await pick("Development");
    expect(reasonField()).toBeNull();
    await save();
    expect(sent()).toEqual([{ ...SOURCE, tier: "development" }]);
  });

  it("sends nothing for the tier stored", async () => {
    const { onSaved } = shown("production");
    await save();
    expect(sent()).toEqual([]);
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("shows the server's refusal in its words", async () => {
    answers = [[403, { code: "AUTH_INSUFFICIENT", message: "a namespace administrator records a tier override" }]];
    const { onSaved } = shown("staging");
    await userEvent.type(reasonField() as HTMLElement, "drill");
    await save();
    expect(screen.getByRole("alert")).toHaveTextContent(/records a tier override/);
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails when a server a release behind, which stored nothing, reads as saved.
  it("says a server that ignored the tier did not apply it", async () => {
    answers = [{ name: "handbook", ignored_args: ["tier"] }];
    const { onSaved } = shown("", null);
    await pick("Development");
    await save();
    expect(screen.getByRole("alert")).toHaveTextContent(/the environment tier/);
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("has no accessibility violations", async () => {
    const { container } = shown("staging");
    expect(await axeViolations(container)).toEqual([]);
  });
});
