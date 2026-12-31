import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import { useStore } from "../../lib/state";
import { ExposurePanel } from "./Exposure";

vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return { ...actual, getExposureSummary: vi.fn() };
});

beforeEach(() => useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" } }));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ExposurePanel", () => {
  it("lists each token's reads with its share of the namespace, and reads again for a new window", async () => {
    vi.mocked(api.getExposureSummary).mockResolvedValue({
      namespace_rows: 200,
      rows: [
        {
          actor: "sa:etl",
          agent: "loader",
          distinct_keys: 150,
          calls: 900,
          fraction: 0.75,
          first_hour: "2000-01-01 00:00:00",
          last_hour: "2000-01-01 03:00:00",
        },
      ],
    });
    render(<ExposurePanel />);
    const table = await screen.findByRole("table", { name: "Memory reads by reader" });
    expect(await within(table).findByText("sa:etl")).toBeInTheDocument();
    expect(within(table).getByText("75%")).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: "Last read hour (UTC)" })).toBeInTheDocument();
    expect(within(table).getByText(/03:00/)).toBeInTheDocument();
    expect(screen.queryByText(/open Reads and filter/)).toBeNull();
    expect(screen.getByText("1 row · 200 memories in this namespace")).toBeInTheDocument();
    expect(api.getExposureSummary).toHaveBeenLastCalledWith(
      expect.objectContaining({ namespace: "team" }),
      24,
      200,
      expect.anything(),
    );
    await userEvent.click(screen.getByRole("button", { name: "7 days" }));
    await waitFor(() =>
      expect(api.getExposureSummary).toHaveBeenLastCalledWith(expect.anything(), 168, 200, expect.anything()),
    );
  });

  it("counts one reader using two agents as two rows and explains how to find the keys", async () => {
    vi.mocked(api.getExposureSummary).mockResolvedValue({
      namespace_rows: 1,
      rows: ["search", "report"].map((agent) => ({
        actor: "sa:etl",
        agent,
        distinct_keys: 1,
        calls: 2,
        fraction: 1,
        first_hour: "2000-01-01 00:00:00",
        last_hour: "2000-01-01 03:00:00",
      })),
    });
    render(<ExposurePanel showReads />);
    const table = await screen.findByRole("table", { name: "Memory reads by reader" });
    expect(await within(table).findAllByText("sa:etl")).toHaveLength(2);
    expect(within(table).getByRole("columnheader", { name: "Distinct keys" })).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: "Vs. current size" })).toBeInTheDocument();
    expect(within(table).getAllByText("100%")).toHaveLength(2);
    expect(screen.getByText("2 rows · 1 memory in this namespace")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Each row pairs a reader with an agent. Reading the same key twice counts as one key and two reads.",
        { exact: false },
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("To check individual keys, open Reads and filter by namespace and reader.", { exact: false }),
    ).toBeInTheDocument();
  });

  it("compares previously read keys to the current size without rounding to zero or all", async () => {
    const row = (actor: string, fraction: number) => ({
      actor,
      agent: "a",
      distinct_keys: Math.round(1000 * fraction),
      calls: 1200,
      fraction,
      first_hour: "2000-01-01 00:00:00",
      last_hour: "2000-01-01 00:00:00",
    });
    vi.mocked(api.getExposureSummary).mockResolvedValue({
      namespace_rows: 1000,
      rows: [row("sa:wide", 1.2), row("sa:thin", 0.001), row("sa:nearly", 0.996)],
    });
    render(<ExposurePanel />);
    const table = await screen.findByRole("table", { name: "Memory reads by reader" });
    expect(await within(table).findByText(">100%")).toBeInTheDocument();
    expect(screen.getByText(/can exceed 100% if keys were removed after the read/)).toBeInTheDocument();
    expect(within(table).getByText("<1%")).toBeInTheDocument();
    expect(within(table).getByText("99%")).toBeInTheDocument();
    expect(screen.getByText("3 rows · 1,000 memories in this namespace")).toBeInTheDocument();
  });

  it("names the cut when as many readers came back as it asks for", async () => {
    const row = (i: number) => ({
      actor: `sa:${i}`,
      agent: "a",
      distinct_keys: 1,
      calls: 1,
      fraction: 0.5,
      first_hour: "2000-01-01 00:00:00",
      last_hour: "2000-01-01 00:00:00",
    });
    vi.mocked(api.getExposureSummary).mockResolvedValue({
      namespace_rows: 2,
      rows: Array.from({ length: 200 }, (_, i) => row(i)),
    });
    render(<ExposurePanel />);
    expect(await screen.findByText("Top 200 rows by distinct keys · 2 memories in this namespace")).toBeInTheDocument();
  });

  it("shows reads but no percentage when there are no live memories left", async () => {
    vi.mocked(api.getExposureSummary).mockResolvedValue({
      namespace_rows: 0,
      rows: [
        {
          actor: "sa:leaked",
          agent: "a",
          distinct_keys: 150,
          calls: 900,
          fraction: 0,
          first_hour: "2000-01-01 00:00:00",
          last_hour: "2000-01-01 00:00:00",
        },
      ],
    });
    render(<ExposurePanel />);
    const table = await screen.findByRole("table", { name: "Memory reads by reader" });
    expect(await within(table).findByText("No live memories")).toBeInTheDocument();
    expect(within(table).getByText("150")).toBeInTheDocument();
    expect(within(table).queryByText(/all|%/)).toBeNull();
  });

  it("says why the read failed", async () => {
    vi.mocked(api.getExposureSummary).mockRejectedValue(new Error("offline"));
    render(<ExposurePanel />);
    expect(await screen.findByRole("alert")).toBeInTheDocument();
  });

  it("refreshes an empty summary for the time window the reader chose", async () => {
    const summary = vi.mocked(api.getExposureSummary).mockResolvedValue({ namespace_rows: 1, rows: [] });
    render(<ExposurePanel />);
    expect(await screen.findByText("No recorded reads in this window")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "7 days" }));
    await waitFor(() => expect(summary).toHaveBeenLastCalledWith(expect.anything(), 168, 200, expect.anything()));
    const refresh = await screen.findByRole("button", { name: "Refresh summary" });
    expect(screen.getByText(/For a recent read, wait a minute/)).toBeInTheDocument();
    summary.mockClear().mockResolvedValue({
      namespace_rows: 1,
      rows: [
        {
          actor: "reader@example.com",
          agent: "search",
          calls: 1,
          distinct_keys: 1,
          fraction: 1,
          first_hour: "2000-01-01 03:00:00",
          last_hour: "2000-01-01 03:00:00",
        },
      ],
    });
    await userEvent.click(refresh);
    expect(await screen.findByText("1 row · 1 memory in this namespace")).toBeInTheDocument();
    expect(summary).toHaveBeenCalledTimes(1);
    expect(summary).toHaveBeenCalledWith(expect.objectContaining({ namespace: "team" }), 168, 200, expect.anything());
    expect(screen.queryByRole("button", { name: "Refresh summary" })).toBeNull();
  });
});
