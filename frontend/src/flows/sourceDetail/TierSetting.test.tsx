/** A source's environment tier in its Access section: the tier sent alone, "" for the
 *  deployment's, the override reason only with a tier of the source's own, nothing sent for
 *  the tier stored, the server's refusal shown in its words, and a server that ignored the
 *  field shown as not applied. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { SAVE_TIER, TIER_SAVED } from "../../lib/environmentTiers";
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
  if (path !== UPDATE) return json({ detail: { code: "NOT_FOUND", message: "unknown" } }, 404);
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

function shown(tier = "") {
  const onSaved = vi.fn();
  const view = render(
    <TierSetting org="dev" namespace={ROLE_NAMESPACE} name="handbook" tier={tier} onSaved={onSaved} />,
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
  // Fails when the tier goes with another change, or a reason is sent for no tier.
  it("sends the tier picked alone, then with the reason typed, and says it was saved", async () => {
    const { onSaved } = shown();
    await pick("Staging");
    await save();
    expect(sent()).toEqual([{ ...SOURCE, tier: "staging" }]);
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("status")).toHaveTextContent(TIER_SAVED);
    await userEvent.type(screen.getByLabelText(/^Override reason/), "kept for a drill");
    await save();
    expect(sent()[1]).toEqual({ ...SOURCE, tier: "staging", tier_override_reason: "kept for a drill" });
  });

  // Fails when the deployment's tier is sent as the field's own value, or the reason field
  // is offered where no override applies.
  it("sends the deployment's tier as empty, with no reason field", async () => {
    shown("staging");
    await pick("This deployment's tier");
    expect(screen.queryByLabelText(/^Override reason/)).toBeNull();
    await save();
    expect(sent()).toEqual([{ ...SOURCE, tier: "" }]);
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
    await userEvent.type(screen.getByLabelText(/^Override reason/), "drill");
    await save();
    expect(screen.getByRole("alert")).toHaveTextContent(/records a tier override/);
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails when a server a release behind, which stored nothing, reads as saved.
  it("says a server that ignored the tier did not apply it", async () => {
    answers = [{ name: "handbook", ignored_args: ["tier"] }];
    const { onSaved } = shown();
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
