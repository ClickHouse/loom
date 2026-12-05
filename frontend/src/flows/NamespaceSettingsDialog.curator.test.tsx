/** The settings dialog shows and saves a memory namespace's curator mode. A pick is one
 *  register call that carries the mode beside the settings a re-registration would
 *  otherwise reset; no other save sends the mode, so a stored mode this dashboard does not
 *  offer stays. A person's own namespace takes no mode, and the control says so. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, render, screen, within } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import type { MyNamespaceEntry, NamespaceInfo } from "../api";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const WAIT = { timeout: 5000 };
const OFF = "Off";
const FINDINGS = "Findings only, no model";
const PERSONAL = "A person's own namespace is never read by the curator, so it stays off.";

const base: NamespaceInfo = {
  namespace: "team",
  owner_email: "owner@example.com",
  description: "what the team knows",
  tags: ["billing"],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  daily_cost_cap_usd: 5,
  visibility: "public",
  requires_approval: false,
  created_at: "",
  updated_at: "",
};

// The dialog runs on the real namespace clients over a fake `fetch`, so a test reads the
// body the server would receive. `stored` is what namespace.get answers; a register call
// changes what it sent, as the server's row would, and keeps the rest.
let stored: NamespaceInfo;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  const answer = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
  const body = JSON.parse(init.body) as Partial<NamespaceInfo>;
  if (path === "/v1/namespace.get") return answer({ found: true, ...stored });
  if (path !== "/v1/namespace.register") throw new Error(`unexpected call: ${path}`);
  if (body.curator_mode !== undefined) stored = { ...stored, curator_mode: body.curator_mode };
  if (body.requires_approval !== undefined) stored = { ...stored, requires_approval: body.requires_approval };
  return answer({ registered: true, namespace: stored.namespace, updated_at: "" });
});

// The clients are real, so a read or a save is several promise turns: a task later, every
// one of them has run.
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

const registered = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === "/v1/namespace.register")
    .map(([, init]) => JSON.parse(init.body) as Record<string, unknown>);

async function open(info: Partial<NamespaceInfo> = {}, role: MyNamespaceEntry["role"] = "admin") {
  stored = { ...base, ...info };
  useStore.setState({
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles: ["USER"] },
    myNamespaces: [
      {
        namespace: stored.namespace,
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
  });
  render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace={stored.namespace} />);
  await settle();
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
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("NamespaceSettingsDialog curator mode", () => {
  it.each([
    [{}, OFF],
    [{ curator_mode: null }, OFF],
    [{ curator_mode: "off" }, OFF],
    [{ curator_mode: "findings" }, FINDINGS],
  ])("shows the stored mode: %j reads %s", async (info, label) => {
    await open(info);
    const control = screen.getByLabelText("Curator");
    expect(control).toHaveTextContent(label);
    expect(control).toBeEnabled();
    expect(control).toHaveAccessibleDescription(/It calls no model and changes no fact\./);
    expect(control).toHaveAccessibleDescription(/only where the operator of this deployment has turned the curator on/);
  });

  it("saves the mode with the other fields intact", async () => {
    await open({ curator_mode: "off" });
    await pick("Curator", FINDINGS);
    expect(registered()).toHaveLength(1);
    expect(registered()[0]).toMatchObject({
      org: "dev",
      namespace: "team",
      owner_email: "owner@example.com",
      description: "what the team knows",
      tags: ["billing"],
      daily_cost_cap_usd: 5,
      visibility: "public",
      curator_mode: "findings",
    });
    // The dialog shows what the server answers after the save.
    expect(screen.getByLabelText("Curator")).toHaveTextContent(FINDINGS);

    await pick("Curator", OFF);
    expect(registered().map((body) => body["curator_mode"])).toEqual(["findings", "off"]);
    // Picking the stored mode again sends nothing.
    await pick("Curator", OFF);
    expect(registered()).toHaveLength(2);
  });

  it("sends the mode only when the control was changed", async () => {
    await open({ curator_mode: "findings" });
    await userEvent.click(screen.getByLabelText("Require approval for viewer (read-only) joins too"));
    await settle();
    expect(registered()).toHaveLength(1);
    expect(registered()[0]).toMatchObject({ requires_approval: true });
    expect("curator_mode" in registered()[0]).toBe(false);
  });

  it("shows a stored mode it does not offer by its name and keeps it", async () => {
    await open({ curator_mode: "assist" });
    expect(screen.getByLabelText("Curator")).toHaveTextContent("assist");
    // A save of another setting leaves the mode to the server's stored row.
    await userEvent.click(screen.getByLabelText("Require approval for viewer (read-only) joins too"));
    await settle();
    expect("curator_mode" in registered()[0]).toBe(false);
    expect(screen.getByLabelText("Curator")).toHaveTextContent("assist");
    // A pick replaces it.
    await pick("Curator", OFF);
    expect(registered().at(-1)).toMatchObject({ curator_mode: "off" });
  });

  it.each([
    ["the caller's own", { namespace: "personal-alice" }],
    ["one single sign-on made", { namespace: "u-alice-0a1b2c3d" }],
    ["one claimed at signup", { namespace: "alice-notes", owner_email: "alice-notes" }],
  ])("disables the control on a personal namespace and says why: %s", async (_which, info) => {
    await open({ ...info, curator_mode: "off" });
    const control = screen.getByLabelText("Curator");
    expect(control).toBeDisabled();
    expect(control).toHaveTextContent(OFF);
    expect(control).toHaveAccessibleDescription(PERSONAL);
    await userEvent.click(control);
    await settle();
    expect(screen.queryByText(FINDINGS)).toBeNull();
    expect(registered()).toEqual([]);
  });

  it("is locked with the dialog's reason for a caller who may not manage the namespace", async () => {
    await open({ curator_mode: "findings" }, "writer");
    expect(screen.getByTestId("settings-locked")).toHaveTextContent(
      "Needs admin on team. An admin of it can grant that.",
    );
    const control = screen.getByLabelText("Curator");
    expect(control).toBeDisabled();
    expect(control).toHaveTextContent(FINDINGS);
  });

  it.each(["code", "bench"] as const)("shows no control on a %s namespace", async (kind) => {
    await open({ kind });
    expect(screen.getByLabelText("How people join")).toBeInTheDocument();
    expect(screen.queryByLabelText("Curator")).toBeNull();
  });
});
