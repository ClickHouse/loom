import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Coverage } from "../api";
import { axeViolations } from "../test/axe";
import { PastTimeControl, usePastTime } from "./PastTimeControl";

// The control of a read of the past: its two times live in the address, and it says what
// the answer shown covers.

const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: "2030-01-31T09:00:00Z",
  as_of: null,
  namespace: "team",
  complete: true,
  gaps: [],
  summary: "Memory as recorded at 2030-01-31 09:00:00 UTC in team. Complete.",
};

function Harness({ coverage = null }: { coverage?: Coverage | null }) {
  const [time, setTime] = usePastTime();
  return (
    <>
      <PastTimeControl time={time} onChange={setTime} coverage={coverage} />
      <output data-testid="chosen">{`${time.knownAsOf ?? "-"}|${time.asOf ?? "-"}`}</output>
    </>
  );
}

const search = () => new URLSearchParams(window.location.search);

beforeEach(() => window.history.replaceState({}, "", "/memories?memory=k"));
afterEach(() => {
  cleanup();
  window.history.replaceState({}, "", "/");
});

describe("PastTimeControl", () => {
  it("keeps the two times in the address, beside what it already holds", async () => {
    render(<Harness />);
    await userEvent.type(screen.getByLabelText("As recorded at"), "2030-01-31T09:00:00Z");
    await userEvent.type(screen.getByLabelText("About the date"), "2029-06-01");
    // Nothing moves until the form is sent: a half-typed time is not a read.
    expect(search().get("known_as_of")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show" }));
    expect(search().get("known_as_of")).toBe("2030-01-31T09:00:00Z");
    expect(search().get("as_of")).toBe("2029-06-01");
    expect(search().get("memory")).toBe("k");
    expect(screen.getByTestId("chosen").textContent).toBe("2030-01-31T09:00:00Z|2029-06-01");
  });

  it("opens on the times the address names, and Today drops them", async () => {
    window.history.replaceState({}, "", "/memories?memory=k&known_as_of=2030-01-31T09%3A00%3A00Z");
    render(<Harness />);
    expect(screen.getByLabelText("As recorded at")).toHaveValue("2030-01-31T09:00:00Z");
    expect(screen.getByLabelText("About the date")).toHaveValue("");
    await userEvent.click(screen.getByRole("button", { name: "Today" }));
    expect(search().has("known_as_of")).toBe(false);
    expect(search().has("as_of")).toBe(false);
    expect(screen.getByTestId("chosen").textContent).toBe("-|-");
    expect(screen.queryByRole("button", { name: "Today" })).toBeNull();
  });

  it("shows the coverage sentence with a complete mark, and no gaps to open", async () => {
    const { container } = render(<Harness coverage={COVERAGE} />);
    const line = within(screen.getByTestId("past-time-coverage"));
    expect(line.getByText(COVERAGE.summary)).toBeInTheDocument();
    expect(line.getByText("complete")).toBeInTheDocument();
    expect(line.queryByRole("button")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("marks an answer with gaps incomplete and opens them", async () => {
    const gaps = [
      { kind: "memory", reason: "retention_window", count: null },
      { kind: "memory", reason: "date_not_stated", count: 2 },
    ];
    render(<Harness coverage={{ ...COVERAGE, complete: false, gaps, summary: "Incomplete." }} />);
    const line = within(screen.getByTestId("past-time-coverage"));
    expect(line.getByText("incomplete")).toBeInTheDocument();
    expect(screen.queryByText("Keys past the retention window may have left.")).toBeNull();
    await userEvent.click(line.getByRole("button", { name: "2 gaps" }));
    expect(await screen.findByText("Keys past the retention window may have left.")).toBeInTheDocument();
    expect(screen.getByText("The answer rests on a date the writer did not state. (2)")).toBeInTheDocument();
  });

  it("shows no coverage line while no answer is shown", () => {
    render(<Harness />);
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();
  });
});
