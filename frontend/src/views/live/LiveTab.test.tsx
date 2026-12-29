import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { checkLiveSource, listLiveSources, setLiveSpec, type LiveSourceRow } from "../../api/live";
import { ApiError } from "../../lib/errors";
import { EMPTY, MAY_HAVE_FINISHED, NOT_SERVED, outcomeTitle } from "../../lib/liveSources";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { orgCapLine, outcomeSummary } from "../../lib/sourceHealthWords";
import { useStore } from "../../lib/state";
import { liveRow } from "../../test/liveRows";
import { ROLE_NAMESPACE, roleState, type TestRole } from "../../test/renderAsRoles";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { detailId, LiveTab, POLL_MS } from "./LiveTab";

vi.mock("../../api/live", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/live")>()),
  checkLiveSource: vi.fn(),
  listLiveSources: vi.fn(),
  setLiveSpec: vi.fn(),
}));

const check = vi.mocked(checkLiveSource);
const list = vi.mocked(listLiveSources);
const setSpec = vi.mocked(setLiveSpec);
const answer = (...rows: LiveSourceRow[]) => list.mockResolvedValue({ sources: rows });
/** Holds the next read until the test releases it. */
function held(): (...rows: LiveSourceRow[]) => Promise<void> {
  let release: (v: { sources: LiveSourceRow[] }) => void = () => {};
  list.mockReturnValueOnce(new Promise((r) => (release = r)));
  return (...rows) => act(async () => release({ sources: rows }));
}
// A check whose answer is lost reads the list again to say whether it finished.
const lostCheck = async () => {
  check.mockRejectedValueOnce(new DOMException("aborted", "AbortError"));
  await userEvent.click(screen.getByRole("button", { name: "Check" }));
};
const MOVED = "2026-12-02T10:00:00Z";

function as(role: TestRole) {
  resetNamespaceRoleCache();
  useStore.setState(roleState(role));
}

const tab = () => render(<LiveTab org="acme" namespace={ROLE_NAMESPACE} />);
const table = () => screen.findByRole("table", { name: "Live sources" });
async function rowOf(name: string): Promise<HTMLElement> {
  const button = await screen.findByRole("button", { name });
  const row = button.closest("tr");
  if (!row) throw new Error(`no row for ${name}`);
  return row;
}
const tick = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(POLL_MS);
  });

beforeEach(() => {
  check.mockReset();
  list.mockReset();
  setSpec.mockReset();
  as("admin");
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  Object.defineProperty(document, "hidden", { configurable: true, value: false });
});

describe("the Live tab", () => {
  // Fails when the tab reads more than once on open, reads another place, or the loading
  // line is not announced (its region mounted with the text).
  it("reads the list once, saying so in a region that was there first", async () => {
    let release: (v: { sources: LiveSourceRow[] }) => void = () => {};
    list.mockReturnValue(new Promise((r) => (release = r)));
    tab();
    const status = screen.getAllByRole("status")[0];
    expect(status).toHaveTextContent("Loading live sources…");
    await act(async () => release({ sources: [] }));
    expect(await screen.findByText(EMPTY)).toBeInTheDocument();
    expect(status).toBeEmptyDOMElement();
    expect(list).toHaveBeenCalledTimes(1);
    expect(list.mock.calls[0][0]).toEqual({ org: "acme", namespace: ROLE_NAMESPACE });
  });

  // Fails when a poll blanks the table with a loading line, or a hidden page still reads.
  it("reads again every 30 s while shown, keeping the table", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer(liveRow());
    tab();
    await table();
    await tick();
    expect(list).toHaveBeenCalledTimes(2);
    expect(screen.getAllByRole("status")[0]).toBeEmptyDOMElement();
    expect(screen.getByRole("table", { name: "Live sources" })).toBeInTheDocument();
    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    await tick();
    expect(list).toHaveBeenCalledTimes(2);
  });

  // Fails when an opened breaker waits for a reload of the page.
  it("shows a breaker that opened at the next poll", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer(liveRow({ breaker: "closed", outcomes_24h: {} }));
    tab();
    expect(within(await rowOf("events")).getByText("Closed")).toBeInTheDocument();
    const opened = new Date(Date.now() - 60_000).toISOString();
    answer(liveRow({ breaker: "open", opened_at: opened, outcomes_24h: { "unavailable:breaker_open": 3 } }));
    await tick();
    await waitFor(() => expect(screen.getByText(/^Open/)).toBeInTheDocument());
    const cell = screen.getByText(/^Open/).closest("td");
    expect(cell).toHaveTextContent(/since/);
    expect(cell?.querySelector("time")).not.toBeNull();
  });

  // Fails when a poll aborts the read a check that lost its answer waits on, which then
  // reads as a failed check.
  it("skips a poll while a read runs, so a lost check's read still answers", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer(liveRow());
    tab();
    await userEvent.click(within(await rowOf("events")).getByRole("button", { name: "events" }));
    const release = held();
    await lostCheck();
    await tick();
    expect(list).toHaveBeenCalledTimes(2);
    await release(liveRow({ checked_at: MOVED }));
    expect(await screen.findByText(MAY_HAVE_FINISHED)).toBeInTheDocument();
  });

  // Fails when one read aborts another, or an older answer that lands last replaces the
  // newer one in the table.
  it("answers every read to its caller and shows the newest in the table", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer(liveRow());
    tab();
    await userEvent.click(within(await rowOf("events")).getByRole("button", { name: "events" }));
    list.mockRejectedValueOnce(new ApiError({ status: 503, code: "", message: "the store did not answer" }));
    await tick();
    const retry = await screen.findByRole("button", { name: "Retry" });
    const older = held();
    await lostCheck();
    const newer = held();
    await userEvent.click(retry);
    await newer(liveRow({ breaker: "closed", outcomes_24h: {} }));
    await older(liveRow({ breaker: "open", outcomes_24h: {}, checked_at: MOVED }));
    expect(await screen.findByText(MAY_HAVE_FINISHED)).toBeInTheDocument();
    expect(within(await rowOf("events")).getByText("Closed")).toBeInTheDocument();
  });

  // Fails when the detail's state is not told to a screen reader, or it points at no element.
  it("opens a row's detail inline, its button saying so", async () => {
    answer(liveRow());
    tab();
    const button = within(await rowOf("events")).getByRole("button", { name: "events" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    // The toggle shows which way it is with Click UI's chevron, turned while open.
    expect(button.querySelector("svg")).not.toBeNull();
    expect(button.querySelector(".rotate-90")).toBeNull();
    await userEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(button.querySelector(".rotate-90")).not.toBeNull();
    expect(button).toHaveAttribute("aria-controls", detailId("events"));
    expect(document.getElementById(detailId("events"))).toHaveTextContent("Checklist");
    await userEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(document.getElementById(detailId("events"))).toBeNull();
  });

  // Fails when the cap is repeated per row, shown to a reader the answer gives none, or
  // the detail shows it again.
  it("shows the org cap once above the table for an admin", async () => {
    answer(liveRow({ org_cap: 6 }), liveRow({ name: "metrics", source_id: "src_2", org_cap: 6 }));
    tab();
    await table();
    expect(screen.getAllByText(orgCapLine(6))).toHaveLength(1);
    await userEvent.click(screen.getByRole("button", { name: "events" }));
    expect(screen.getAllByText(orgCapLine(6))).toHaveLength(1);
  });

  // Fails when Rotate is offered for a source that seals no credential.
  it("offers Rotate only where a credential is sealed", async () => {
    answer(
      liveRow(),
      liveRow({ name: "prom", source_id: "src_2", engine: "promql", credential_mode: "none" }),
      liveRow({ name: "tools", source_id: "src_3", engine: "mapped", credential_mode: "connected" }),
    );
    tab();
    await table();
    const user = userEvent.setup();
    const rotateIn = async (name: string) => {
      await user.click(screen.getByRole("button", { name }));
      const detail = document.getElementById(detailId(name)) as HTMLElement;
      const found = within(detail).queryByRole("button", { name: "Rotate credential" });
      await user.click(screen.getByRole("button", { name }));
      return found;
    };
    expect(await rotateIn("events")).not.toBeNull();
    expect(await rotateIn("prom")).toBeNull();
    expect(await rotateIn("tools")).toBeNull();
  });

  // Fails when the column reads `checked_at`, which a timed-out run also moves.
  it("shows the last passing check, not the last run", async () => {
    answer(liveRow({ check_ok_at: "2026-11-01T10:00:00Z", checked_at: "2026-12-01T10:00:00Z" }));
    tab();
    const row = await rowOf("events");
    const time = row.querySelectorAll("td")[6].querySelector("time");
    expect(time).toHaveAttribute("datetime", "2026-11-01T10:00:00.000Z");
  });

  // Fails when a source held for its tier reads Ready in its State cell, which no call is
  // served on, or its detail leaves out the override a namespace admin recorded.
  it("says a source held for its tier is not serving, and shows an override's reason", async () => {
    answer(
      liveRow({
        serving: "ready",
        tier: "production",
        tier_check: { state: "mismatch", tier: "production", deployment_tier: "staging" },
      }),
      liveRow({
        name: "metrics",
        tier: "production",
        tier_check: {
          state: "override",
          tier: "production",
          deployment_tier: "staging",
          override: {
            tier: "production",
            deployment_tier: "staging",
            by: "human:admin@example.com",
            at: "2026-12-01T10:00:00Z",
            reason: "a read-only replica",
          },
        },
      }),
    );
    tab();
    const held = await rowOf("events");
    expect(held.querySelectorAll("td")[2]).toHaveTextContent(
      "Not serving: tier production does not match this staging deployment.",
    );
    const overridden = await rowOf("metrics");
    expect(overridden.querySelectorAll("td")[2]).toHaveTextContent("Ready");
    await userEvent.click(within(overridden).getByRole("button", { name: "metrics" }));
    expect(screen.getByText("Override reason: a read-only replica")).toBeInTheDocument();
  });

  // Fails when the Outcomes cell words a key its own way instead of Health → Sources'.
  it("words the outcomes as Health → Sources does, with every key in its title", async () => {
    const outcomes = { searched: 120, "unavailable:breaker_open": 4 };
    answer(liveRow({ breaker: "closed", outcomes_24h: outcomes }));
    tab();
    const cell = (await rowOf("events")).querySelectorAll("td")[4];
    expect(cell).toHaveTextContent(outcomeSummary(outcomes));
    expect(cell).toHaveAttribute("title", outcomeTitle(outcomes));
    expect(cell.getAttribute("title")).toBe("searched: 120, unavailable:breaker_open: 4");
  });

  it("says when this server serves no live sources, with no table", async () => {
    list.mockRejectedValue(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    tab();
    expect(await screen.findByText(NOT_SERVED)).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("shows a failed read with Retry", async () => {
    list.mockRejectedValueOnce(new ApiError({ status: 503, code: "", message: "the store did not answer" }));
    answer(liveRow());
    tab();
    const alert = await screen.findByRole("alert");
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    await table();
    expect(list).toHaveBeenCalledTimes(2);
  });

  // Fails when a reader below namespace admin is offered what only an admin may do.
  it("shows a viewer the list and the operations, and nothing an admin does", async () => {
    as("viewer");
    answer(liveRow({ checks: null, host: null, login: null, breaker: null, outcomes_24h: null, org_cap: null }));
    tab();
    await userEvent.click(within(await rowOf("events")).getByRole("button", { name: "events" }));
    for (const name of ["Add live source", "Rotate credential", "Remove", "Edit", "Check", "Set spec"])
      expect(screen.queryByRole("button", { name })).toBeNull();
    expect(screen.queryByText("Checklist")).toBeNull();
    expect(screen.getByText("Operations")).toBeInTheDocument();
  });

  // Fails when a spec set to approve later shows no Approve until the next poll.
  it("reads the list again when the spec dialog closes", async () => {
    const digest = "ab".repeat(32);
    answer(liveRow());
    setSpec.mockResolvedValue({
      name: "events",
      digest,
      state: "pending",
      added: ["errors_by_service"],
      changed: [],
      removed: [],
      changes: [],
      header: null,
      hosts_added: [],
    });
    tab();
    await userEvent.click(within(await rowOf("events")).getByRole("button", { name: "events" }));
    await userEvent.click(screen.getByRole("button", { name: "Set spec" }));
    const dialog = screen.getByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("Spec (JSON)"), { target: { value: '{"operations": []}' } });
    await userEvent.click(within(dialog).getByRole("button", { name: "Set spec" }));
    await within(dialog).findByRole("button", { name: `Approve spec ${digest.slice(0, 12)}` });
    expect(list).toHaveBeenCalledTimes(1);
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
  });

  it("offers an admin Add, even with no source yet", async () => {
    answer();
    tab();
    expect(await screen.findByText(EMPTY)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add live source" })).toBeInTheDocument();
  });
});
