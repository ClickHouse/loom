import { useState } from "react";
import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as api from "../api";
import type { RunRow } from "../api";
import { toast, toastError } from "../components/Toast";
import { useStore } from "../lib/state";
import { RunGrade, type RunGradeFields } from "./RunGrade";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    gradeRun: vi.fn(async () => ({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] })),
  };
});

const identity = { org: "acme", namespace: "team" };
const run = (over: Partial<RunRow> = {}) =>
  ({ run_id: "r1", grade: "", grade_source: "", grade_reason: "", graded_at: "", ...over }) as RunRow;

/** The control over a run its caller holds, as the Runs page holds it: a grade the server
 *  recorded is written into the run the control is given. */
function Held({
  start,
  unavailable,
  onGraded,
}: {
  start: RunRow;
  unavailable?: string;
  onGraded?: (graded: RunGradeFields) => void;
}) {
  const [held, setHeld] = useState(start);
  return (
    <RunGrade
      identity={identity}
      run={held}
      unavailable={unavailable}
      onGraded={(graded) => {
        setHeld({ ...held, ...graded });
        onGraded?.(graded);
      }}
    />
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ whoami: null });
});

describe("RunGrade", () => {
  it("grades a closed run with the reason given and shows the verdict", async () => {
    render(<Held start={run()} />);
    await userEvent.type(screen.getByLabelText("Why (optional)"), "CI went green");
    await userEvent.click(screen.getByRole("button", { name: "Held up" }));
    await waitFor(() =>
      expect(api.gradeRun).toHaveBeenCalledWith(identity, "r1", "pass", "CI went green", "dashboard"),
    );
    expect(await screen.findByText("Graded as held up by dashboard: CI went green")).toBeInTheDocument();
  });

  it("shows a role that cannot grade the verdict, and both grades unavailable with the reason", async () => {
    const reason = "Needs writer on team. An admin of it can grant that.";
    render(<Held start={run({ grade: "fail", grade_source: "ci" })} unavailable={reason} />);
    expect(screen.getByText("Graded as did not hold by ci")).toBeInTheDocument();
    for (const name of ["Regrade: held up", "Regrade: did not hold"]) {
      const b = screen.getByRole("button", { name });
      expect(b).toHaveAttribute("aria-disabled", "true");
      expect(b).toHaveAccessibleDescription(reason);
      await userEvent.click(b);
    }
    expect(api.gradeRun).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Why (optional)")).toBeDisabled();
  });

  it("names the person who graded, and says how many proposals the grade rejected", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "acme" } });
    vi.mocked(api.gradeRun).mockResolvedValueOnce({
      graded: 1,
      skipped_active: 0,
      unchanged: 0,
      proposals_decided: [
        { memory_key: "fact_a", decision: "reject", passes: 0, fails: 3 },
        { memory_key: "fact_b", decision: "reject", passes: 1, fails: 4 },
      ],
    });
    render(<Held start={run()} />);
    await userEvent.click(screen.getByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(api.gradeRun).toHaveBeenCalledWith(identity, "r1", "fail", "", "alice"));
    expect(toast).toHaveBeenCalledWith("Graded: did not hold, 2 proposals rejected", "ok");
    expect(await screen.findByText("Graded as did not hold by alice")).toBeInTheDocument();
  });

  it("shows a run's existing verdict and offers a regrade", () => {
    render(<Held start={run({ grade: "fail", grade_source: "ci", grade_reason: "red" })} />);
    expect(screen.getByText("Graded as did not hold by ci: red")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Regrade: held up" })).toBeInTheDocument();
  });

  it("says a run still active was not graded, and a verdict it already had was not changed", async () => {
    vi.mocked(api.gradeRun)
      .mockResolvedValueOnce({ graded: 0, skipped_active: 1, unchanged: 0, proposals_decided: [] })
      .mockResolvedValueOnce({ graded: 0, skipped_active: 0, unchanged: 1, proposals_decided: [] });
    render(<Held start={run()} />);
    await userEvent.click(screen.getByRole("button", { name: "Held up" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("The run is still active; it can be graded once it ends.", "info"),
    );
    expect(screen.queryByText(/Graded as/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Held up" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Already graded as held up", "info"));
    // The run on screen showed no verdict: it takes the one the server holds.
    expect(await screen.findByText("Graded as held up by dashboard")).toBeInTheDocument();
  });

  // Fails when a changed grade reaches nobody, so the page behind keeps the grade it read
  // before; when a grade the server already holds stays off a run on screen that shows none
  // (the answer that recorded it was lost); or when a grade of a run still active is told as
  // one.
  it("tells its caller each grade the server holds that the run on screen does not show", async () => {
    const onGraded = vi.fn();
    vi.mocked(api.gradeRun)
      .mockResolvedValueOnce({ graded: 0, skipped_active: 1, unchanged: 0, proposals_decided: [] })
      .mockResolvedValueOnce({ graded: 0, skipped_active: 0, unchanged: 1, proposals_decided: [] });
    render(<Held start={run()} onGraded={onGraded} />);
    await userEvent.type(screen.getByLabelText("Why (optional)"), " flaky ");
    await userEvent.click(screen.getByRole("button", { name: "Did not hold" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("The run is still active; it can be graded once it ends.", "info"),
    );
    expect(onGraded).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Already graded as did not hold", "info"));
    expect(onGraded).toHaveBeenCalledTimes(1);
    expect(onGraded).toHaveBeenLastCalledWith({ grade: "fail", grade_source: "dashboard", grade_reason: "flaky" });
    await userEvent.click(screen.getByRole("button", { name: "Regrade: held up" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Graded: held up", "ok"));
    expect(onGraded).toHaveBeenCalledTimes(2);
    expect(onGraded).toHaveBeenLastCalledWith({ grade: "pass", grade_source: "dashboard", grade_reason: "flaky" });
  });

  // Fails when an answer that changed nothing is told as a grade made over a run on screen
  // that already shows it: the page behind would read its list again for nothing.
  it("tells its caller nothing of a grade the run on screen already shows", async () => {
    const onGraded = vi.fn();
    vi.mocked(api.gradeRun).mockResolvedValueOnce({
      graded: 0,
      skipped_active: 0,
      unchanged: 1,
      proposals_decided: [],
    });
    render(
      <Held start={run({ grade: "fail", grade_source: "dashboard", grade_reason: "flaky" })} onGraded={onGraded} />,
    );
    await userEvent.type(screen.getByLabelText("Why (optional)"), " flaky ");
    await userEvent.click(screen.getByRole("button", { name: "Regrade: did not hold" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Already graded as did not hold", "info"));
    expect(onGraded).not.toHaveBeenCalled();
    expect(screen.getByText("Graded as did not hold by dashboard: flaky")).toBeInTheDocument();
  });

  // Fails when a grade the server refused, or one that never answered, is told as one made.
  it("tells its caller nothing of a grade that failed", async () => {
    const onGraded = vi.fn();
    const down = new Error("the run store did not answer");
    vi.mocked(api.gradeRun).mockRejectedValueOnce(down);
    render(<Held start={run()} onGraded={onGraded} />);
    await userEvent.click(screen.getByRole("button", { name: "Held up" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Grade failed", down));
    expect(onGraded).not.toHaveBeenCalled();
    expect(screen.queryByText(/Graded as/)).toBeNull();
  });

  // Fails when the control keeps a verdict of its own: it and the page's status, which
  // draws the run, can then name two verdicts for one run.
  it("draws the verdict of the run it is given, and the next one that run takes", () => {
    const graded = (over: Partial<RunRow>) => <RunGrade identity={identity} run={run(over)} onGraded={vi.fn()} />;
    const { rerender } = render(graded({ grade: "pass", grade_source: "ci" }));
    expect(screen.getByText("Graded as held up by ci")).toBeInTheDocument();
    rerender(graded({ grade: "fail", grade_source: "alice", grade_reason: "red" }));
    expect(screen.getByText("Graded as did not hold by alice: red")).toBeInTheDocument();
    expect(screen.queryByText(/held up by ci/)).toBeNull();
  });

  it("counts the proposals an unchanged grade rejected", async () => {
    vi.mocked(api.gradeRun).mockResolvedValueOnce({
      graded: 0,
      skipped_active: 0,
      unchanged: 1,
      proposals_decided: [{ memory_key: "fact_a", decision: "reject", passes: 1, fails: 3 }],
    });
    render(<Held start={run({ grade: "pass", grade_source: "dashboard" })} />);
    await userEvent.click(screen.getByRole("button", { name: "Regrade: held up" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Already graded as held up, 1 proposal rejected", "info"));
  });
});
