import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { getNamespace, type NamespaceInfo } from "../api";
import { listCopyRules, runCopyRule, setCopyRule, type CopyRuleRun } from "../api/copyRules";
import { useStore } from "../lib/state";
import { cleanup, render, screen, waitFor } from "../test/rtl";
import { ProjectSharing, startProjectSharing } from "./ProjectSharing";

vi.mock("../api", async (original) => ({ ...(await original<typeof import("../api")>()), getNamespace: vi.fn() }));
vi.mock("../api/copyRules", () => ({ listCopyRules: vi.fn(), runCopyRule: vi.fn(), setCopyRule: vi.fn() }));

const team = { org: "acme", namespace: "team" };
const source = "personal-lee";
const subject = "lee";
const preview = { revision: 1, from_namespace: source, matched: 0, truncated: false, dry_run: true } as CopyRuleRun;

beforeEach(() => {
  useStore.setState({
    identity: { ...team, agent: "loom-ui" },
    whoami: { org: "acme", authenticated: true, subject, is_service_account: false },
    myNamespaces: [
      {
        namespace: source,
        role: "admin",
        kind: "memory",
        visibility: "private",
        is_new: false,
        description: "",
        joined_at: null,
      },
    ],
  });
  vi.mocked(getNamespace).mockImplementation(
    async ({ namespace }) =>
      ({
        namespace,
        active: true,
        owner_email: subject,
        own: namespace === source,
        kind: "memory",
        visibility: "private",
        classification: "standard",
      }) as NamespaceInfo,
  );
  vi.mocked(listCopyRules).mockResolvedValue({ rules: [], unattended_runs_enabled: true, project_rule_id: "" });
  vi.mocked(setCopyRule).mockImplementation(async (_, body) => ({
    revised: !body.enabled,
    rule: {
      ...body,
      owner: subject,
      created_at: "",
      updated_at: "",
      readable: true,
      revision: 1,
      schedule: body.enabled ? { live: true, every_hours: 1, revision: 1, consented_at: "" } : null,
    },
  }));
  vi.mocked(runCopyRule).mockResolvedValue(preview);
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ myNamespaces: null, whoami: null });
});

it("keeps the decision private without creating a rule", async () => {
  const close = vi.fn();
  render(<ProjectSharing onClose={close} />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Keep private" }));
  expect(close).toHaveBeenCalledOnce();
  expect(setCopyRule).not.toHaveBeenCalled();
});

it("one decision schedules only this member’s fresh project keys", async () => {
  const close = vi.fn();
  render(<ProjectSharing onClose={close} />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Enable automatic sharing" }));
  await waitFor(() => expect(close).toHaveBeenCalledOnce());
  const [first, last] = vi.mocked(setCopyRule).mock.calls;
  const id = first[1].rule_id;
  expect(id).toMatch(/^project-[0-9a-f]{32}$/);
  expect(first).toEqual([
    team,
    {
      from_namespace: source,
      rule_id: id,
      enabled: false,
      conditions: {
        memory_type: "semantic",
        key_prefix: `lessons/${id}/`,
        tags_all: ["auto-publish", "project-lesson", "project-team:team", "share-with-team"],
        tags_any: ["decision", "gotcha", "investigation", "limit", "runbook"],
      },
    },
  ]);
  expect(runCopyRule).toHaveBeenCalledWith(team, { ruleId: id, limit: 1 });
  expect(last).toEqual([team, { ...first[1], enabled: true, schedule_hours: 1, schedule_revision: 1 }]);
});

it.each([{ matched: 1 }, { matched: null }, { revision: 2 }, { truncated: true }, { from_namespace: "other" }])(
  "leaves a changed or nonempty preview paused (%j)",
  async (changed) => {
    vi.mocked(runCopyRule).mockResolvedValueOnce({ ...preview, ...changed });
    await expect(startProjectSharing(team, source, "project-" + "1".repeat(32))).rejects.toThrow(/preview/);
    expect(setCopyRule).toHaveBeenCalledOnce();
    expect(vi.mocked(setCopyRule).mock.calls[0][1].enabled).toBe(false);
  },
);

it("keeps the offer stable across unrelated list updates and hides it on consent", async () => {
  const listed = { rules: [], unattended_runs_enabled: true, project_rule_id: "" };
  const { rerender } = render(<ProjectSharing listed={listed} />);
  const action = await screen.findByRole("button", { name: "Enable automatic sharing" });
  const reads = vi.mocked(getNamespace).mock.calls.length;
  rerender(<ProjectSharing listed={{ ...listed, rules: [] }} />);
  expect(action).toBeVisible();
  expect(getNamespace).toHaveBeenCalledTimes(reads);
  rerender(<ProjectSharing listed={{ ...listed, project_rule_id: "project-" + "b".repeat(32) }} />);
  expect(action).not.toBeInTheDocument();
});
