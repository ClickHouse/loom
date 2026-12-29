import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  approveLiveSpec,
  setLiveSpec,
  type LiveOpChange,
  type LivePendingSpec,
  type LiveSetSpecAnswer,
  type LiveSourceRow,
} from "../../api/live";
import { ApiError } from "../../lib/errors";
import {
  ALREADY_ACTIVE,
  ATTEST_POSTS_LEGEND,
  attestPostLabel,
  CHECKING,
  HOSTS_LINE,
  NO_OPERATION_CHANGES,
} from "../../lib/liveSources";
import { liveRow } from "../../test/liveRows";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { LiveSpecDialog } from "./LiveSpecDialog";

vi.mock("../../api/live", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/live")>()),
  setLiveSpec: vi.fn(),
  approveLiveSpec: vi.fn(),
}));

const set = vi.mocked(setLiveSpec);
const approve = vi.mocked(approveLiveSpec);
const ID = { org: "acme", namespace: "team" };
const DIGEST = "0123456789abcdef".repeat(4);
const ACTIVE = "fe".repeat(32);

const widened: LiveOpChange = {
  id: "errors_by_service",
  change: "changed",
  fields: ["params", "sql", "audience"],
  before: { audience: ["role:admin"], sql: "SELECT 1", params: [] },
  after: { audience: [], sql: "SELECT 2", params: [{ name: "service" }] },
  widens_audience: true,
};
const added: LiveOpChange = {
  id: "top_errors",
  change: "added",
  fields: ["audience", "sql"],
  before: null,
  after: { audience: ["role:writer"], sql: "SELECT 3" },
  widens_audience: false,
};

const answer = (over: Partial<LiveSetSpecAnswer> = {}): LiveSetSpecAnswer => ({
  name: "events",
  digest: DIGEST,
  state: "pending",
  added: ["top_errors"],
  changed: ["errors_by_service"],
  removed: [],
  changes: [widened, added],
  header: null,
  hosts_added: [],
  ...over,
});

const pending = (over: Partial<LivePendingSpec> = {}): LivePendingSpec => ({
  digest: DIGEST,
  diff: { added: [], changed: [], removed: [], changes: [widened], header: null },
  hosts_added: [],
  set_by: "agent:planner",
  set_at: "2026-12-01T10:00:00Z",
  ...over,
});

function dialog(row: LiveSourceRow, approveFirst = false, reload = vi.fn(async () => [row])) {
  const props = { id: ID, row, approve: approveFirst, reload, onClose: vi.fn(), onApproved: vi.fn() };
  render(<LiveSpecDialog {...props} />);
  return props;
}

async function stepTwo(a: LiveSetSpecAnswer = answer()) {
  set.mockResolvedValue(a);
  const props = dialog(liveRow({ active_spec: ACTIVE }));
  fireEvent.change(screen.getByLabelText("Spec (JSON)"), { target: { value: '{"operations": []}' } });
  fireEvent.click(screen.getByRole("button", { name: "Set spec" }));
  await screen.findByText(DIGEST);
  return props;
}

const refusal = (reason: string, message: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status: 422, code: "VALIDATION_FAILED", message, detail: { reason, ...detail } });

beforeEach(() => {
  set.mockReset();
  approve.mockReset();
});
afterEach(() => cleanup());

describe("setting a spec", () => {
  // Fails when a reader meets the parameters before who may run an operation and what it
  // runs, or a widening goes unmarked.
  it("shows each operation's audience and statement first, with its badges", async () => {
    await stepTwo();
    const [changed, newOne] = within(screen.getByRole("list", { name: "Changes" })).getAllByRole("listitem");
    const terms = within(changed)
      .getAllByRole("term")
      .map((t) => t.textContent);
    expect(terms).toEqual([
      "audience before",
      "audience after",
      "sql before",
      "sql after",
      "params before",
      "params after",
    ]);
    expect(changed).toHaveTextContent("Admins");
    expect(changed).toHaveTextContent("Every reader of this namespace");
    expect(within(changed).getByText("Widens audience")).toBeInTheDocument();
    expect(within(newOne).getByText("New operation")).toBeInTheDocument();
    expect(newOne).toHaveTextContent("Writers and admins");
    expect(within(newOne).queryByText("Widens audience")).toBeNull();
  });

  // Fails when a mapped spec's POST operation offers no attestation, or the set sends one
  // the admin did not tick.
  it("offers each POST operation's attestation and sends the ones ticked", async () => {
    set.mockResolvedValue(answer());
    dialog(liveRow({ name: "status", engine: "mapped" }));
    const spec = {
      live_ops: [
        { name: "find_incidents", call: { method: "POST", path: ["v1", "incidents", "search"] } },
        { name: "list_tickets", call: { method: "POST", path: ["v1", "tickets"] } },
        { name: "service_status", call: { path: ["v1", "status"] } },
      ],
    };
    fireEvent.change(screen.getByLabelText("Spec (JSON)"), { target: { value: JSON.stringify(spec) } });
    const boxes = within(screen.getByRole("group", { name: ATTEST_POSTS_LEGEND })).getAllByRole("checkbox");
    expect(boxes).toHaveLength(2);
    expect(screen.queryByRole("checkbox", { name: attestPostLabel("service_status") })).toBeNull();
    await userEvent.click(screen.getByRole("checkbox", { name: attestPostLabel("find_incidents") }));
    fireEvent.click(screen.getByRole("button", { name: "Set spec" }));
    await screen.findByText(DIGEST);
    expect(set).toHaveBeenCalledWith(ID, "status", spec, { attestReadPosts: ["find_incidents"] });
  });

  // Fails when approve sends a digest other than the whole one this answer named.
  it("approves the whole digest the answer named, by its first 12 characters", async () => {
    approve.mockResolvedValue(liveRow());
    const { onApproved } = await stepTwo();
    fireEvent.click(screen.getByRole("button", { name: `Approve spec ${DIGEST.slice(0, 12)}` }));
    await waitFor(() => expect(onApproved).toHaveBeenCalledWith("events"));
    expect(approve).toHaveBeenCalledWith(ID, "events", DIGEST);
  });

  it("lists each finding of a refused spec", async () => {
    set.mockRejectedValue(
      refusal("spec_invalid", "operations[2].params[0].pair: the pair is unknown", {
        findings: [
          { field: "operations[2].params[0].pair", rule: "pair", detail: "", sentence: "the pair is unknown" },
          { field: "operations[3].sql", rule: "sql", detail: "", sentence: "the statement writes" },
        ],
      }),
    );
    dialog(liveRow());
    fireEvent.change(screen.getByLabelText("Spec (JSON)"), { target: { value: "{}" } });
    fireEvent.click(screen.getByRole("button", { name: "Set spec" }));
    const findings = await screen.findByRole("list", { name: "Findings" });
    expect(
      within(findings)
        .getAllByRole("listitem")
        .map((l) => l.textContent),
    ).toEqual(["operations[2].params[0].pair: the pair is unknown", "operations[3].sql: the statement writes"]);
  });

  it("lists a lint finding by its field, rule and words", async () => {
    set.mockRejectedValue(
      refusal("description_lint", "operations[0].description: agent_phrase", {
        findings: [{ rule: "agent_phrase", action: "refuse", field: "operations[0].description", detail: "you must" }],
      }),
    );
    dialog(liveRow());
    fireEvent.change(screen.getByLabelText("Spec (JSON)"), { target: { value: "{}" } });
    fireEvent.click(screen.getByRole("button", { name: "Set spec" }));
    const findings = await screen.findByRole("list", { name: "Findings" });
    expect(findings).toHaveTextContent('operations[0].description: agent_phrase ("you must")');
  });

  it("says an unchanged spec is already active and offers no approval", async () => {
    await stepTwo(answer({ state: "unchanged", changes: [] }));
    expect(screen.getByText(ALREADY_ACTIVE)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Approve spec/ })).toBeNull();
  });

  it("refuses text that is not a JSON object before sending", () => {
    dialog(liveRow());
    fireEvent.change(screen.getByLabelText("Spec (JSON)"), { target: { value: "[1, 2]" } });
    fireEvent.click(screen.getByRole("button", { name: "Set spec" }));
    expect(screen.getByText("Enter the spec as a JSON object.")).toBeInTheDocument();
    expect(set).not.toHaveBeenCalled();
  });

  it("warns of the hosts approving lets the source reach", async () => {
    await stepTwo(answer({ hosts_added: ["db.example.com"] }));
    expect(screen.getByText(HOSTS_LINE)).toBeInTheDocument();
    expect(within(screen.getByRole("list", { name: "Hosts added" })).getByText("db.example.com")).toBeInTheDocument();
  });
});

describe("a spec's entity catalogues", () => {
  const declaration = {
    operation: "accounts",
    entity_kind: "instance",
    columns: { key: "id", names: ["name"], aliases: [], match_keys: {}, attributes: { region: "region" } },
    partition_column: null,
    identity_attributes: ["region"],
  };

  // Fails when a spec that only adds a catalogue reads as one with no change to approve.
  it("shows a catalogue the spec adds when no operation changes", async () => {
    await stepTwo(
      answer({
        added: [],
        changed: [],
        changes: [],
        catalogue_changes: [
          {
            operation: "accounts",
            change: "added",
            fields: Object.keys(declaration),
            before: null,
            after: declaration,
          },
        ],
      }),
    );
    const changes = screen.getByRole("list", { name: "Changes" });
    expect(
      within(changes).getByText(
        "New catalogue: accounts -> instance · key id · names name · attributes region=region · one partition",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(NO_OPERATION_CHANGES)).toBeNull();
  });

  it("shows a pending spec's changed catalogue before Approve", () => {
    dialog(
      liveRow({
        active_spec: ACTIVE,
        pending_spec: DIGEST,
        pending: pending({
          diff: {
            added: [],
            changed: [],
            removed: [],
            changes: [],
            header: null,
            catalogue_changes: [
              {
                operation: "accounts",
                change: "changed",
                fields: ["partition_column"],
                before: { partition_column: "region" },
                after: { partition_column: "zone" },
              },
            ],
          },
        }),
      }),
      true,
    );
    const changes = screen.getByRole("list", { name: "Changes" });
    expect(within(changes).getByText("Changed catalogue: accounts")).toBeInTheDocument();
    expect(within(changes).getByText("partition_column: region -> zone")).toBeInTheDocument();
    const approveButton = screen.getByRole("button", { name: `Approve spec ${DIGEST.slice(0, 12)}` });
    expect(changes.compareDocumentPosition(approveButton) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("approving a spec", () => {
  // Fails when Approve drops the focus mid-check, or a lost answer reads as a failure when
  // the spec was approved.
  it("keeps Approve focused while it runs, and reads an approval the answer lost", async () => {
    let fail: (e: unknown) => void = () => {};
    approve.mockReturnValue(new Promise((_, reject) => (fail = reject)));
    const reload = vi.fn(async () => [liveRow({ active_spec: DIGEST, pending_spec: "" })]);
    dialog(liveRow({ active_spec: ACTIVE, pending_spec: DIGEST, pending: pending() }), true, reload);
    const button = screen.getByRole("button", { name: `Approve spec ${DIGEST.slice(0, 12)}` });
    await userEvent.click(button);
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("status")).toHaveTextContent(CHECKING);
    await act(async () => fail(new DOMException("timed out", "TimeoutError")));
    expect(await screen.findByText(`Spec ${DIGEST.slice(0, 12)} is approved.`)).toBeInTheDocument();
    expect(reload).toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when the golden check's failure loses its column, types or fix.
  it("lists a failed golden check's item and keeps the dialog open", async () => {
    approve.mockRejectedValue(
      refusal("check_failed", "A column's type differs.", {
        checks: [
          {
            item: 11,
            code: "golden",
            ok: false,
            sentence: "A column's type differs.",
            subject: "n: UInt64 in the spec, Int64 on the source",
            statement: "ALTER TABLE analytics.events MODIFY COLUMN n UInt64",
          },
        ],
      }),
    );
    const { onClose } = dialog(liveRow({ pending_spec: DIGEST, pending: pending() }), true);
    fireEvent.click(screen.getByRole("button", { name: `Approve spec ${DIGEST.slice(0, 12)}` }));
    const items = await screen.findByRole("list", { name: "Checklist" });
    expect(items).toHaveTextContent("n: UInt64 in the spec, Int64 on the source");
    expect(within(items).getByText("ALTER TABLE analytics.events MODIFY COLUMN n UInt64")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  // Fails when a refused digest stays on offer, so a second click sends it again.
  it("reviews the spec pending now in place of a digest no longer pending", async () => {
    const NEWER = "ab".repeat(32);
    const now = liveRow({ pending_spec: NEWER, pending: pending({ digest: NEWER, set_by: "admin:ops" }) });
    approve
      .mockRejectedValueOnce(refusal("digest_mismatch", "this digest is not the source's pending spec"))
      .mockResolvedValueOnce(now);
    const reload = vi.fn(async () => [now]);
    const { onApproved } = dialog(liveRow({ pending_spec: DIGEST, pending: pending() }), true, reload);
    await userEvent.click(screen.getByRole("button", { name: `Approve spec ${DIGEST.slice(0, 12)}` }));
    expect(await screen.findByRole("alert")).toHaveTextContent("this digest is not the source's pending spec");
    expect(reload).toHaveBeenCalled();
    expect(await screen.findByText(NEWER)).toBeInTheDocument();
    expect(screen.getByText(/^Set by admin:ops/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: `Approve spec ${DIGEST.slice(0, 12)}` })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: `Approve spec ${NEWER.slice(0, 12)}` }));
    await waitFor(() => expect(onApproved).toHaveBeenCalledWith(now.name));
    expect(approve.mock.calls.map(([, , digest]) => digest)).toEqual([DIGEST, NEWER]);
  });

  // Fails when a spec the server cannot approve whole stays on offer instead of being set again.
  it("returns to the spec form when no whole spec is pending", async () => {
    approve.mockRejectedValue(refusal("spec_incomplete", "the pending spec is incomplete; set it again"));
    const reload = vi.fn(async () => [liveRow({ pending_spec: DIGEST, pending: null })]);
    dialog(liveRow({ pending_spec: DIGEST, pending: pending() }), true, reload);
    await userEvent.click(screen.getByRole("button", { name: `Approve spec ${DIGEST.slice(0, 12)}` }));
    expect(await screen.findByLabelText("Spec (JSON)")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("the pending spec is incomplete; set it again");
    expect(screen.queryByRole("button", { name: /^Approve spec/ })).toBeNull();
  });

  // Fails when the person cannot tell an agent's staged spec from an admin's, or a moved
  // source's re-approval shows nothing to approve.
  it("shows who set the pending spec, and a re-approval with no operation change", () => {
    dialog(
      liveRow({
        active_spec: DIGEST,
        pending_spec: DIGEST,
        pending: pending({
          diff: { added: [], changed: [], removed: [], changes: [], header: null },
          hosts_added: ["db.example.com"],
        }),
      }),
      true,
    );
    expect(screen.getByText(/^Set by agent:planner/)).toBeInTheDocument();
    expect(screen.getByText(NO_OPERATION_CHANGES)).toBeInTheDocument();
    expect(screen.getByText(HOSTS_LINE)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: `Approve spec ${DIGEST.slice(0, 12)}` })).toBeInTheDocument();
  });
});
