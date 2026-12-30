import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import type { NamespaceInfo, ProposalPolicy } from "../api/admin";
import { TeamPromotionEditor } from "./TeamPromotionEditor";
import { CuratorMaintenance } from "./CuratorMaintenance";

const ns: NamespaceInfo = {
  namespace: "team",
  consolidation_enabled: false,
  conflict_threshold: 0.9,
  created_at: "",
  updated_at: "",
  owner_email: "",
  tags: [],
  kind: "memory",
  active: true,
  description: "",
  curator_mode: "findings",
  writer_proposals: "off",
  memory_protection: "off",
  review_policy: "off",
};
const policy: ProposalPolicy = { mode: "manual", min_passes: 3, max_fails: 0, reject_after_fails: 0, promotion: null };
afterEach(cleanup);
it("previews a scoped rule and requires fresh consent after an edit", async () => {
  const user = userEvent.setup();
  const save = vi.fn().mockResolvedValue(undefined);
  render(<TeamPromotionEditor ns={ns} policy={policy} save={save} locked={false} />);
  await user.click(screen.getByRole("button", { name: "Set up publication" }));
  expect(screen.getByText(/3 passed runs/)).toBeVisible();
  const consent = screen.getByRole("checkbox");
  const submit = screen.getByRole("button", { name: "Save publication rule" });
  expect(submit).toBeDisabled();
  await user.click(consent);
  const field = screen.getByLabelText("Required topic tag");
  await user.clear(field);
  await user.type(field, "lesson");
  expect(submit).toBeDisabled();
  await user.click(consent);
  await user.click(submit);
  expect(save).toHaveBeenCalledWith({
    key_prefix: "lessons/",
    topic: "lesson",
    min_contributors: 2,
    min_passes: 3,
  });
});
it("discards edits on cancel and reopens the saved rule without consent", async () => {
  const user = userEvent.setup();
  const promotion = { key_prefix: "ops/", topic: "lesson", min_contributors: 2, min_passes: 4 };
  render(<TeamPromotionEditor ns={ns} policy={{ ...policy, promotion }} save={vi.fn()} locked={false} />);
  const edit = () => user.click(screen.getByRole("button", { name: "Edit rule" }));
  await edit();
  const field = screen.getByLabelText("Required topic tag");
  await user.clear(field);
  await user.type(field, "incident");
  await user.click(screen.getByRole("checkbox"));
  await user.click(screen.getByRole("button", { name: "Cancel edit" }));
  await edit();
  expect(screen.getByLabelText("Required topic tag")).toHaveValue("lesson");
  expect(screen.getByRole("checkbox")).not.toBeChecked();
});
it("explains why a protected team cannot auto-publish", () => {
  render(
    <TeamPromotionEditor ns={{ ...ns, review_policy: "independent" }} policy={policy} save={vi.fn()} locked={false} />,
  );
  expect(screen.getByText(/require a person/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Set up publication" })).toBeDisabled();
});
it("starts maintenance in report-only mode and exports a bounded preview", async () => {
  const user = userEvent.setup();
  render(<CuratorMaintenance org="o" namespace="team" command="loom curator run" />);
  await user.click(screen.getByText(/Build maintenance rules/));
  expect(screen.getByText(/Report only/)).toBeVisible();
  await user.click(screen.getByRole("checkbox", { name: /Demote episodic/ }));
  await user.click(screen.getByRole("button", { name: "Copy maintenance rules" }));
  expect(JSON.parse(await navigator.clipboard.readText())).toMatchObject({
    org: "o",
    namespace: "team",
    actions: ["episodic"],
    key_prefix: "alerts/",
    max_changes: 10,
  });
});

it("holds automatic publication on restricted namespaces", () => {
  render(
    <TeamPromotionEditor ns={{ ...ns, classification: "restricted" }} policy={policy} save={vi.fn()} locked={false} />,
  );
  expect(screen.getByText(/Restricted namespaces require manual review/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Set up publication" })).toBeDisabled();
});
it("withholds invalid rule exports until the prefix fits", async () => {
  const user = userEvent.setup();
  render(<CuratorMaintenance org="o" namespace="team" command="loom curator run" />);
  await user.click(screen.getByText(/Build maintenance rules/));
  const field = screen.getByLabelText("Only change keys starting with");
  await user.clear(field);
  await user.paste("x".repeat(256) + "/");
  expect(screen.getByText(/2–256 characters/)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Copy maintenance rules" })).toBeNull();
});

it.each([
  [1, 2],
  [4, 4],
])("switching a rule with %i contributors to Project lessons requires %i", async (before, after) => {
  const user = userEvent.setup();
  const save = vi.fn().mockResolvedValue(undefined);
  const promotion = { key_prefix: "runbooks/", topic: "runbook", min_contributors: before, min_passes: 4 };
  render(<TeamPromotionEditor ns={ns} policy={{ ...policy, promotion }} save={save} locked={false} />);
  await user.click(screen.getByRole("button", { name: "Edit rule" }));
  await user.click(screen.getByLabelText("Start with"));
  await user.click(await screen.findByText("Project lessons"));
  expect(screen.getByText(/Members enable automatic sharing/)).toHaveTextContent("the tags for team");
  await user.click(screen.getByRole("checkbox"));
  await user.click(screen.getByRole("button", { name: "Save publication rule" }));
  expect(save).toHaveBeenCalledWith({
    key_prefix: "lessons/",
    topic: "project-lesson",
    min_passes: 4,
    min_contributors: after,
  });
});

it("schedules a preview first and requires fresh consent after changing the scope", async () => {
  const user = userEvent.setup();
  const save = vi.fn().mockResolvedValue(undefined);
  render(<CuratorMaintenance org="o" namespace="team" schedule={{ locked: false, hold: null, save }} />);
  await user.click(screen.getByText(/Scheduled maintenance/));
  const preview = () => screen.getByRole("button", { name: "Schedule preview" });
  expect(preview()).toBeDisabled();
  await user.click(screen.getByText("Demote episodic memories"));
  await user.click(preview());
  expect(save).toHaveBeenLastCalledWith(
    expect.objectContaining({ key_prefix: "alerts/", mode: "preview", actions: ["episodic"], max_changes: 10 }),
  );
  const consent = () => screen.getByRole("checkbox", { name: /Allow automatic changes/ });
  await user.click(consent());
  expect(screen.getByText("Enable automatic maintenance")).toBeVisible();
  const field = screen.getByLabelText("Only change keys starting with");
  await user.clear(field);
  await user.paste("tips/");
  expect(consent()).not.toBeChecked();
  expect(preview()).toBeEnabled();
  await user.click(consent());
  await user.click(screen.getByText("Enable automatic maintenance"));
  expect(save).toHaveBeenLastCalledWith(expect.objectContaining({ key_prefix: "tips/", mode: "apply" }));
});

it("pauses the saved rule even when the current edit is invalid", async () => {
  const user = userEvent.setup();
  const save = vi.fn().mockResolvedValue(undefined);
  const rule = {
    mode: "apply" as const,
    key_prefix: "tips/",
    actions: ["pin" as const],
    max_changes: 2,
    expiry_days: 20,
    pin_cap: 3,
    pin_sessions: 5,
    pin_days: 4,
    convert_days: 31,
  };
  render(<CuratorMaintenance org="o" namespace="team" schedule={{ locked: false, hold: null, save, rule }} />);
  await user.click(screen.getByText(/Scheduled maintenance/));
  expect(screen.getByLabelText("Only change keys starting with")).toHaveValue("tips/");
  await user.clear(screen.getByLabelText("Only change keys starting with"));
  await user.click(screen.getByRole("button", { name: "Pause maintenance" }));
  expect(save).toHaveBeenCalledWith({ ...rule, mode: "paused" });
});

it("leaves a hidden invalid pin limit out of the scheduled rule", async () => {
  const user = userEvent.setup();
  const save = vi.fn().mockResolvedValue(undefined);
  render(<CuratorMaintenance org="o" namespace="team" schedule={{ locked: false, hold: null, save }} />);
  await user.click(screen.getByText(/Scheduled maintenance/));
  await user.click(screen.getByText("Reject preference proposals"));
  const pin = screen.getByText("Pin frequently served, verified facts");
  await user.click(pin);
  await user.clear(screen.getByLabelText("Distinct sessions"));
  await user.click(pin);
  await user.click(screen.getByRole("button", { name: "Schedule preview" }));
  expect(save).toHaveBeenCalledWith(expect.objectContaining({ actions: ["reject_preferences"], pin_sessions: 3 }));
});
