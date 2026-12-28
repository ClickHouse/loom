/**
 * The notice of a starter's pending terms: one per starter, the namespace's own pending
 * terms alone counted, Accept all after a confirm listing them, one apply that sends
 * `keep_source` and each term still pending as accepted, the outcome handed to the page with
 * the count written, each button named by its starter, and a viewer's Accept all unavailable.
 */
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  applyOntology,
  exportOntology,
  ORG_LAYER,
  type OntologyEntry,
  type OntologyPlan,
  type PlanRow,
  planOntology,
} from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { axeViolations } from "../../test/axe";
import { BulkAcceptNotice, pendingByStarter } from "./BulkAcceptNotice";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  exportOntology: vi.fn(),
  planOntology: vi.fn(),
  applyOntology: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const scope = { org: "acme", namespace: "billing" };
const SHA = "a".repeat(64);
const ENGINEERING = "starter:engineering@1";

const entry = (name: string, extra: Partial<OntologyEntry> = {}): OntologyEntry =>
  ({
    kind: "entity_type",
    name,
    status: "pending",
    origin: "namespace",
    source: ENGINEERING,
    ...extra,
  }) as OntologyEntry;
const ENTRIES = [
  entry("team"),
  entry("incident"),
  entry("service", { status: "accepted" }),
  entry("deal", { source: "file:acme/shop:ontology.yaml" }),
  entry("caused_by", { kind: "relation_verb", origin: "seed" }),
];

function show(applyReason: string | null = null, entries: OntologyEntry[] = ENTRIES, at = scope) {
  const onAccepted = vi.fn();
  const onFailed = vi.fn();
  const onChecking = vi.fn();
  const view = render(
    <BulkAcceptNotice
      scope={at}
      entries={entries}
      applyReason={applyReason}
      onAccepted={onAccepted}
      onFailed={onFailed}
      onChecking={onChecking}
    />,
  );
  return { onAccepted, onFailed, onChecking, view };
}

/** The export holds `exported`; the plan changes each term and the apply writes `written`. */
function serves(exported: Record<string, unknown>[], written: number) {
  vi.mocked(exportOntology).mockResolvedValue({
    document: JSON.stringify({ format: "loom-ontology/1", terms: exported }),
    format: "json",
    terms: exported.length,
    partial: { code_refs_hidden: 0, unreadable: [] },
  });
  const rows: PlanRow[] = ["team", "incident"].map((name) => ({
    kind: "entity_type",
    name,
    action: "change",
    sha256: SHA,
  }));
  const plan = {
    rows,
    totals: {},
    plan_sha256: SHA,
    expect: rows.map(({ kind, name, sha256 }) => ({ kind, name, sha256 })),
  };
  vi.mocked(planOntology).mockResolvedValue(plan);
  vi.mocked(applyOntology).mockResolvedValue({ ...plan, applied: { written, skipped: [], starter: "engineering@1" } });
  return plan;
}

/** The statuses of the terms the apply sent, by name. */
function sentStatuses(): Record<string, unknown> {
  const sent = vi.mocked(applyOntology).mock.calls[0][1];
  const terms = JSON.parse(sent.document ?? "").terms as { name: string; status?: string }[];
  return Object.fromEntries(terms.map((t) => [t.name, t.status]));
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("BulkAcceptNotice", () => {
  it("counts the namespace's own pending terms from each starter", () => {
    const by = pendingByStarter([...ENTRIES, entry("account", { source: "starter:customer@1" })]);
    expect([...by].map(([starter, terms]) => [starter, terms.map((t) => t.name)])).toEqual([
      ["engineering@1", ["team", "incident"]],
      ["customer@1", ["account"]],
    ]);
  });

  it("accepts them all in one apply that keeps each term's source", async () => {
    const terms = ["team", "incident"].map((name) => ({ kind: "entity_type", name, status: "pending" }));
    const plan = serves([...terms, { kind: "entity_type", name: "service" }], 2);
    const { onAccepted, view } = show();
    expect(screen.getByText("2 terms from engineering@1 are pending.")).toBeInTheDocument();
    expect(await axeViolations(view.container)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Accept 2 terms from engineering@1?",
      message: "team and incident are accepted in one change; extraction uses them within a minute.",
      confirmLabel: "Accept all 2 terms from engineering@1",
    });
    await waitFor(() => expect(onAccepted).toHaveBeenCalledWith("Accepted 2 terms from engineering@1."));
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent.keepSource).toBe(true);
    expect(sent.only).toEqual([
      { kind: "entity_type", name: "team" },
      { kind: "entity_type", name: "incident" },
    ]);
    expect(sentStatuses()).toEqual({ team: "accepted", incident: "accepted" });
    expect(expected).toEqual(plan.expect);
  });

  // Fails when Accept all writes every listed term accepted, which undoes another admin's
  // reject made after the list was read (the export holds it retired), or counts the stale
  // notice's terms in the toast.
  it("leaves a term no longer pending as it stands and counts the terms written", async () => {
    serves(
      [
        { kind: "entity_type", name: "team", status: "pending" },
        { kind: "entity_type", name: "incident", status: "retired" },
      ],
      1,
    );
    const { onAccepted } = show();
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
    await waitFor(() => expect(onAccepted).toHaveBeenCalledWith("Accepted 1 term from engineering@1."));
    expect(sentStatuses()).toEqual({ team: "accepted", incident: "retired" });
  });

  // An export leaves `status` out of an accepted term.
  it("says nothing was accepted when no listed term is still pending", async () => {
    serves(
      [
        { kind: "entity_type", name: "team" },
        { kind: "entity_type", name: "incident", status: "retired" },
      ],
      0,
    );
    const { onAccepted } = show();
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
    await waitFor(() =>
      expect(onAccepted).toHaveBeenCalledWith(
        "Nothing to accept: no term from engineering@1 is still pending in billing.",
      ),
    );
    expect(sentStatuses()).toEqual({ team: undefined, incident: "retired" });
  });

  // Fails when the one-term button reads "Accept it", which names neither notice.
  it("names the starter on the button of a notice with one term", async () => {
    show(null, [entry("team"), entry("account", { source: "starter:customer@1" })]);
    expect(screen.getByText("1 term from engineering@1 is pending.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept 1 term from customer@1" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Accept 1 term from engineering@1" }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Accept 1 term from engineering@1?",
      message: "team is accepted; extraction uses it within a minute.",
      confirmLabel: "Accept 1 term from engineering@1",
    });
  });

  // Fails when two notices with the same count each have a button named "Accept all 2".
  it("names the starter on the button of a notice with several terms", async () => {
    const customer = { source: "starter:customer@1" };
    show(null, [entry("team"), entry("incident"), entry("account", customer), entry("ticket", customer)]);
    expect(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from customer@1" }));
    expect(vi.mocked(confirmAction).mock.calls[0][0].title).toBe("Accept 2 terms from customer@1?");
  });

  // Fails if a namespace's failure is handed up as one met while an org reach was read: a
  // namespace's Accept all reads no reach.
  it("hands a failure to the page with its starter", async () => {
    vi.mocked(exportOntology).mockRejectedValue(new Error("down"));
    const { onFailed, onAccepted } = show();
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
    await waitFor(() => expect(onFailed).toHaveBeenCalledWith(expect.any(Error), "engineering@1", false));
    expect(onAccepted).not.toHaveBeenCalled();
  });

  it("makes a viewer's Accept all unavailable with the role reason", async () => {
    show("Needs admin on billing. An admin of it can grant that.");
    const accept = screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription("Needs admin on billing. An admin of it can grant that.");
    await userEvent.click(accept);
    expect(confirmAction).not.toHaveBeenCalled();
  });
  describe("at the org scope", () => {
    const org = { org: "acme", namespace: ORG_LAYER };
    const ORG_ENTRIES = [
      entry("team", { origin: "org" }),
      entry("incident", { origin: "org" }),
      entry("deal"),
      entry("caused_by", { kind: "relation_verb", origin: "seed" }),
    ];
    const reach = {
      namespaces: 14,
      copied: { total: 0, names: [] },
      hidden: { total: 1, names: [{ namespace: "payments", can_open: true }] },
      lines: ["payments hides team."],
    };

    // Fails when the org's pending terms get no notice, or a namespace's own are counted.
    it("counts the org's own pending terms", () => {
      expect([...pendingByStarter(ORG_ENTRIES, "org")].map(([s, terms]) => [s, terms.map((t) => t.name)])).toEqual([
        ["engineering@1", ["team", "incident"]],
      ]);
    });

    // Fails when an org Accept writes before the admin saw how many namespaces it reaches.
    it("asks with the org plan's reach before the apply", async () => {
      const terms = ["team", "incident"].map((name) => ({ kind: "entity_type", name, status: "pending" }));
      const plan = serves(terms, 2);
      vi.mocked(planOntology).mockResolvedValue({ ...plan, reach });
      const { onAccepted } = show(null, ORG_ENTRIES, org);
      await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
      await waitFor(() => expect(onAccepted).toHaveBeenCalledWith("Accepted 2 terms from engineering@1."));
      expect(confirmAction).toHaveBeenCalledTimes(1);
      expect(confirmAction).toHaveBeenCalledWith({
        title: "Accept 2 terms from engineering@1 for 14 namespaces?",
        message: "payments hides team.",
        confirmLabel: "Accept all 2 terms from engineering@1",
      });
      expect(vi.mocked(planOntology).mock.invocationCallOrder[0]).toBeLessThan(
        vi.mocked(confirmAction).mock.invocationCallOrder[0],
      );
      expect(vi.mocked(applyOntology).mock.calls[0][0]).toEqual(org);
    });

    // Fails if Accept all is disabled while the export and plan of its reach run, which drops
    // the keyboard focus, or if the page is not told to say "Checking reach…" for exactly
    // that span: from the press to the plan's answer, before the confirm, and in a namespace
    // never.
    it("stays focused and tells the page while the reach is read", async () => {
      const plan = serves([{ kind: "entity_type", name: "team", status: "pending" }], 1);
      let planned: (p: OntologyPlan) => void = () => {};
      vi.mocked(planOntology).mockReturnValueOnce(new Promise((resolve) => (planned = resolve)));
      vi.mocked(confirmAction).mockResolvedValueOnce(false);
      const { onChecking } = show(null, ORG_ENTRIES, org);
      const accept = screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" });
      await userEvent.click(accept);
      await waitFor(() => expect(planOntology).toHaveBeenCalled());
      expect(onChecking.mock.calls).toEqual([[true]]);
      expect(accept).toHaveAttribute("aria-busy", "true");
      expect(accept).toBeEnabled();
      expect(accept).toHaveFocus();
      planned({ ...plan, reach });
      await waitFor(() => expect(accept).not.toHaveAttribute("aria-busy"));
      const off = onChecking.mock.calls.findIndex(([on]) => on === false);
      expect(onChecking.mock.invocationCallOrder[off]).toBeLessThan(
        vi.mocked(confirmAction).mock.invocationCallOrder[0],
      );
      expect(onChecking).toHaveBeenLastCalledWith(false);
      expect(accept).toHaveFocus();
      cleanup();
      vi.clearAllMocks();
      serves([{ kind: "entity_type", name: "team", status: "pending" }], 1);
      const inNamespace = show();
      await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
      await waitFor(() => expect(inNamespace.onAccepted).toHaveBeenCalled());
      expect(inNamespace.onChecking).not.toHaveBeenCalled();
    });

    // Fails if the page cannot tell a failed export or plan, the reach read that saved
    // nothing, from a failed apply, which may have saved.
    it("tells the page whether a failure came while the reach was read", async () => {
      const lost = new TypeError("Failed to fetch");
      vi.mocked(exportOntology).mockRejectedValueOnce(lost);
      const first = show(null, ORG_ENTRIES, org);
      await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
      await waitFor(() => expect(first.onFailed).toHaveBeenCalledWith(lost, "engineering@1", true));
      expect(first.onChecking.mock.calls).toEqual([[true], [false]]);
      expect(confirmAction).not.toHaveBeenCalled();
      cleanup();
      vi.clearAllMocks();
      const plan = serves([{ kind: "entity_type", name: "team", status: "pending" }], 1);
      vi.mocked(planOntology).mockResolvedValue({ ...plan, reach });
      vi.mocked(applyOntology).mockRejectedValueOnce(lost);
      const second = show(null, ORG_ENTRIES, org);
      await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
      await waitFor(() => expect(second.onFailed).toHaveBeenCalledWith(lost, "engineering@1", false));
      expect(confirmAction).toHaveBeenCalledTimes(1);
    });

    it("applies nothing when the admin declines the reach", async () => {
      const plan = serves([{ kind: "entity_type", name: "team", status: "pending" }], 1);
      vi.mocked(planOntology).mockResolvedValue({ ...plan, reach });
      vi.mocked(confirmAction).mockResolvedValueOnce(false);
      const { onAccepted } = show(null, ORG_ENTRIES, org);
      await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
      await waitFor(() => expect(confirmAction).toHaveBeenCalled());
      expect(applyOntology).not.toHaveBeenCalled();
      expect(onAccepted).not.toHaveBeenCalled();
    });
  });
});
