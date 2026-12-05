/** The settings dialog shows and saves a memory namespace's proposal policy and its
 *  coverage sweep. Each save is one register call that carries the whole policy (or the
 *  sweep, null included) beside the settings a re-registration would otherwise reset. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, fireEvent, render, screen, within } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { toastError } from "../components/Toast";
import type { MyNamespaceEntry, NamespaceInfo, ProposalPolicy } from "../api";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const WAIT = { timeout: 5000 };
const NEEDS = "Needs admin on team. An admin of it can grant that.";
const PASSES = "Passed graded runs needed";
const FAILS = "Failed graded runs allowed";
// The third count's label follows the mode: it rejects only when rejecting is automatic.
const REJECT_AFTER = "Failed graded runs that reject";
const MARK_AFTER = "Failed graded runs that mark ready to reject";
const NEVER_ACCEPTS = "Loom never accepts a proposal. An admin of this namespace who did not propose it accepts it.";

const base: NamespaceInfo = {
  namespace: "team",
  owner_email: "owner@example.com",
  description: "what the team knows",
  tags: ["billing"],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  daily_cost_cap_usd: 5,
  created_at: "",
  updated_at: "",
};

const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

// The dialog runs on the real namespace clients over a fake `fetch`, so a test reads the
// body the server would receive. `stored` is what namespace.get answers; a register call
// with a policy or a sweep changes it, as the server's row would. `refusal` is the message
// the server refuses the next register call with.
let stored: NamespaceInfo;
let refusal: string | null;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  const answer = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  const body = JSON.parse(init.body) as Partial<NamespaceInfo>;
  if (path === "/v1/namespace.get") return answer({ found: true, ...stored });
  if (path !== "/v1/namespace.register") throw new Error(`unexpected call: ${path}`);
  if (refusal) return answer({ detail: refusal }, 422);
  if (body.proposal_policy !== undefined) stored = { ...stored, proposal_policy: body.proposal_policy };
  if ("coverage_sweep" in body) stored = { ...stored, coverage_sweep: body.coverage_sweep };
  return answer({ registered: true, namespace: "team", updated_at: "" });
});

// The clients are real, so a read or a save is several promise turns: a task later, every
// one of them has run.
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

const registered = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === "/v1/namespace.register")
    .map(([, init]) => JSON.parse(init.body) as NamespaceInfo);

async function open(
  info: Partial<NamespaceInfo> = {},
  role: MyNamespaceEntry["role"] = "admin",
  onOpenChange: (open: boolean) => void = () => undefined,
) {
  stored = { ...base, ...info };
  useStore.setState({
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles: ["USER"] },
    myNamespaces: [grant(role)],
  });
  render(<NamespaceSettingsDialog open onOpenChange={onOpenChange} org="dev" namespace="team" />);
  await settle();
}

const field = (label: string) => {
  const input = screen.getByLabelText(label);
  if (!(input instanceof HTMLInputElement)) throw new Error(`${label} is not an input`);
  return input;
};

async function type(label: string, text: string) {
  const input = field(label);
  input.focus();
  fireEvent.change(input, { target: { value: text } });
  fireEvent.blur(input);
  await settle();
  return input;
}

// Click UI's Select opens its options in a popover dialog, the last one open.
async function pick(label: string, option: string) {
  await userEvent.click(screen.getByLabelText(label));
  const options = (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
  await userEvent.click(await within(options).findByText(option, undefined, WAIT));
  await settle();
}

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  refusal = null;
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("NamespaceSettingsDialog proposal policy", () => {
  it("shows the stored policy", async () => {
    await open({ proposal_policy: { mode: "auto", min_passes: 3, max_fails: 1, reject_after_fails: 4 } });
    expect(field(PASSES)).toHaveValue(3);
    expect(field(FAILS)).toHaveValue(1);
    expect(screen.getByLabelText("Rejecting")).toHaveTextContent("Automatically");
    expect(field(REJECT_AFTER)).toHaveValue(4);
  });

  it("shows the defaults when no policy is stored", async () => {
    await open();
    expect(field(PASSES)).toHaveValue(2);
    expect(field(FAILS)).toHaveValue(0);
    expect(screen.getByLabelText("Rejecting")).toHaveTextContent("By a person only");
    expect(field(MARK_AFTER)).toHaveValue(0);
  });

  it("saves the whole policy with the other settings intact", async () => {
    await open({ proposal_policy: { mode: "auto", min_passes: 3, max_fails: 1, reject_after_fails: 4 } });
    await type(PASSES, "5");
    expect(registered()).toHaveLength(1);
    const body = registered()[0];
    expect(body.proposal_policy).toEqual({ mode: "auto", min_passes: 5, max_fails: 1, reject_after_fails: 4 });
    expect(body).toMatchObject({
      org: "dev",
      namespace: "team",
      owner_email: "owner@example.com",
      description: "what the team knows",
      tags: ["billing"],
      daily_cost_cap_usd: 5,
    });
    // The dialog shows what the server answers after the save.
    expect(field(PASSES)).toHaveValue(5);
  });

  it.each([
    [FAILS, "2", { max_fails: 2 }],
    [REJECT_AFTER, "0", { reject_after_fails: 0 }],
  ])("%s commits on Enter with the rest of the policy", async (label, text, change) => {
    const policy: ProposalPolicy = { mode: "auto", min_passes: 3, max_fails: 1, reject_after_fails: 4 };
    await open({ proposal_policy: policy });
    const input = field(label);
    input.focus();
    fireEvent.change(input, { target: { value: text } });
    fireEvent.keyDown(input, { key: "Enter" });
    await settle();
    expect(registered().map((body) => body.proposal_policy)).toEqual([{ ...policy, ...change }]);
  });

  // The count marks a proposal ready to reject in either mode, so a stored one is never hidden.
  it("shows the reject count in both modes and words it by the mode", async () => {
    await open({ proposal_policy: { mode: "manual", min_passes: 2, max_fails: 5, reject_after_fails: 3 } });
    expect(screen.queryByLabelText(REJECT_AFTER)).toBeNull();
    const marks = field(MARK_AFTER);
    expect(marks).toHaveValue(3);
    expect(marks).toHaveAccessibleDescription(
      "A proposal is marked ready to reject after this many failed graded runs. 0 never marks one.",
    );
    await pick("Rejecting", "Automatically");
    expect(registered().map((body) => body.proposal_policy)).toEqual([
      { mode: "auto", min_passes: 2, max_fails: 5, reject_after_fails: 3 },
    ]);
    expect(screen.queryByLabelText(MARK_AFTER)).toBeNull();
    const rejects = field(REJECT_AFTER);
    expect(rejects).toHaveValue(3);
    expect(rejects).toHaveAccessibleDescription(
      "Reject a proposal after this many failed graded runs. 0 never rejects.",
    );
  });

  it("clears a stored reject count while rejecting is by a person only", async () => {
    await open({ proposal_policy: { mode: "manual", min_passes: 2, max_fails: 0, reject_after_fails: 3 } });
    await type(MARK_AFTER, "0");
    expect(registered().map((body) => body.proposal_policy)).toEqual([
      { mode: "manual", min_passes: 2, max_fails: 0, reject_after_fails: 0 },
    ]);
    expect(field(MARK_AFTER)).toHaveValue(0);
  });

  it.each([
    [PASSES, "0"],
    [PASSES, "1001"],
    [PASSES, "2.5"],
    [PASSES, ""],
    [PASSES, "3"],
    [FAILS, "-1"],
    [FAILS, "1001"],
    [REJECT_AFTER, "-1"],
    [REJECT_AFTER, "1001"],
  ])("a number out of range, partial or unchanged reverts without a request: %s %j", async (label, text) => {
    const policy: ProposalPolicy = { mode: "auto", min_passes: 3, max_fails: 1, reject_after_fails: 4 };
    await open({ proposal_policy: policy });
    const input = await type(label, text);
    expect(registered()).toEqual([]);
    expect(input).toHaveValue(
      policy[label === PASSES ? "min_passes" : label === FAILS ? "max_fails" : "reject_after_fails"],
    );
  });

  it("says that Loom never accepts a proposal", async () => {
    await open({ proposal_policy: { mode: "auto", min_passes: 3, max_fails: 1, reject_after_fails: 4 } });
    const group = screen.getByRole("group", { name: "Proposals" });
    expect(within(group).getByText(NEVER_ACCEPTS)).toBeInTheDocument();
    expect(group).toHaveTextContent("A proposal is marked ready to accept after");
    // No wording under which the policy, or Loom, accepts or decides.
    const text = (group.textContent ?? "").replace(NEVER_ACCEPTS, "");
    expect(text).not.toMatch(/accepts|accepted|accepting|decide/i);
  });

  it("a refused save shows the server's message and returns to the stored value", async () => {
    await open();
    refusal = "this namespace takes no proposal policy";
    const input = await type(PASSES, "7");
    expect(registered()).toHaveLength(1);
    expect(toastError).toHaveBeenCalledWith("Save failed", expect.objectContaining({ message: refusal }));
    expect(input).toHaveValue(2);
  });

  it("Escape restores a typed number before it closes the dialog", async () => {
    const onOpenChange = vi.fn();
    await open({}, "admin", onOpenChange);
    const input = field(PASSES);
    input.focus();
    fireEvent.change(input, { target: { value: "9" } });
    fireEvent.keyDown(input, { key: "Escape" });
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(input).toHaveValue(2);
    fireEvent.blur(input);
    await settle();
    expect(registered()).toEqual([]);
    input.focus();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});

describe("NamespaceSettingsDialog coverage sweep", () => {
  it.each([
    [{ coverage_sweep: true }, "Always"],
    [{ coverage_sweep: false }, "Never"],
    [{ coverage_sweep: null }, "Let Loom decide"],
    [{}, "Let Loom decide"],
  ])("shows the three sweep states: %j reads %s", async (info, label) => {
    await open(info);
    const sweep = screen.getByLabelText("Coverage sweep");
    expect(sweep).toHaveTextContent(label);
    expect(sweep).toHaveAccessibleDescription(/Loom reads the turns no fact came from once more/);
  });

  it("sends null for Let Loom decide, and true and false for the other two", async () => {
    await open({ coverage_sweep: true });
    await pick("Coverage sweep", "Let Loom decide");
    expect(registered()).toHaveLength(1);
    expect("coverage_sweep" in registered()[0]).toBe(true);
    expect(registered()[0].coverage_sweep).toBeNull();
    expect(registered()[0]).toMatchObject({
      owner_email: "owner@example.com",
      tags: ["billing"],
      daily_cost_cap_usd: 5,
    });
    expect(screen.getByLabelText("Coverage sweep")).toHaveTextContent("Let Loom decide");

    await pick("Coverage sweep", "Never");
    expect(registered().at(-1)?.coverage_sweep).toBe(false);
    expect(screen.getByLabelText("Coverage sweep")).toHaveTextContent("Never");

    await pick("Coverage sweep", "Always");
    expect(registered().at(-1)?.coverage_sweep).toBe(true);
    expect(registered()).toHaveLength(3);
  });
});

describe("NamespaceSettingsDialog policy and sweep, by caller and kind", () => {
  it("disables both controls with the reason when the caller may not manage the namespace", async () => {
    await open({ proposal_policy: { mode: "auto", min_passes: 3, max_fails: 1, reject_after_fails: 4 } }, "writer");
    expect(screen.getByTestId("settings-locked")).toHaveTextContent(NEEDS);
    for (const label of [PASSES, FAILS, REJECT_AFTER, "Rejecting", "Coverage sweep"]) {
      expect(screen.getByLabelText(label)).toBeDisabled();
    }
    // The stored values stay in view.
    expect(field(PASSES)).toHaveValue(3);
    expect(screen.getByText(NEVER_ACCEPTS)).toBeInTheDocument();
  });

  it("shows neither control on a repository", async () => {
    await open({ kind: "code", coverage_sweep: true });
    expect(screen.getByLabelText("How people join")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Proposals" })).toBeNull();
    expect(screen.queryByLabelText(PASSES)).toBeNull();
    expect(screen.queryByLabelText("Coverage sweep")).toBeNull();
    expect(screen.queryByText(NEVER_ACCEPTS)).toBeNull();
  });
});
