// Health → Workers' governance journal row: the `governance_journal` check of ops.health
// as a badge, its sentence and repair, and the store, coverage and drain fields; nothing
// for an answer without the check; a failed read says so with its request id.
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../../lib/state";
import { GovernanceJournalRow } from "./GovernanceJournalRow";

const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });

function journalCheck(status: "ok" | "warn" | "fail", extra: Record<string, unknown> = {}) {
  return {
    name: "governance_journal",
    status,
    detail:
      status === "ok"
        ? "bucket journal, record 42"
        : "recovery target not met: the journal store's failure domain is not declared",
    repair: status === "ok" ? "" : "set governance_journal_failure_domain to the zone the journal store runs in",
    data: {
      store: "bucket",
      failure_domain: status === "ok" ? "zone-b" : "",
      genesis_appended_at: "2026-03-01T00:00:00+00:00",
      coverage_start: "2026-03-01T00:00:00+00:00",
      first_covered_point: null,
      oldest_undrained_seconds: 3,
      lag_seconds: 1,
      ...extra,
    },
  };
}

function answer(response: () => Response) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => response()),
  );
}

beforeEach(() => {
  useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" } });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("GovernanceJournalRow", () => {
  it("shows a healthy journal with its store, coverage and drain", async () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-06-01T00:00:00Z") });
    answer(() =>
      json({
        overall: "ok",
        checks: [{ name: "op_mix", status: "ok", detail: "", data: {}, repair: "" }, journalCheck("ok")],
      }),
    );
    render(<GovernanceJournalRow />);
    expect(await screen.findByText("Journal healthy")).toBeTruthy();
    expect(screen.getByText("bucket journal, record 42")).toBeTruthy();
    const section = screen.getByRole("region", { name: "Governance journal" });
    const terms = Array.from(section.querySelectorAll("dt")).map((d) => d.textContent);
    const values = Array.from(section.querySelectorAll("dd")).map((d) => d.textContent);
    expect(terms).toEqual([
      "Store",
      "Failure domain",
      "Genesis",
      "Coverage start",
      "First covered restore point",
      "Oldest undrained row",
      "Lag",
    ]);
    // The server's times read as list times, never its raw ISO text.
    expect(values).toEqual(["bucket", "zone-b", "Mar 1", "Mar 1", "none", "3 s", "1 s"]);
    const times = Array.from(section.querySelectorAll("dd time")).map((t) => t.getAttribute("dateTime"));
    expect(times).toEqual(["2026-03-01T00:00:00.000Z", "2026-03-01T00:00:00.000Z"]);
  });

  it("shows an unmet recovery target with its repair", async () => {
    answer(() => json({ overall: "warn", checks: [journalCheck("warn")] }));
    render(<GovernanceJournalRow />);
    expect(await screen.findByText("Recovery target not met")).toBeTruthy();
    expect(screen.getByText(/set governance_journal_failure_domain/)).toBeTruthy();
  });

  it("shows a failing journal", async () => {
    answer(() => json({ overall: "fail", checks: [journalCheck("fail")] }));
    render(<GovernanceJournalRow />);
    expect(await screen.findByText("Journal failing")).toBeTruthy();
  });

  it("shows nothing for an answer without the check", async () => {
    const fetch = vi.fn(async () => json({ overall: "ok", checks: [] }));
    vi.stubGlobal("fetch", fetch);
    const { container } = render(<GovernanceJournalRow />);
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    await waitFor(() => expect(container.textContent).toBe(""));
  });

  it("says a failed read could not be read, with its request id", async () => {
    answer(() => json({ error: { code: "BACKEND_UNAVAILABLE", message: "down" } }, 503, { "X-Request-Id": "req-7" }));
    render(<GovernanceJournalRow />);
    expect(await screen.findByText(/Journal status could not be read/)).toBeTruthy();
    expect(screen.getByText("Request id req-7.")).toBeTruthy();
  });
});
