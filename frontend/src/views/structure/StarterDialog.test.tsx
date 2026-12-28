/**
 * Settings → Structure → More → Add starter vocabulary: the starters listed, the one picked
 * planned and shown with a tick per term, Add and its failures, and at the org scope the
 * reach above the table and its confirm before Add.
 */
import { useState } from "react";
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  applyOntology,
  listStarters,
  ORG_LAYER,
  type OntologyApplied,
  type OntologyEntry,
  type OntologyPlan,
  type OntologyStarter,
  type PlanRow,
  planOntology,
} from "../../api/structure";
import * as ConfirmDialog from "../../components/ConfirmDialog";
import { keepFocusThroughLoading } from "../../lib/clickUiFixes";
import { ApiError, LOST_CONNECTION } from "../../lib/errors";
import { wait } from "../../lib/wait";
import { axeViolations } from "../../test/axe";
import { planSummary } from "./ReviewTable";
import { StarterDialog, newerLines } from "./StarterDialog";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  listStarters: vi.fn(),
  planOntology: vi.fn(),
  applyOntology: vi.fn(),
}));
vi.mock("../../lib/wait", () => ({ wait: vi.fn(() => Promise.resolve()) }));

const scope = { org: "acme", namespace: "billing" };
const ORG = { org: "acme", namespace: ORG_LAYER };
const SHA = "a".repeat(64);

const starterTerm = (name: string) => ({
  kind: "entity_type" as const,
  name,
  description: "",
  aliases: [],
  follow: "" as const,
});
const ENGINEERING: OntologyStarter = {
  name: "engineering",
  version: 1,
  latest: 1,
  title: "Engineering",
  summary: "Services, libraries, APIs, datastores, teams, incidents and decisions, with ownership and dependencies",
  terms: ["service", "library", "team", "incident"].map(starterTerm),
};
const CUSTOMER: OntologyStarter = {
  name: "customer",
  version: 1,
  latest: 1,
  title: "Customer",
  summary: "Accounts, contacts, tickets, products, subscriptions, deals and policies",
  terms: ["account", "ticket"].map(starterTerm),
};

const row = (name: string, action: PlanRow["action"], extra: Partial<PlanRow> = {}): PlanRow => ({
  kind: "entity_type",
  name,
  action,
  sha256: SHA,
  ...extra,
});
const REFUSED = row("incident", "refused", {
  refusal: { reason: "alias_taken", field: "aliases", text: "Not applied: its alias outage is taken." },
});

function plan(rows: PlanRow[], extra: Partial<OntologyPlan> = {}): OntologyPlan {
  return {
    rows,
    totals: {},
    plan_sha256: SHA,
    expect: rows.map((r) => ({ kind: r.kind, name: r.name, sha256: r.sha256 })),
    types_accepted: 0,
    offered_per_input: 20,
    version: "engineering@1",
    ...extra,
  };
}

// What a server a release behind answers a call with `starter`: it ignores the field and
// requires `document`.
const OLDER = new ApiError({
  status: 422,
  code: "VALIDATION_FAILED",
  message: "Input validation failed",
  detail: {
    code: "VALIDATION_FAILED",
    message: "Input validation failed",
    errors: [{ type: "missing", loc: ["document"], msg: "Field required" }],
    ignored_args: ["starter"],
  },
});
const UNSUPPORTED = "This server does not support starter vocabularies yet; try again after its upgrade.";
const BUSY = new ApiError({ status: 429, code: "RATE_LIMITED", detail: { retry_after_s: 3 } });
const PENDING = "Pending (extraction uses them once accepted)";
const REACH = {
  namespaces: 14,
  copied: { total: 1, names: [{ namespace: "payments", can_open: true }] },
  hidden: { total: 0, names: [] },
  lines: ["Copied in payments.", "Extraction offers it in 13 namespaces."],
};

const entry = (name: string, source = ""): OntologyEntry =>
  ({ kind: "entity_type", name, status: "accepted", source }) as OntologyEntry;

function show(applyReason: string | null = null, entries: OntologyEntry[] = [], at = scope) {
  const onApplied = vi.fn();
  const onClose = vi.fn();
  render(
    <>
      <StarterDialog scope={at} entries={entries} applyReason={applyReason} onApplied={onApplied} onClose={onClose} />
      <ConfirmDialog.ConfirmViewport />
    </>,
  );
  return { onApplied, onClose };
}

async function pick(label: RegExp) {
  await userEvent.click(await screen.findByRole("radio", { name: label }));
  await screen.findByRole("table");
}

beforeEach(() => keepFocusThroughLoading());

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe("StarterDialog", () => {
  it("lists each starter's latest version with its words and plans the one picked", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING, CUSTOMER]);
    vi.mocked(planOntology).mockResolvedValue(
      plan([row("service", "add", { type_delta: 1 }), row("team", "kept")], {
        first_types: "billing has no entity types yet: after this, extraction types entities and steers verbs.",
      }),
    );
    show();
    const option = await screen.findByRole("radio", {
      name: "Engineering: services, libraries, APIs, datastores, teams, incidents and decisions, with ownership and dependencies (4 terms)",
    });
    expect(screen.getByRole("radio", { name: /^Customer: accounts/ })).toBeInTheDocument();
    expect(listStarters).toHaveBeenCalledWith("acme");
    await userEvent.click(option);
    await screen.findByRole("table");
    expect(planOntology).toHaveBeenCalledWith(scope, { starter: "engineering@1", status: "accepted" });
    expect(screen.getByText(/^billing has no entity types yet/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add 1 term" })).toBeInTheDocument();
    expect(await axeViolations(screen.getByRole("dialog"))).toEqual([]);
  });

  // Fails when a refused term is ticked, so the primary is held back, or is sent in `only`.
  it("leaves a refused term unticked and locked and adds the ticked terms with only", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    const planned = plan([row("service", "add"), row("library", "add"), row("team", "add"), REFUSED]);
    vi.mocked(planOntology).mockResolvedValue(planned);
    vi.mocked(applyOntology).mockResolvedValue({
      ...plan([]),
      applied: { written: 2, skipped: [], starter: "engineering@1" },
    });
    const { onApplied, onClose } = show();
    await pick(/^Engineering/);
    const refused = screen.getByRole("checkbox", { name: "Add incident" });
    expect(refused).not.toBeChecked();
    expect(refused).toBeDisabled();
    await userEvent.click(screen.getByRole("checkbox", { name: "Add library" }));
    const add = screen.getByRole("button", { name: "Add 2 terms" });
    expect(add).not.toHaveAttribute("aria-disabled");
    await userEvent.click(add);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent).toEqual({
      starter: "engineering@1",
      status: "accepted",
      only: [
        { kind: "entity_type", name: "service" },
        { kind: "entity_type", name: "team" },
      ],
    });
    expect(expected).toEqual(planned.expect);
    expect(onApplied).toHaveBeenCalledWith(
      "Added 2 terms from engineering@1. Extraction uses them within a minute; agents are told nothing new until a term has usage notes.",
    );
  });

  // Fails when "1 refused: show it" leaves the table unfiltered or the focus on the button,
  // where a keyboard or screen reader user hears nothing change.
  it("applies the Refused chip and focuses the first refused row from the footer", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    vi.mocked(planOntology).mockResolvedValue(plan([row("service", "add"), REFUSED]));
    show();
    await pick(/^Engineering/);
    await userEvent.click(screen.getByRole("button", { name: "1 refused: show it" }));
    expect(screen.getByRole("button", { name: /^Refused,/ })).toHaveAttribute("aria-pressed", "true");
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows.map((r) => r.getAttribute("data-row"))).toEqual(["entity_type/incident"]);
    await waitFor(() => expect(rows[0]).toHaveFocus());
    expect(await axeViolations(screen.getByRole("dialog"))).toEqual([]);
  });

  it("plans again when Add as changes and says so after a pending apply", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    const planned = plan([row("service", "add"), row("team", "add")]);
    vi.mocked(planOntology).mockResolvedValue(planned);
    vi.mocked(applyOntology).mockResolvedValue({ ...planned, applied: { written: 2, skipped: [] } });
    const { onApplied } = show();
    await pick(/^Engineering/);
    await userEvent.click(screen.getByRole("radio", { name: PENDING }));
    await waitFor(() =>
      expect(planOntology).toHaveBeenLastCalledWith(scope, { starter: "engineering@1", status: "pending" }),
    );
    await userEvent.click(await screen.findByRole("button", { name: "Add 2 terms" }));
    await waitFor(() =>
      expect(onApplied).toHaveBeenCalledWith(
        "Added 2 terms from engineering@1; extraction uses them once they are accepted.",
      ),
    );
    expect(vi.mocked(applyOntology).mock.calls[0][1].status).toBe("pending");
  });

  // Fails when a seed relation, which Pending writes accepted, is counted as pending.
  it("counts only the starter's own terms as pending after a pending apply", async () => {
    const follow = row("caused_by", "add", {
      kind: "relation_verb",
      fields: [{ field: "layer", result: "follow" }],
    });
    const pendingApply = async (rows: PlanRow[]) => {
      const planned = plan(rows);
      vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
      vi.mocked(planOntology).mockResolvedValue(planned);
      vi.mocked(applyOntology).mockResolvedValue({ ...planned, applied: { written: rows.length, skipped: [] } });
      const { onApplied } = show();
      await pick(/^Engineering/);
      await userEvent.click(screen.getByRole("radio", { name: PENDING }));
      await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
      await userEvent.click(await screen.findByRole("button", { name: /^Add \d+ terms?$/ }));
      await waitFor(() => expect(onApplied).toHaveBeenCalled());
      const [said] = onApplied.mock.calls[0];
      cleanup();
      vi.clearAllMocks();
      return said;
    };
    expect(await pendingApply([follow])).toBe(
      "Added 1 term from engineering@1. Extraction uses it within a minute; agents are told nothing new until a term has usage notes.",
    );
    expect(await pendingApply([row("service", "add"), follow])).toBe(
      "Added 2 terms from engineering@1; 1 of them is pending, and extraction uses it once it is accepted.",
    );
    expect(await pendingApply([row("service", "add"), row("team", "add"), follow])).toBe(
      "Added 3 terms from engineering@1; 2 of them are pending, and extraction uses those once they are accepted.",
    );
  });

  // Fails when a pick or Add as moves the focus to the summary, out of the radio group, so
  // an arrow key, which checks the next starter, cannot browse them in place; or when the
  // focus stays on the Retry button the plan removes.
  it("leaves the focus on the radio picked and moves it to the summary after a Retry", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING, CUSTOMER]);
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([row("service", "add")]))
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL" }))
      .mockResolvedValue(plan([row("account", "add")], { version: "customer@1" }));
    const frame = () => new Promise((resolve) => requestAnimationFrame(resolve));
    show();
    const engineering = await screen.findByRole("radio", { name: /^Engineering/ });
    await userEvent.click(engineering);
    await screen.findByRole("table");
    await frame();
    expect(engineering).toHaveFocus();
    // held down: Radix moves the focus a tick after the key and checks the option it lands
    // on only while an arrow key is down
    await userEvent.keyboard("{ArrowDown>}");
    const retry = await screen.findByRole("button", { name: "Retry" });
    await userEvent.keyboard("{/ArrowDown}");
    expect(planOntology).toHaveBeenLastCalledWith(scope, { starter: "customer@1", status: "accepted" });
    expect(screen.getByRole("radio", { name: /^Customer/ })).toHaveFocus();
    await userEvent.click(retry);
    await waitFor(() => expect(screen.getByText("Add 1 · Refused 0 · 0 same.")).toHaveFocus());
    const pending = screen.getByRole("radio", { name: PENDING });
    await userEvent.click(pending);
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(4));
    await frame();
    expect(pending).toHaveFocus();
  });

  // Fails when the plan of the other Add as is still shown while its re-plan runs or after
  // it failed, so Add writes the new status under rows and a first-types line that read the
  // old one.
  it("shows no Add or first-types line until the plan of a new Add as answers", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    const first = "billing has no entity types yet: after this, extraction types entities and steers verbs.";
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([row("service", "add", { type_delta: 1 })], { first_types: first }))
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL" }));
    show();
    await pick(/^Engineering/);
    expect(screen.getByText(first)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("radio", { name: PENDING }));
    expect(await screen.findByText("Could not check the starter vocabulary.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add 1 term" })).toBeNull();
    expect(screen.queryByText(first)).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails when an earlier plan answering last replaces the table, so Add sends one starter
  // with another's terms and digests.
  it("shows only the answer to the latest plan when an earlier one answers last", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING, CUSTOMER]);
    let answerEngineering: (p: OntologyPlan) => void = () => {};
    const customer = plan([row("account", "add")], { version: "customer@1" });
    vi.mocked(planOntology)
      .mockReturnValueOnce(new Promise((resolve) => (answerEngineering = resolve)))
      .mockResolvedValueOnce(customer);
    vi.mocked(applyOntology).mockResolvedValue({ ...customer, applied: { written: 1, skipped: [] } });
    const { onApplied } = show();
    await userEvent.click(await screen.findByRole("radio", { name: /^Engineering/ }));
    await userEvent.click(screen.getByRole("radio", { name: /^Customer/ }));
    await screen.findByRole("checkbox", { name: "Add account" });
    await act(async () => answerEngineering(plan([row("service", "add"), row("team", "add")])));
    expect(screen.queryByRole("checkbox", { name: "Add service" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Add 1 term" }));
    await waitFor(() => expect(onApplied).toHaveBeenCalled());
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent).toEqual({
      starter: "customer@1",
      status: "accepted",
      only: [{ kind: "entity_type", name: "account" }],
    });
    expect(expected).toEqual(customer.expect);
  });

  // Fails when a pick, an Add as or a tick can change the dialog while Add runs, which then
  // shows another plan than the one sent, or when a late failure moves the focus.
  it("holds the picks and the ticks while Add runs, and leaves the focus where it was when Add fails late", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING, CUSTOMER]);
    vi.mocked(planOntology).mockResolvedValue(plan([row("service", "add"), row("team", "add")]));
    let fail: (reason: ApiError) => void = () => {};
    vi.mocked(applyOntology).mockReturnValueOnce(new Promise((_, reject) => (fail = reject)));
    show();
    await pick(/^Engineering/);
    await userEvent.click(screen.getByRole("button", { name: "Add 2 terms" }));
    expect(screen.getByRole("radio", { name: /^Customer/ })).toBeDisabled();
    expect(screen.getByRole("radio", { name: PENDING })).toBeDisabled();
    const team = screen.getByRole("checkbox", { name: "Add team" });
    expect(team).toBeDisabled();
    await userEvent.click(team);
    expect(team).toBeChecked();
    const chip = screen.getByRole("button", { name: "Add, 2 terms" });
    chip.focus();

    await act(async () => fail(new ApiError({ status: 500, code: "INTERNAL" })));
    expect(await screen.findByText("Could not add the starter vocabulary.")).toBeInTheDocument();
    expect(chip).toHaveFocus();
    expect(team).toBeEnabled();
    expect(planOntology).toHaveBeenCalledTimes(1);
    expect(applyOntology).toHaveBeenCalledTimes(1);
  });

  // Fails when the first-types line reads the plan rather than the ticked rows, so it
  // promises a first entity type that Add no longer writes.
  it("shows the first-types line only while a ticked term adds the first entity type", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    const first = "billing has no entity types yet: after this, extraction types entities and steers verbs.";
    vi.mocked(planOntology).mockResolvedValue(
      plan([row("service", "add", { type_delta: 1 }), row("owns", "add", { kind: "relation_verb" })], {
        first_types: first,
      }),
    );
    show();
    await pick(/^Engineering/);
    expect(screen.getByText(first)).toBeInTheDocument();
    const service = screen.getByRole("checkbox", { name: "Add service" });
    await userEvent.click(service);
    expect(screen.queryByText(first)).toBeNull();
    expect(screen.getByRole("button", { name: "Add 1 term" })).toBeInTheDocument();
    await userEvent.click(service);
    expect(screen.getByText(first)).toBeInTheDocument();
  });

  // Fails when the types warning counts a type the ticks leave out.
  it("warns of more types than extraction offers only for the ticked terms", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    vi.mocked(planOntology).mockResolvedValue(
      plan([row("service", "add", { type_delta: 1 }), row("team", "add", { type_delta: 1 })], {
        types_accepted: 19,
      }),
    );
    show();
    await pick(/^Engineering/);
    const warning =
      "After this, billing accepts 21 types; extraction offers 20 per input, those the input names first.";
    expect(screen.getByText(warning)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox", { name: "Add team" }));
    expect(screen.queryByText(/^After this, billing accepts/)).toBeNull();
  });

  // Fails when a server a release behind, which ignores `starter` and requires `document`,
  // reads as a plan or an apply that failed, though the list answered from a newer server.
  it("names a server without starters when the plan or the apply reaches one", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    vi.mocked(planOntology).mockRejectedValueOnce(OLDER);
    show();
    await userEvent.click(await screen.findByRole("radio", { name: /^Engineering/ }));
    expect(await screen.findByText(UNSUPPORTED)).toBeInTheDocument();
    expect(screen.queryByText("Could not check the starter vocabulary.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    cleanup();
    vi.mocked(planOntology).mockResolvedValue(plan([row("service", "add")]));
    vi.mocked(applyOntology).mockRejectedValueOnce(OLDER);
    show();
    await pick(/^Engineering/);
    await userEvent.click(screen.getByRole("button", { name: "Add 1 term" }));
    expect(await screen.findByText(UNSUPPORTED)).toBeInTheDocument();
    expect(screen.queryByText("Could not add the starter vocabulary.")).toBeNull();
  });

  // Fails when a term refused only at Add shows the server's words, which name controls
  // the dialog has not, or leaves the row ticked so the next Add meets the same refusal.
  it("puts a term the apply refuses back in the table, unticked and locked", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    const planned = plan([row("service", "add"), row("incident", "add")]);
    vi.mocked(planOntology).mockResolvedValue(planned);
    const now = { ...REFUSED, sha256: "b".repeat(64) };
    vi.mocked(applyOntology)
      .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [now] } }))
      .mockResolvedValueOnce({ ...planned, applied: { written: 1, skipped: [] } });
    const { onClose } = show();
    await pick(/^Engineering/);
    await userEvent.click(screen.getByRole("button", { name: "Add 2 terms" }));
    await waitFor(() => expect(screen.getByText("Add 1 · Refused 1 · 0 same.")).toHaveFocus());
    const refused = screen.getByRole("checkbox", { name: "Add incident" });
    expect(refused).not.toBeChecked();
    expect(refused).toBeDisabled();
    expect(screen.getByText("Not applied: its alias outage is taken.")).toBeInTheDocument();
    expect(screen.queryByText("Could not add the starter vocabulary.")).toBeNull();
    expect(screen.getByRole("button", { name: "1 refused: show it" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Add 1 term" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[1];
    expect(sent.only).toEqual([{ kind: "entity_type", name: "service" }]);
    expect(expected).toEqual([
      { kind: "entity_type", name: "service", sha256: SHA },
      { kind: "entity_type", name: "incident", sha256: "b".repeat(64) },
    ]);
  });

  it("keeps focus on Add when it is reached before the next frame after Retry", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    vi.mocked(planOntology)
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL" }))
      .mockResolvedValue(plan([row("service", "add")]));
    show();
    await userEvent.click(await screen.findByRole("radio", { name: /^Engineering/ }));
    const retry = await screen.findByRole("button", { name: "Retry" });

    const frames: FrameRequestCallback[] = [];
    const frame = vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => frames.push(callback));
    try {
      await userEvent.click(retry);
      const add = await screen.findByRole("button", { name: "Add 1 term" });
      add.focus();
      act(() => {
        for (const callback of frames.splice(0)) callback(0);
      });
      expect(add).toHaveFocus();
    } finally {
      frame.mockRestore();
    }
  });

  // Fails when a busy plan waits for a Retry, or tries a third time, or when a busy plan or
  // apply names a file, which a starter has none of.
  it("plans a busy starter once more, then says the vocabulary checks are busy, also on the apply", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    vi.mocked(planOntology)
      .mockRejectedValueOnce(BUSY)
      .mockRejectedValueOnce(BUSY)
      .mockResolvedValue(plan([row("service", "add")]));
    vi.mocked(applyOntology)
      .mockRejectedValueOnce(BUSY)
      .mockRejectedValue(new ApiError({ status: 503, code: "OVERLOADED", detail: {} }));
    show();
    await userEvent.click(await screen.findByRole("radio", { name: /^Engineering/ }));
    const said = "Too many vocabulary checks in billing right now; try again in 3 s";
    expect(await screen.findByText(said)).toBeInTheDocument();
    expect(screen.getByText("Could not check the starter vocabulary.")).toBeInTheDocument();
    expect(planOntology).toHaveBeenCalledTimes(2);
    expect(wait).toHaveBeenCalledWith(3000);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    const add = await screen.findByRole("button", { name: "Add 1 term" });
    await userEvent.click(add);
    expect(await screen.findByText(said)).toBeInTheDocument();
    expect(screen.getByText("Could not add the starter vocabulary.")).toBeInTheDocument();
    expect(add).toHaveFocus();
    await userEvent.click(add);
    expect(
      await screen.findByText(
        "Another change to billing's vocabulary is being saved; try again shortly. Nothing was changed.",
      ),
    ).toBeInTheDocument();
    expect(applyOntology).toHaveBeenCalledTimes(3);
  });

  // Fails when the second try of a busy plan replaces the plan of a starter picked during
  // the wait, so Add sends one starter with another's terms.
  it("drops a busy plan's second try when another starter is picked during the wait", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING, CUSTOMER]);
    let resume: () => void = () => {};
    vi.mocked(wait).mockReturnValueOnce(new Promise((resolve) => (resume = resolve)));
    vi.mocked(planOntology)
      .mockRejectedValueOnce(BUSY)
      .mockResolvedValue(plan([row("account", "add")], { version: "customer@1" }));
    show();
    await userEvent.click(await screen.findByRole("radio", { name: /^Engineering/ }));
    const retrying = "Too many vocabulary checks in billing right now; trying again in 3 s.";
    expect(await screen.findByText(retrying)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("radio", { name: /^Customer/ }));
    await screen.findByRole("checkbox", { name: "Add account" });
    await act(async () => resume());
    expect(planOntology).toHaveBeenCalledTimes(2);
    expect(planOntology).toHaveBeenLastCalledWith(scope, { starter: "customer@1", status: "accepted" });
  });

  it("says a newer version is available from the listed sources, rows a bulk Accept kept included", () => {
    const next = { ...ENGINEERING, version: 2, latest: 2, terms: [...ENGINEERING.terms, starterTerm("runbook")] };
    const older = { ...ENGINEERING, latest: 2 };
    const accepted = [entry("service", "starter:engineering@1"), entry("team", "starter:engineering@1")];
    expect(newerLines([older, next, CUSTOMER], accepted)).toEqual(["engineering@2 is available: 3 new terms"]);
    const all = ["service", "library", "team", "incident"].map((n) => entry(n, "starter:engineering@1"));
    expect(newerLines([older, next], all)).toEqual(["engineering@2 is available: 1 new term"]);
    // never applied, already at the latest, or a newer version that adds no term: no line
    expect(newerLines([older, next], [entry("service")])).toEqual([]);
    expect(newerLines([older, next], [entry("service", "starter:engineering@2")])).toEqual([]);
    expect(newerLines([older, next], [...all, entry("runbook")])).toEqual([]);
    // a newer version's `follow: seed` entry adds a row over a seed relation the namespace
    // lists and stores none of
    const dependsOn = { ...starterTerm("depends_on"), kind: "relation_verb" as const, follow: "seed" as const };
    const follows = { ...next, terms: [...ENGINEERING.terms, dependsOn] };
    const seed = { kind: "relation_verb", name: "depends_on", origin: "seed", sha256: "absent" } as OntologyEntry;
    expect(newerLines([older, follows], [...all, seed])).toEqual(["engineering@2 is available: 1 new term"]);
    // an org term the namespace inherits and stores no row of is kept, so it is not new
    const org = { ...entry("runbook"), origin: "org", sha256: "absent" } as OntologyEntry;
    expect(newerLines([older, next], [...all, org])).toEqual([]);
  });

  it("says while the starters load, offers Retry when they could not be read, and names an older server", async () => {
    let fail: (e: unknown) => void = () => {};
    vi.mocked(listStarters).mockReturnValueOnce(new Promise((_, reject) => (fail = reject)));
    show();
    expect(await screen.findByText("Loading starter vocabularies…")).toBeInTheDocument();
    fail(new Error("down"));
    expect(await screen.findByText("Could not read the starter vocabularies.")).toBeInTheDocument();
    vi.mocked(listStarters).mockResolvedValueOnce([ENGINEERING]);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("radio", { name: /^Engineering/ })).toBeInTheDocument();
    cleanup();
    vi.mocked(listStarters).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    show();
    expect(
      await screen.findByText("This server does not support starter vocabularies yet; try again after its upgrade."),
    ).toBeInTheDocument();
  });

  it("lets a viewer preview a starter with Add unavailable", async () => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    vi.mocked(planOntology).mockResolvedValue(plan([row("service", "add")]));
    show("Needs admin on billing. An admin of it can grant that.");
    await pick(/^Engineering/);
    const add = screen.getByRole("button", { name: "Add 1 term" });
    expect(add).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(add);
    expect(applyOntology).not.toHaveBeenCalled();
    expect(within(screen.getByRole("dialog")).getByText(/Needs admin on billing/)).toBeInTheDocument();
  });

  // Fails when Cancel, Close or Escape closes the dialog while Add runs, so its answer never
  // reaches the page's status line and list, when Cancel or Close looks pressable then, or
  // when a namespace's Add asks for a reach.
  it.each([
    ["billing", scope],
    ["the org", ORG],
  ])("keeps %s's dialog open through a running Add and says its answer", async (_name, at) => {
    vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
    const planned = plan([row("service", "add")], { reach: REACH });
    vi.mocked(planOntology).mockResolvedValue(planned);
    let answer: (a: OntologyApplied) => void = () => {};
    vi.mocked(applyOntology).mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    const confirm = vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
    const { onApplied, onClose } = show(null, [], at);
    await pick(/^Engineering/);
    await userEvent.click(screen.getByRole("button", { name: "Add 1 term" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalled());
    expect(confirm).toHaveBeenCalledTimes(at === ORG ? 1 : 0);
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
    await userEvent.keyboard("{Escape}");
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Add starter vocabulary" })).toBeInTheDocument();
    await act(async () => answer({ ...planned, applied: { written: 1, skipped: [] } }));
    expect(onApplied).toHaveBeenCalledWith(
      "Added 1 term from engineering@1. Extraction uses it within a minute; agents are told nothing new until a term has usage notes.",
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  describe("at the org scope", () => {
    // Fails when an org Add writes before the admin saw where it reaches, when the confirm
    // takes the reach of the whole plan, which counts an unticked term, when Add is not busy
    // and the dialog's status line does not say so while that reach is read, when Cancel or
    // Close cannot close the dialog then, when the line keeps saying it once the reach is
    // read, when Cancel there writes or leaves the focus off Add, or when the apply sends
    // another plan's `expect` than the table's.
    it("shows the reach above the table and confirms with the reach of the ticked terms before the apply", async () => {
      vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
      const planned = plan(
        [
          row("service", "add", { reach_lines: ["Extraction offers it in 13 namespaces."] }),
          row("team", "add", { reach_lines: ["Name team shadowed in payments."] }),
        ],
        { reach: REACH },
      );
      const ticked = plan([row("service", "add"), row("team", "untouched")], {
        reach: { ...REACH, namespaces: 13, lines: ["Extraction offers it in 13 namespaces."] },
      });
      let reached: (p: OntologyPlan) => void = () => {};
      vi.mocked(planOntology).mockImplementation((_at, r) =>
        r.only ? new Promise((resolve) => (reached = resolve)) : Promise.resolve(planned),
      );
      vi.mocked(applyOntology).mockResolvedValue({ ...planned, applied: { written: 1, skipped: [] } });
      const { onApplied } = show(null, [], ORG);
      await pick(/^Engineering/);
      expect(vi.mocked(planOntology).mock.calls[0][0]).toEqual(ORG);
      expect(screen.getByText("Reaches 14 namespaces.")).toBeInTheDocument();
      expect(screen.getByText("Name team shadowed in payments.")).toBeInTheDocument();
      await userEvent.click(screen.getByRole("checkbox", { name: "Add team" }));
      const add = screen.getByRole("button", { name: "Add 1 term" });
      await userEvent.click(add);
      await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
      expect(vi.mocked(planOntology).mock.calls[1]).toEqual([
        ORG,
        { starter: "engineering@1", status: "accepted", only: [{ kind: "entity_type", name: "service" }] },
        { signal: expect.any(AbortSignal) },
      ]);
      expect(add).toHaveAttribute("aria-busy", "true");
      expect(add).toHaveFocus();
      expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Close" })).toBeEnabled();
      const summary = screen.getByText("Checking where the terms reach…");
      expect(summary).toHaveAttribute("role", "status");
      expect(screen.getByRole("dialog", { name: "Add starter vocabulary" })).toContainElement(summary);
      await act(async () => reached(ticked));
      const confirm = await screen.findByRole("dialog", { name: "Add 1 term for 13 namespaces?" });
      expect(summary).toHaveTextContent(planSummary(planned));
      expect(confirm).toHaveAccessibleDescription("Extraction offers it in 13 namespaces.");
      await userEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(add).toHaveFocus());
      expect(add).not.toHaveAttribute("aria-busy");
      expect(applyOntology).not.toHaveBeenCalled();
      await userEvent.click(add);
      await act(async () => reached(ticked));
      const again = await screen.findByRole("dialog", { name: "Add 1 term for 13 namespaces?" });
      await userEvent.click(within(again).getByRole("button", { name: "Add 1 term" }));
      await waitFor(() => expect(onApplied).toHaveBeenCalled());
      const [at, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
      expect(at).toEqual(ORG);
      expect(sent.only).toEqual([{ kind: "entity_type", name: "service" }]);
      expect(expected).toEqual(planned.expect);
    });

    // Fails when the confirm counts the ticked terms rather than those the plan of what Add
    // sends still adds, as after Loom added one of them since the preview.
    it("counts the terms the plan of the ticked terms still adds", async () => {
      vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
      vi.mocked(planOntology)
        .mockResolvedValueOnce(plan([row("service", "add"), row("team", "add")], { reach: REACH }))
        .mockResolvedValueOnce(plan([row("service", "add"), row("team", "same")], { reach: REACH }));
      const confirm = vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(false);
      show(null, [], ORG);
      await pick(/^Engineering/);
      await userEvent.click(screen.getByRole("button", { name: "Add 2 terms" }));
      await waitFor(() => expect(confirm).toHaveBeenCalled());
      expect(vi.mocked(planOntology).mock.calls[1][1].only).toHaveLength(2);
      expect(confirm.mock.calls[0][0]).toMatchObject({
        title: "Add 1 term for 14 namespaces?",
        confirmLabel: "Add 1 term",
      });
      expect(applyOntology).not.toHaveBeenCalled();
    });

    // Fails when Add asks to add terms over a plan of the ticked terms that adds none now,
    // stays pressable over that plan while the next one runs, or leaves the table offering
    // terms Loom holds since.
    it("plans again and asks nothing when the ticked terms add none now", async () => {
      vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
      const held = plan([row("service", "same")]);
      let replanned: (p: OntologyPlan) => void = () => {};
      vi.mocked(planOntology)
        .mockResolvedValueOnce(plan([row("service", "add")], { reach: REACH }))
        .mockResolvedValueOnce(held)
        .mockReturnValueOnce(new Promise((resolve) => (replanned = resolve)));
      const confirm = vi.spyOn(ConfirmDialog, "confirmAction");
      show(null, [], ORG);
      await pick(/^Engineering/);
      await userEvent.click(screen.getByRole("button", { name: "Add 1 term" }));
      await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
      expect(screen.queryByRole("button", { name: /^Add \d/ })).toBeNull();
      expect(screen.queryByRole("table")).toBeNull();
      await act(async () => replanned(held));
      const summary = await screen.findByText("Nothing to add: org acme holds every term of engineering@1.");
      await waitFor(() => expect(summary).toHaveFocus());
      expect(vi.mocked(planOntology).mock.calls[2][1]).toEqual({ starter: "engineering@1", status: "accepted" });
      expect(screen.queryByRole("button", { name: /^Add \d/ })).toBeNull();
      expect(confirm).not.toHaveBeenCalled();
      expect(applyOntology).not.toHaveBeenCalled();
    });

    // Fails when an org Add writes, or asks, after the plan of its reach failed, or when its
    // failure reads as a write's, which may have landed, though only that plan ran.
    it.each([
      ["busy", BUSY, "Too many vocabulary checks in org acme right now; try again in 3 s"],
      ["a server error", new ApiError({ status: 500, code: "INTERNAL" }), "error code INTERNAL."],
      ["a lost connection", new TypeError("Failed to fetch"), "Lost connection to Loom."],
    ])("writes nothing and says so when the reach of an org Add cannot be read: %s", async (_case, err, line) => {
      vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
      vi.mocked(planOntology)
        .mockResolvedValueOnce(plan([row("service", "add")], { reach: REACH }))
        .mockRejectedValueOnce(err);
      const confirm = vi.spyOn(ConfirmDialog, "confirmAction");
      show(null, [], ORG);
      await pick(/^Engineering/);
      const add = screen.getByRole("button", { name: "Add 1 term" });
      await userEvent.click(add);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Could not check where the terms reach. Nothing was added.");
      expect(alert).toHaveTextContent(line);
      expect(alert).not.toHaveTextContent(/may/);
      expect(confirm).not.toHaveBeenCalled();
      expect(applyOntology).not.toHaveBeenCalled();
      expect(add).not.toHaveAttribute("aria-busy");
    });

    // Fails when a failure after the confirmed Add was sent reads as the reach plan's, which
    // added nothing, though the terms may have landed in every namespace that follows the org.
    it("words a lost connection after the confirmed Add as a write that may have landed", async () => {
      vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
      vi.mocked(planOntology).mockResolvedValue(plan([row("service", "add")], { reach: REACH }));
      vi.mocked(applyOntology).mockRejectedValue(new TypeError("Failed to fetch"));
      vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
      show(null, [], ORG);
      await pick(/^Engineering/);
      await userEvent.click(screen.getByRole("button", { name: "Add 1 term" }));
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Could not add the starter vocabulary.");
      expect(alert).toHaveTextContent(LOST_CONNECTION);
      expect(alert).not.toHaveTextContent("Nothing was added.");
      expect(applyOntology).toHaveBeenCalledTimes(1);
    });

    // Fails when Add clears the previous failure before the reach confirm answers: a Cancel
    // there sends nothing.
    it("keeps the previous failure when the reach confirm is cancelled", async () => {
      vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
      vi.mocked(planOntology).mockResolvedValue(plan([row("service", "add")], { reach: REACH }));
      vi.mocked(applyOntology).mockRejectedValue(new TypeError("Failed to fetch"));
      vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValueOnce(true).mockResolvedValueOnce(false);
      show(null, [], ORG);
      await pick(/^Engineering/);
      const add = screen.getByRole("button", { name: "Add 1 term" });
      await userEvent.click(add);
      expect(await screen.findByText("Could not add the starter vocabulary.")).toBeInTheDocument();
      await userEvent.click(add);
      await waitFor(() => expect(ConfirmDialog.confirmAction).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(add).not.toHaveAttribute("aria-busy"));
      expect(screen.getByText("Could not add the starter vocabulary.")).toBeInTheDocument();
      expect(applyOntology).toHaveBeenCalledTimes(1);
    });

    // Fails when a tick can change while the reach of an org Add is read, so the confirm
    // asks about one set of terms after the table shows another.
    it("holds the ticks while the reach is read, so the confirm and the apply send what Add was pressed on", async () => {
      vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
      const planned = plan([row("service", "add"), row("team", "add")], { reach: REACH });
      let reached: (p: OntologyPlan) => void = () => {};
      vi.mocked(planOntology).mockImplementation((_at, r) =>
        r.only ? new Promise((resolve) => (reached = resolve)) : Promise.resolve(planned),
      );
      vi.mocked(applyOntology).mockResolvedValue({ ...planned, applied: { written: 2, skipped: [] } });
      const { onApplied } = show(null, [], ORG);
      await pick(/^Engineering/);
      await userEvent.click(screen.getByRole("button", { name: "Add 2 terms" }));
      await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
      const team = screen.getByRole("checkbox", { name: "Add team" });
      expect(team).toBeDisabled();
      await userEvent.click(team);
      expect(team).toBeChecked();
      expect(screen.getByRole("radio", { name: PENDING })).toBeDisabled();
      await act(async () => reached(planned));
      const confirm = await screen.findByRole("dialog", { name: "Add 2 terms for 14 namespaces?" });
      await userEvent.click(within(confirm).getByRole("button", { name: "Add 2 terms" }));
      await waitFor(() => expect(onApplied).toHaveBeenCalled());
      expect(vi.mocked(applyOntology).mock.calls[0][1].only).toEqual([
        { kind: "entity_type", name: "service" },
        { kind: "entity_type", name: "team" },
      ]);
    });

    // Fails when Cancel, Close or Escape cannot close the dialog while the reach of an org
    // Add is read, which writes nothing, or when that read keeps running, or opens its
    // confirm over the page, once the dialog has gone.
    it.each(["Cancel", "Close", "Escape"])(
      "closes on %s while the reach is read, ending that read and asking nothing",
      async (how) => {
        vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
        const planned = plan([row("service", "add")], { reach: REACH });
        let reached: (p: OntologyPlan) => void = () => {};
        vi.mocked(planOntology).mockImplementation((_at, r) =>
          r.only ? new Promise((resolve) => (reached = resolve)) : Promise.resolve(planned),
        );
        function Page() {
          const [open, setOpen] = useState(true);
          return (
            <>
              {open && (
                <StarterDialog
                  scope={ORG}
                  entries={[]}
                  applyReason={null}
                  onApplied={vi.fn()}
                  onClose={() => setOpen(false)}
                />
              )}
              <ConfirmDialog.ConfirmViewport />
            </>
          );
        }
        render(<Page />);
        await pick(/^Engineering/);
        await userEvent.click(screen.getByRole("button", { name: "Add 1 term" }));
        await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
        const signal = vi.mocked(planOntology).mock.calls[1][2]?.signal;
        if (how === "Escape") await userEvent.keyboard("{Escape}");
        else await userEvent.click(screen.getByRole("button", { name: how }));
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(signal?.aborted).toBe(true);
        await act(async () => reached(planned));
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(applyOntology).not.toHaveBeenCalled();
      },
    );

    // Fails when a sentence names the org scope by its reserved namespace.
    it("names the scope as org acme, never by its reserved namespace", async () => {
      vi.mocked(listStarters).mockResolvedValue([ENGINEERING]);
      vi.mocked(planOntology).mockResolvedValueOnce(plan([row("service", "same")]));
      show(null, [], ORG);
      await userEvent.click(await screen.findByRole("radio", { name: /^Engineering/ }));
      expect(
        await screen.findByText("Nothing to add: org acme holds every term of engineering@1."),
      ).toBeInTheDocument();
      cleanup();
      vi.mocked(planOntology).mockResolvedValue(
        plan([row("service", "add", { type_delta: 1 }), row("team", "add", { type_delta: 1 })], {
          types_accepted: 19,
          reach: REACH,
        }),
      );
      vi.mocked(applyOntology).mockRejectedValue(BUSY);
      vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
      show(null, [], ORG);
      await pick(/^Engineering/);
      expect(
        screen.getByText(
          "After this, org acme accepts 21 types; extraction offers 20 per input, those the input names first.",
        ),
      ).toBeInTheDocument();
      await userEvent.click(screen.getByRole("button", { name: "Add 2 terms" }));
      expect(
        await screen.findByText("Too many vocabulary checks in org acme right now; try again in 3 s"),
      ).toBeInTheDocument();
      expect(screen.getByRole("dialog", { name: "Add starter vocabulary" }).textContent).not.toContain(ORG_LAYER);
    });
  });
});
