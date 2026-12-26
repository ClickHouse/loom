import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { gradeRun, type Identity, type RunRow } from "../api";
import { useStore } from "../lib/state";
import { toast, toastError } from "../components/Toast";
import { Unavailable } from "../components/ui/Unavailable";

const VERDICT: Record<string, string> = { pass: "held up", fail: "did not hold" };

/** The grade fields of a run's row that the Runs page draws. */
export type RunGradeFields = Pick<RunRow, "grade" | "grade_source" | "grade_reason">;

/** A closed run's verdict (run.grade): it held up, or it did not, once a person knows. A
 *  run already graded shows its verdict, and a new one replaces it. `unavailable` is why the
 *  caller's role cannot grade: the buttons stay in view, unavailable, with it. The verdict
 *  drawn is `run`'s, so the control and what else draws the run never name two. `onGraded`
 *  is called with each grade the server holds that `run` does not show, for the caller to
 *  write into `run`: one it recorded, and one it already held where `run` shows another (the
 *  answer that recorded it was lost). It is not called with a grade `run` already shows, nor
 *  with one of a run still active. */
export function RunGrade({
  identity,
  run,
  unavailable = null,
  onGraded,
}: {
  identity: Pick<Identity, "org" | "namespace">;
  run: RunRow;
  unavailable?: string | null;
  onGraded: (graded: RunGradeFields) => void;
}) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  // The grade's source names who graded; the server takes at most 64 characters.
  const grader = (useStore((s) => s.whoami?.subject) || "dashboard").slice(0, 64);
  const grade = async (g: "pass" | "fail") => {
    setBusy(true);
    try {
      const made = { grade: g, grade_source: grader, grade_reason: reason.trim() };
      const r = await gradeRun(identity, run.run_id, g, made.grade_reason, grader);
      // Under an owner's `auto` policy any grade, an unchanged one too, rejects the proposals
      // whose failed graded runs reached `reject_after_fails`. No grade accepts a proposal.
      const n = r.proposals_decided.length;
      const rejected = n ? `, ${n} proposal${n === 1 ? "" : "s"} rejected` : "";
      if (r.skipped_active) toast("The run is still active; it can be graded once it ends.", "info");
      else if (r.unchanged) {
        // The server holds exactly this grade: a run on screen that shows another takes it.
        if (run.grade !== g || run.grade_source !== grader || run.grade_reason !== made.grade_reason) onGraded(made);
        toast(`Already graded as ${VERDICT[g]}${rejected}`, "info");
      } else {
        onGraded(made);
        toast(`Graded: ${VERDICT[g]}${rejected}`, "ok");
      }
    } catch (e) {
      toastError("Grade failed", e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-2">
      {run.grade && (
        <p className="text-sm">
          Graded as {VERDICT[run.grade] ?? run.grade}
          {run.grade_source && ` by ${run.grade_source}`}
          {run.grade_reason && `: ${run.grade_reason}`}
        </p>
      )}
      <div className="flex flex-wrap items-end gap-2">
        <TextField
          id="run-grade-reason"
          label="Why (optional)"
          value={reason}
          onChange={setReason}
          maxLength={2000}
          disabled={!!unavailable}
        />
        <Unavailable reason={unavailable}>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void grade("fail")}>
            {run.grade ? "Regrade: did not hold" : "Did not hold"}
          </Button>
        </Unavailable>
        <Unavailable reason={unavailable}>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void grade("pass")}>
            {run.grade ? "Regrade: held up" : "Held up"}
          </Button>
        </Unavailable>
      </div>
    </div>
  );
}
