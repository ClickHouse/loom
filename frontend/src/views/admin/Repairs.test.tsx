import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api/maintenance";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { saveJson } from "../../lib/download";
import { humanizeError } from "../../lib/errorWords";
import { ApiError, MAY_HAVE_SAVED } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { RepairsPanel } from "./Repairs";

vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../../lib/download", () => ({ saveJson: vi.fn() }));
vi.mock("../../api/maintenance", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/maintenance")>();
  return {
    ...actual,
    sweepExpired: vi.fn(async () => ({
      scanned: 9,
      tombstoned: 2,
      demoted: 0,
      anonymized: 0,
      locked_skipped: 1,
      failures: [] as string[],
    })),
    reembedMemories: vi.fn(async () => ({ processed: 4, left_out: 0, target_model: "m", next_cursor: null })),
    expireAdapterFacts: vi.fn(async () => ({ expired_triples: 5, expired_triple_memories: 2 })),
    rollbackNamespace: vi.fn(async () => ({ reinstate: 3, remove: 1, truncated: false })),
    snapshotNamespace: vi.fn(async () => ({ payload: { snapshot_id: "s1" }, leftOut: { admitted: 0, kept: 0 } })),
    restoreNamespace: vi.fn(async () => ({ restored: true, counts: { memories: 7, erased_skipped: 0 } })),
  };
});
// Each key a rollback preview samples has 6 memories resting on it.
vi.mock("../../api/upstream", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/upstream")>()),
  countDependents: vi.fn(async () => 6),
}));

const scope = { org: "acme", namespace: "team" };
beforeEach(() => useStore.setState({ identity: { ...scope, agent: "loom-ui" } }));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("RepairsPanel", () => {
  it("applies expiries after a dry run and a confirmation", async () => {
    render(<RepairsPanel />);
    await userEvent.click(screen.getByRole("button", { name: "Apply expiries now" }));
    await waitFor(() => expect(api.sweepExpired).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.sweepExpired).mock.calls.map((c) => c[1])).toEqual([true, false]);
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Apply the expiry of 2 memories in team now?" }),
    );
  });

  it("applies nothing when no memory is due, or when the confirmation is declined", async () => {
    vi.mocked(api.sweepExpired).mockResolvedValueOnce({
      scanned: 9,
      tombstoned: 0,
      demoted: 0,
      anonymized: 0,
      locked_skipped: 0,
      failures: [],
    });
    render(<RepairsPanel />);
    const apply = screen.getByRole("button", { name: "Apply expiries now" });
    await userEvent.click(apply);
    await waitFor(() => expect(api.sweepExpired).toHaveBeenCalledTimes(1));
    expect(confirmAction).not.toHaveBeenCalled();
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(apply);
    await waitFor(() => expect(confirmAction).toHaveBeenCalled());
    // The second dry run, and no write after the declined confirmation.
    expect(vi.mocked(api.sweepExpired).mock.calls.map((c) => c[1])).toEqual([true, true]);
  });

  it("says a pass whose insert failed wrote nothing", async () => {
    vi.mocked(api.sweepExpired)
      .mockResolvedValueOnce({ scanned: 9, tombstoned: 2, demoted: 0, anonymized: 0, locked_skipped: 0, failures: [] })
      .mockResolvedValueOnce({
        scanned: 9,
        tombstoned: 2,
        demoted: 0,
        anonymized: 0,
        locked_skipped: 0,
        failures: ["insert: down"],
      });
    render(<RepairsPanel />);
    await userEvent.click(screen.getByRole("button", { name: "Apply expiries now" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("The expiry did not land: insert: down", "error"));
  });

  it("says a pass whose search mirror failed expired its memories", async () => {
    const pass = { scanned: 9, tombstoned: 2, demoted: 0, anonymized: 0, locked_skipped: 0 };
    vi.mocked(api.sweepExpired)
      .mockResolvedValueOnce({ ...pass, failures: [] })
      .mockResolvedValueOnce({ ...pass, failures: ["mirror:2 keys: Timeout"] });
    render(<RepairsPanel />);
    await userEvent.click(screen.getByRole("button", { name: "Apply expiries now" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Expired 2; the search index did not follow (Timeout)", "error"),
    );
  });

  it("says to run a full pass again only when it expired something", async () => {
    const pass = {
      scanned: api.SWEEP_LIMIT,
      tombstoned: 0,
      demoted: 0,
      anonymized: 0,
      locked_skipped: 0,
      failures: [],
    };
    vi.mocked(api.sweepExpired)
      .mockResolvedValueOnce({ ...pass, tombstoned: 3 })
      .mockResolvedValueOnce({ ...pass, tombstoned: 3 })
      .mockResolvedValueOnce({ ...pass, locked_skipped: api.SWEEP_LIMIT });
    render(<RepairsPanel />);
    const apply = screen.getByRole("button", { name: "Apply expiries now" });
    await userEvent.click(apply);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Expired 3; 0 locked kept; run it again for the rest", "ok"),
    );
    // A preview that finds only locked rows says so and writes nothing.
    await userEvent.click(apply);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        `${api.SWEEP_LIMIT} or more memories are past their expiry but locked.`,
        "info",
      ),
    );
    expect(api.sweepExpired).toHaveBeenCalledTimes(3);
  });

  it("re-embeds below the last run, and says when none needs it, more remain, some were left out or the run reached the oldest memory", async () => {
    vi.mocked(api.reembedMemories)
      .mockResolvedValueOnce({ processed: 0, left_out: 0, target_model: "m", next_cursor: null })
      .mockResolvedValueOnce({ processed: api.REEMBED_LIMIT, left_out: 0, target_model: "m", next_cursor: "c" })
      .mockResolvedValueOnce({ processed: 3, left_out: 1, target_model: "m", next_cursor: null })
      .mockResolvedValueOnce({ processed: 0, left_out: 1, target_model: "m", next_cursor: null })
      .mockResolvedValueOnce({ processed: 2, left_out: 0, target_model: "m", next_cursor: "d" })
      .mockResolvedValueOnce({ processed: 0, left_out: 0, target_model: "m", next_cursor: null });
    render(<RepairsPanel />);
    const reembed = screen.getByRole("button", { name: "Re-embed stale vectors" });
    await userEvent.click(reembed);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("No memory here needs re-embedding with m.", "info"));
    await userEvent.click(reembed);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(`Re-embedded ${api.REEMBED_LIMIT} with m; run it again for the rest`, "ok"),
    );
    await userEvent.click(reembed);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Re-embedded 3 with m; left out 1 that m does not take", "info"),
    );
    // Once every other memory has a vector, a run reads only the ones left out before.
    await userEvent.click(reembed);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Re-embedded 0 with m; left out 1 that m does not take", "info"),
    );
    // A run that sent a cursor and found nothing below it reached the oldest memory.
    await userEvent.click(reembed);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Re-embedded 2 with m; run it again for the rest", "ok"));
    await userEvent.click(reembed);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This run reached the oldest memory; the next one starts again at the newest.",
        "info",
      ),
    );
    // The run after a full page goes on from its cursor; the one after the last page starts over.
    expect(vi.mocked(api.reembedMemories).mock.calls.map((c) => c[1])).toEqual([
      undefined,
      undefined,
      "c",
      undefined,
      undefined,
      "d",
    ]);
  });

  it("starts a re-embed over at the newest memory after a run failed", async () => {
    vi.mocked(api.reembedMemories)
      .mockResolvedValueOnce({ processed: api.REEMBED_LIMIT, left_out: 0, target_model: "m", next_cursor: "c" })
      .mockRejectedValueOnce(new Error("cursor not issued"))
      .mockResolvedValueOnce({ processed: 1, left_out: 0, target_model: "m", next_cursor: null });
    render(<RepairsPanel />);
    const reembed = screen.getByRole("button", { name: "Re-embed stale vectors" });
    await userEvent.click(reembed);
    await waitFor(() => expect(reembed).toBeEnabled());
    await userEvent.click(reembed);
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    await waitFor(() => expect(reembed).toBeEnabled());
    await userEvent.click(reembed);
    await waitFor(() => expect(api.reembedMemories).toHaveBeenCalledTimes(3));
    expect(vi.mocked(api.reembedMemories).mock.calls.map((c) => c[1])).toEqual([undefined, "c", undefined]);
  });

  it("removes one extractor's facts once it is named", async () => {
    render(<RepairsPanel />);
    const remove = screen.getByRole("button", { name: "Remove facts" });
    expect(remove).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Extractor"), "regex-v1");
    await userEvent.click(remove);
    await waitFor(() =>
      expect(api.expireAdapterFacts).toHaveBeenCalledWith(expect.objectContaining(scope), "regex-v1"),
    );
  });

  it("rolls back to a time only after counting what changes", async () => {
    render(<RepairsPanel />);
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-02T03:04");
    await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
    await waitFor(() => expect(api.rollbackNamespace).toHaveBeenCalledTimes(2));
    const [first, second] = vi.mocked(api.rollbackNamespace).mock.calls;
    expect(first[2]).toBe(true);
    expect(second[2]).toBe(false);
    expect(first[1]).toBe(new Date("2000-01-02T03:04").toISOString());
  });

  it("a preview that changes nothing the caller reads still asks, and rolls back when confirmed", async () => {
    // The memories the caller cannot read are not counted: the rollback still returns them.
    vi.mocked(api.rollbackNamespace)
      .mockResolvedValueOnce({ reinstate: 0, remove: 0, truncated: false })
      .mockResolvedValueOnce({ reinstate: 0, remove: 0, truncated: false });
    render(<RepairsPanel />);
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-02T03:04");
    await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
    await waitFor(() => expect(api.rollbackNamespace).toHaveBeenCalledTimes(2));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message: "Every memory you can read already stands as it did then.",
        confirmLabel: "Roll back",
      }),
    );
    expect(vi.mocked(api.rollbackNamespace).mock.calls.map((c) => c[2])).toEqual([true, false]);
    expect(toast).toHaveBeenCalledWith("Rolled back: 0 reinstated, 0 removed", "ok");
    expect(screen.getByRole("button", { name: "Roll back" })).toBeEnabled();
  });

  it("a rollback's confirm says how many memories rest on the rows it changes", async () => {
    // The preview samples 2 of the 4 rows it changes, so the count is a lower bound.
    vi.mocked(api.rollbackNamespace).mockResolvedValueOnce({
      reinstate: 3,
      remove: 1,
      truncated: false,
      sample: [{ memory_key: "a" }, { memory_key: "b" }],
    });
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<RepairsPanel />);
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-02T03:04");
    await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
    await waitFor(() =>
      expect(confirmAction).toHaveBeenCalledWith(
        expect.objectContaining({
          message: expect.stringContaining("At least 12 memories rest on rows this rollback changes."),
        }),
      ),
    );
  });

  it("a truncated preview's confirm says more change past the bound, not that it counts the first keys", async () => {
    // The counts can take in memories past the bound, so they may exceed it.
    vi.mocked(api.rollbackNamespace).mockResolvedValueOnce({ reinstate: 7000, remove: 1, truncated: true });
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<RepairsPanel />);
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-02T03:04");
    await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
    await waitFor(() =>
      expect(confirmAction).toHaveBeenCalledWith(
        expect.objectContaining({
          message:
            "7000 memories go back to their version then and 1 created since are deleted. More change past this run's bound: run it again for them.",
        }),
      ),
    );
  });

  it("a rollback whose plan holds keys lists them and asks for no confirmation", async () => {
    const plan = {
      reinstate: 60,
      remove: 0,
      truncated: false,
      held: [
        {
          memory_key: "metric/net_revenue/definition",
          suite: "finance",
          revision: 3,
          state: "missing",
          content_sha256: "390a6187",
        },
        // A memory graded high names no hash, and a narrowed token reads no state.
        { memory_key: "metric/net_revenue/scope", suite: "finance", revision: 3, state: "", content_sha256: "" },
      ],
      held_total: 51,
    };
    vi.mocked(api.rollbackNamespace).mockResolvedValueOnce(plan);
    render(<RepairsPanel />);
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-02T03:04");
    await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Not rolled back: a required regression suite holds 51 of these memories. Have the suite's runner record passing results for each content hash, or turn the requirement off on the suite's page, then roll back again.",
    );
    expect(alert).toHaveTextContent(
      "metric/net_revenue/definition: suite finance, revision 3, missing, content hash 390a6187",
    );
    expect(alert).toHaveTextContent("metric/net_revenue/scope: suite finance, revision 3and 49 more");
    expect(within(alert).getByRole("link", { name: /^How a runner records results/ })).toHaveAttribute(
      "href",
      expect.stringContaining("regression-suites"),
    );
    // The preview alone: no confirmation, no apply, no toast.
    expect(api.rollbackNamespace).toHaveBeenCalledTimes(1);
    expect(confirmAction).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    // Another time is another plan: the alert goes, and a plan that holds nothing is confirmed.
    await userEvent.clear(screen.getByLabelText("As of"));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-03T03:04");
    await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
    await waitFor(() => expect(api.rollbackNamespace).toHaveBeenCalledTimes(3));
    expect(confirmAction).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("the alert of a held plan goes when the next preview holds nothing", async () => {
    vi.mocked(api.rollbackNamespace).mockResolvedValueOnce({
      reinstate: 1,
      remove: 0,
      truncated: false,
      held: [{ memory_key: "metric/net_revenue/definition", suite: "finance", revision: 3 }],
      held_total: 1,
    });
    render(<RepairsPanel />);
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-02T03:04");
    const rollBack = screen.getByRole("button", { name: "Roll back" });
    await userEvent.click(rollBack);
    expect(await screen.findByRole("alert")).toHaveTextContent("holds 1 of these memories");
    await userEvent.click(rollBack);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Rolled back: 3 reinstated, 1 removed", "ok"));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("two held memories under one key are each listed", async () => {
    // Two users' rows under one memory key, both graded high: the entries are alike.
    const entry = { memory_key: "metric/net_revenue/scope", suite: "finance", revision: 3, content_sha256: "" };
    vi.mocked(api.rollbackNamespace).mockResolvedValueOnce({
      reinstate: 2,
      remove: 0,
      truncated: false,
      held: [entry, { ...entry }],
      held_total: 2,
    });
    const errors = vi.spyOn(console, "error");
    render(<RepairsPanel />);
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-02T03:04");
    await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
    const alert = await screen.findByRole("alert");
    expect(within(alert).getAllByText("metric/net_revenue/scope: suite finance, revision 3")).toHaveLength(2);
    expect(errors.mock.calls.map((c) => String(c[0])).filter((m) => m.includes("same key"))).toEqual([]);
    errors.mockRestore();
  });

  it("a plan from a server without the held fields is confirmed as before", async () => {
    render(<RepairsPanel />);
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-02T03:04");
    await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Rolled back: 3 reinstated, 1 removed", "ok"));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message: "3 memories go back to their version then and 1 created since are deleted.",
      }),
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each([
    [
      "could not be read",
      "The label state of the namespace could not be read whole; nothing was planned or written.",
      true,
    ],
    [
      "is past a bound",
      "The label state of the namespace holds more than one read takes; nothing was planned or written. It is refused again until the organization holds less; past its removal-entry bound, an operator can raise LOOM_LABEL_REMOVALS_MAX.",
      false,
    ],
  ])("a rollback preview refused while its label state %s says so once and asks nothing", async (_, message, wait) => {
    // Refused before the rollback ran: `retryable`, though the op is not idempotent.
    const detail = {
      message,
      reason: "label_state_unavailable",
      retry_after_s: 5,
      retryable: true,
      category: "dependency",
    };
    const refusal = new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message, detail, retryAfter: 5 });
    vi.mocked(api.rollbackNamespace).mockRejectedValueOnce(refusal);
    render(<RepairsPanel />);
    await userEvent.type(screen.getByLabelText("As of"), "2000-01-02T03:04");
    await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Repair failed", refusal));
    expect(toastError).toHaveBeenCalledTimes(1);
    // The preview alone: no confirmation, no apply, no other toast.
    expect(api.rollbackNamespace).toHaveBeenCalledTimes(1);
    expect(confirmAction).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    // The toast's words: the server's, never that the rollback may have been saved, and the
    // wait only where a resend can pass.
    const words = humanizeError(refusal, { bare: true });
    expect(words).toContain(message);
    expect(words).not.toContain(MAY_HAVE_SAVED);
    expect(words.includes("Try again in 5 s.")).toBe(wait);
  });

  it("a restore a required suite refuses says so and reports nothing restored", async () => {
    const refusal = Object.assign(new Error("'metric/net_revenue/definition' is held by required regression suite"), {
      code: "CHECKS_REQUIRED",
      status: 409,
    });
    vi.mocked(api.restoreNamespace).mockRejectedValueOnce(refusal);
    render(<RepairsPanel />);
    const file = new File([JSON.stringify({ snapshot_id: "s1" })], "team.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("Snapshot file"), file);
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Repair failed", refusal));
    expect(toast).not.toHaveBeenCalled();
  });

  it("restores a snapshot file into this namespace", async () => {
    render(<RepairsPanel />);
    const file = new File([JSON.stringify({ snapshot_id: "s1" })], "team.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("Snapshot file"), file);
    await waitFor(() => expect(api.restoreNamespace).toHaveBeenCalledWith("acme", "team", { snapshot_id: "s1" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        danger: true,
        message:
          "It holds an unknown number of memories, taken at an unknown time. Its memories replace their current versions here, deleted ones come back, and its grants are active again, including any revoked since.",
      }),
    );
  });

  it("counts only the memories a restore wrote, without the erased ones", async () => {
    vi.mocked(api.restoreNamespace).mockResolvedValueOnce({
      restored: true,
      counts: { memories: 7, erased_skipped: 2 },
    });
    render(<RepairsPanel />);
    const file = new File([JSON.stringify({ source_namespace: "team" })], "team.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("Snapshot file"), file);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Restored 5 memories, 2 skipped as erased", "ok"));
  });

  it("says a snapshot of another namespace brings its members' grants here", async () => {
    render(<RepairsPanel />);
    const payload = { org: "acme", source_namespace: "team-a", created_at: "2000-01-01 00:00:00", memory_count: 3 };
    const file = new File([JSON.stringify(payload)], "team-a.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("Snapshot file"), file);
    await waitFor(() => expect(api.restoreNamespace).toHaveBeenCalled());
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message:
          "It holds 3 memories, taken Jan 1, 2000, 00:00 UTC. It is a snapshot of team-a: its memories are written here, and its members get the grants they had there.",
      }),
    );
  });

  it("names the other org of a snapshot with the same namespace name", async () => {
    render(<RepairsPanel />);
    const payload = { org: "globex", source_namespace: "team", memory_count: 1 };
    const file = new File([JSON.stringify(payload)], "team.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("Snapshot file"), file);
    await waitFor(() => expect(api.restoreNamespace).toHaveBeenCalled());
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ message: expect.stringContaining("It is a snapshot of globex/team:") }),
    );
  });

  it("names the other org of a snapshot that carries no namespace", async () => {
    render(<RepairsPanel />);
    const file = new File([JSON.stringify({ org: "globex" })], "globex.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("Snapshot file"), file);
    await waitFor(() => expect(api.restoreNamespace).toHaveBeenCalled());
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ message: expect.stringContaining("It is a snapshot of globex:") }),
    );
  });

  it("saves the payload alone and says on the page what the file leaves out", async () => {
    vi.mocked(api.snapshotNamespace).mockResolvedValueOnce({
      payload: { snapshot_id: "s1" },
      leftOut: { admitted: 0, kept: 1 },
    });
    render(<RepairsPanel />);
    await userEvent.click(screen.getByRole("button", { name: "Download snapshot" }));
    await waitFor(() => expect(saveJson).toHaveBeenCalledWith({ snapshot_id: "s1" }, "team-snapshot.json"));
    const status = await screen.findByRole("status");
    expect(status).toHaveTextContent(
      "The file holds no memory that carries restricted items or is kept for a person: it leaves out 0 memories " +
        "of them that you can read and 1 memory kept for a person (a memory kept for you is in both counts). " +
        "They stay in team: they are not in the file, and restoring it does not bring them back.",
    );
    expect(status).toHaveTextContent("loom call namespace.snapshot with include_per_item: true carries");
    expect(status).toHaveTextContent("within the collection's bulk_per_item limit; the deployment's backup");
    // The command is set as code, never as Markdown the page would show as written.
    expect(within(status).getByText("loom call namespace.snapshot").tagName).toBe("CODE");
    expect(status.textContent).not.toContain("`");
  });

  it("says nothing more after a download that left nothing out", async () => {
    render(<RepairsPanel />);
    await userEvent.click(screen.getByRole("button", { name: "Download snapshot" }));
    await waitFor(() => expect(saveJson).toHaveBeenCalled());
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("counts the rows a restore wrote as the person's content and opens them in Memories", async () => {
    vi.mocked(api.restoreNamespace).mockResolvedValueOnce({
      restored: true,
      snapshot_id: "s1",
      counts: {
        memories: 4,
        erased_skipped: 0,
        written_as_content: 3,
        kept: 1,
        labelled: 1,
        skipped_foreign_person: 1,
      },
    });
    const searchByTag = vi.fn();
    useStore.setState({ searchByTag });
    render(<RepairsPanel />);
    const file = new File([JSON.stringify({ snapshot_id: "s1" })], "team.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("Snapshot file"), file);
    const status = await screen.findByRole("status");
    expect(status).toHaveTextContent(
      "3 memories in the file could not be verified and were written as your content: 1 kept in your own scope " +
        "and 1 labelled with restricted items. Publish a kept one from Memories to share it. For a deleted " +
        "namespace, the deployment's backup holds its memories with their entries. 1 memory that only another " +
        "person reads was not written.",
    );
    // The file's count less the row only another person reads, which was not written.
    expect(toast).toHaveBeenCalledWith("Restored 3 memories", "ok");
    await userEvent.click(within(status).getByRole("button", { name: "Show them in Memories" }));
    expect(searchByTag).toHaveBeenCalledWith("restored:s1");
  });

  it("counts the kinds' rows a restore left out and does not count them as restored", async () => {
    vi.mocked(api.restoreNamespace).mockResolvedValueOnce({
      restored: true,
      snapshot_id: "s1",
      counts: { memories: 5, erased_skipped: 0, skipped_kind_row_apart: 2 },
    });
    render(<RepairsPanel />);
    const file = new File([JSON.stringify({ snapshot_id: "s1" })], "team.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("Snapshot file"), file);
    const status = await screen.findByRole("status");
    expect(status).toHaveTextContent(
      "2 decisions, requirements, hypotheses or experiments were not written: a label could store each apart from " +
        "the namespace, away from its typed record. They are among the file's rows of those types or tagged " +
        "decision; save the text under a type of no kind and without the decision tag to keep it.",
    );
    expect(within(status).queryByRole("button")).not.toBeInTheDocument();
    expect(toast).toHaveBeenCalledWith("Restored 3 memories", "ok");
  });

  it("offers no link when no restored row was kept or labelled", async () => {
    vi.mocked(api.restoreNamespace).mockResolvedValueOnce({
      restored: true,
      snapshot_id: "s1",
      counts: { memories: 2, erased_skipped: 0, written_as_content: 2 },
    });
    render(<RepairsPanel />);
    const file = new File([JSON.stringify({ snapshot_id: "s1" })], "team.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("Snapshot file"), file);
    const status = await screen.findByRole("status");
    expect(status).toHaveTextContent("0 kept in your own scope and 0 labelled with restricted items");
    // Nothing was kept, so there is nothing to publish.
    expect(status).not.toHaveTextContent("Publish");
    expect(within(status).queryByRole("button")).not.toBeInTheDocument();
  });
});
