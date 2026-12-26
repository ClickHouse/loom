/** A history import job's words, figures by state, which job Cancel and Undo apply to, and
 *  the command that confirms a preview. */
import { describe, expect, it } from "vitest";
import FIXTURE from "../flows/archiveImport.fixture.json";
import WORDS from "./archiveImportWords.json";
import { ApiError } from "./errors";
import {
  canCancel,
  canUndo,
  confirmLine,
  errorLine,
  figures,
  imported,
  isOpen,
  modeNotServed,
  stateLine,
  undoTarget,
  words,
  type KnowledgeSourceArchiveImport,
  type WordKind,
} from "./archiveImport";

type Job = KnowledgeSourceArchiveImport;
const JOBS = FIXTURE.jobs;
const PREVIEWED = JOBS.previewed.inspect as Job;
const RUNNING = JOBS.running.inspect as Job;
const DONE = JOBS.done_undo_previewed.inspect as Job;
const UNDONE = JOBS.undone.inspect as Job;
const REFUSED = JOBS.refused.inspect as Job;
// Confirmed, then stopped before its import started: its counts are still the preview's.
const STOPPED = JOBS.stopped_queued.inspect as Job;
const PLACE = { org: FIXTURE.org, namespace: FIXTURE.namespace };
const as = (job: Job, over: Partial<Job>): Job => ({ ...job, ...over });
// Undone, then undone again after a hold was released: the second undo failed, and gave the
// job back `undone` with the figures it reached, nothing held among them.
const UNDO_FAILED = { ...UNDONE.undo!, documents: 3, confirmed: 3, removed: 0, held: 0, rewritten: 0 };
const UNDONE_AGAIN_FAILED = as(UNDONE, { undo: { ...UNDO_FAILED, outcome: "failed" } });

describe("words", () => {
  // Fails when a code of the table reads as anything but its words, or an unknown code is
  // dropped or reworded.
  it("words every code of the table, and shows an unknown code as sent", () => {
    for (const [kind, table] of Object.entries(WORDS) as [WordKind, Record<string, string>][])
      for (const [code, text] of Object.entries(table)) expect(words(kind, code)).toBe(text);
    expect(words("states", "rehydrating")).toBe("rehydrating");
    expect(words("skip", "toString")).toBe("toString");
  });
});

describe("figures", () => {
  // Fails when a state shows the wrong counts or line: a preview's figures until its import
  // starts, the job's own as they rise.
  it("shows each state's counts and line", () => {
    const counting = { ...RUNNING.counts, messages: 0, documents: 0, days_read: 12, days_total: 40 };
    expect(figures(as(PREVIEWED, { state: "previewing", preview: null, counts: counting })).headline).toBe(
      "Checked 12 of 40 day files; 0 messages read so far",
    );
    expect(
      figures(as(PREVIEWED, { state: "previewing", preview: null, counts: { ...counting, days_total: 0 } })).headline,
    ).toBe("0 messages read so far");
    expect(figures(PREVIEWED)).toEqual({
      counts: PREVIEWED.preview,
      headline: "Will write 120 documents (3,400 messages, 210 threads); 8 already held by live sync",
    });
    const empty = { ...PREVIEWED.preview!, documents: 0 };
    expect(figures(as(PREVIEWED, { preview: empty })).headline).toBe("Nothing to import.");
    for (const state of ["expired", "superseded"])
      expect(figures(as(PREVIEWED, { state })).headline).toBe(
        "Would have written 120 documents (3,400 messages, 210 threads)",
      );
    expect(figures(as(RUNNING, { state: "queued" })).headline).toBe("Will write 120 documents");
    expect(figures(RUNNING)).toEqual({
      counts: RUNNING.counts,
      headline: "40 of 120 documents written; checked 30 of 40 day files",
    });
    expect(figures(as(RUNNING, { state: "cancelling" })).headline).toBe(
      "40 of 120 documents written; checked 30 of 40 day files",
    );
    expect(figures(DONE).headline).toBe("118 of 120 documents written");
    expect(figures(as(DONE, { counts: { ...DONE.counts, documents: 120 } })).headline).toBe("120 documents written");
    expect(figures(as(DONE, { state: "undoing", undo: { ...DONE.undo!, confirmed: 116, removed: 30 } })).headline).toBe(
      "30 of 116 documents removed",
    );
    // An older server sends no `confirmed`: the count is the dry run's.
    expect(
      figures(as(DONE, { state: "undoing", undo: { ...DONE.undo!, confirmed: undefined, removed: 30 } })).headline,
    ).toBe("30 of 116 documents removed");
    expect(figures(as(DONE, { state: "undo_queued" })).headline).toBe("116 documents to remove");
    expect(figures(UNDONE).headline).toBe(
      "Removed 85 documents; 3 kept by a legal hold; 2 rewritten or removed since the count",
    );
    // An undo that did not finish shows how far it got, against the count it was confirmed
    // with, not a newer dry run's.
    const again = { ...UNDO_FAILED, documents: 2, removed: 1, outcome: "stalled" };
    expect(figures(as(UNDONE, { undo: again })).headline).toBe("1 of 3 documents removed");
    expect(figures(REFUSED).headline).toBe("");
    expect(figures(as(DONE, { state: "rehydrating" })).headline).toBe("");
  });

  // Fails when a job that ended before its import started claims to have written its
  // planned count: a discarded preview, or one confirmed and then stopped or stalled while
  // queued.
  it("says a job that ended before its import started wrote nothing", () => {
    const would = "Would have written 120 documents (3,400 messages, 210 threads)";
    expect(figures(as(PREVIEWED, { state: "cancelled" })).headline).toBe(would);
    expect(figures(STOPPED)).toEqual({ counts: STOPPED.preview, headline: would });
    expect(figures(as(STOPPED, { state: "failed", error: "job_stalled" })).headline).toBe(would);
    expect(figures(as(STOPPED, { state: "stalled" })).headline).toBe(would);
    expect(figures(as(DONE, { state: "cancelled" })).headline).toBe("118 of 120 documents written");
    expect(figures(as(PREVIEWED, { state: "cancelling", preview: null })).headline).toBe(
      "Checked 40 of 40 day files; 3,400 messages read so far",
    );
    expect(figures(as(PREVIEWED, { state: "failed", preview: null })).headline).toBe("Nothing written");
  });
});

describe("Cancel and Undo", () => {
  // Fails when an open job, or one this dashboard does not know, reads as ended.
  it("counts the open states, and an unknown one, as open", () => {
    for (const state of ["previewing", "queued", "running", "cancelling", "undo_queued", "undoing", "rehydrating"])
      expect(isOpen(state), state).toBe(true);
    for (const state of ["previewed", "expired", "superseded", "refused", "done", "failed", "cancelled", "stalled"])
      expect(isOpen(state), state).toBe(false);
    expect(["previewing", "previewed", "queued", "running"].filter(canCancel)).toHaveLength(4);
    expect(["cancelling", "done", "undoing", "rehydrating"].some(canCancel)).toBe(false);
  });

  // Fails when Undo is offered for an import that wrote nothing, or for an undone one with
  // nothing a legal hold kept, or withheld from an undone one a later undo did not finish.
  it("offers Undo on an ended import that wrote documents, an undone one while a hold kept some or a later undo failed", () => {
    expect(canUndo(DONE)).toBe(true);
    expect(canUndo(as(DONE, { counts: { ...DONE.counts, documents: 0 } }))).toBe(false);
    expect(canUndo(UNDONE)).toBe(true);
    expect(canUndo(as(UNDONE, { undo: { ...UNDONE.undo!, held: 0 } }))).toBe(false);
    expect(canUndo(UNDONE_AGAIN_FAILED)).toBe(true);
    expect(canUndo(as(UNDONE, { undo: { ...UNDO_FAILED, outcome: "stalled" } }))).toBe(true);
    // An older server sends no outcome: only a hold keeps the Undo.
    expect(canUndo(as(UNDONE, { undo: { ...UNDO_FAILED, outcome: undefined } }))).toBe(false);
    expect(canUndo(RUNNING)).toBe(false);
    expect(canUndo(REFUSED)).toBe(false);
  });

  // Fails when a job whose counts are still its preview's plan reads as an import that wrote
  // them, or one whose import started does not.
  it("tells an import that started from a job that ended before its start", () => {
    for (const job of [RUNNING, DONE, UNDONE]) expect(imported(job), job.job_id).toBe(true);
    for (const job of [PREVIEWED, as(PREVIEWED, { state: "cancelled" }), STOPPED, REFUSED])
      expect(imported(job), job.job_id).toBe(false);
    // A time that does not read as one, on either side, is no start after the confirmation.
    expect(imported(as(DONE, { started_at: "soon" }))).toBe(false);
    expect(imported(as(DONE, { confirmed_at: "soon" }))).toBe(false);
    expect(canUndo(STOPPED)).toBe(false);
    expect(canUndo(as(PREVIEWED, { state: "cancelled" }))).toBe(false);
    expect(canUndo(as(STOPPED, { state: "failed", error: "job_stalled" }))).toBe(false);
  });

  // Fails when a newer job that wrote nothing hides the undo of the import that did, or
  // Undo is offered while a job is open.
  it("targets the newest undoable job while none is open", () => {
    expect(undoTarget([REFUSED, DONE])).toBe(DONE);
    expect(undoTarget([as(PREVIEWED, { state: "cancelled" }), DONE])).toBe(DONE);
    expect(undoTarget([STOPPED, DONE])).toBe(DONE);
    expect(undoTarget([as(PREVIEWED, { state: "previewing" }), DONE])).toBeNull();
    const newer = as(DONE, { job_id: "ai_000000000000000000000001" });
    expect(undoTarget([newer, DONE])).toBe(newer);
    expect(undoTarget([REFUSED])).toBeNull();
  });
});

describe("modeNotServed", () => {
  const refusal = (modes: unknown) =>
    new ApiError({ status: 422, code: "MODE_REQUIRED", message: "x", detail: { code: "MODE_REQUIRED", modes } });
  // Fails when a server from before the undo mode, which refuses an undo as a call with no
  // mode, reads as refusing it for a reason of its own, or a server that serves the mode
  // reads as not serving it.
  it("reads a refusal that lists the modes served without the one sent", () => {
    const before = refusal(["dry_run", "cancel_job"]);
    expect(modeNotServed(before, { undo_job: DONE.job_id, dry_run: true })).toBe(true);
    expect(modeNotServed(before, { undo_job: DONE.job_id, confirm: "x", preview_sha256: "f" })).toBe(true);
    expect(modeNotServed(before, { cancel_job: DONE.job_id })).toBe(false);
    const now = refusal(["dry_run", "confirm", "cancel_job", "undo_job"]);
    expect(modeNotServed(now, { undo_job: DONE.job_id, dry_run: true })).toBe(false);
    expect(modeNotServed(new ApiError({ status: 409, code: "PRECONDITION_FAILED" }), { cancel_job: "x" })).toBe(false);
    expect(modeNotServed(new Error("offline"), { cancel_job: "x" })).toBe(false);
  });
});

describe("the state line", () => {
  // Fails when the reason's words follow any error but the one whose words need them.
  it("follows only an unreadable file with its reason's words", () => {
    expect(errorLine(REFUSED)).toBe(
      "The file could not be read as a workspace export: the export holds too many files; export a shorter date range",
    );
    expect(stateLine(REFUSED)).toBe(
      "Refused. The file could not be read as a workspace export: the export holds too many files; export a shorter date range.",
    );
    const missing = as(REFUSED, { state: "failed", error: "archive_parts_missing", error_reason: "part_not_found" });
    expect(errorLine(missing)).toBe(WORDS.errors.archive_parts_missing);
    expect(stateLine(as(RUNNING, { paused_reason: "screen_unavailable" }))).toBe(
      `Importing. ${WORDS.paused.screen_unavailable}.`,
    );
    expect(errorLine(as(REFUSED, { error_reason: "brand_new" }))).toBe(
      "The file could not be read as a workspace export: brand_new",
    );
  });

  // Fails when an undo that gave the job back its state is not said, a second undo of an
  // undone job included, or is said of an undo that finished.
  it("says how an undo that gave the job back its state ended", () => {
    const back = as(DONE, { undo: { ...DONE.undo!, outcome: "failed" } });
    expect(stateLine(back)).toBe(`Imported. ${WORDS.undo_outcomes.failed}.`);
    expect(stateLine(UNDONE)).toBe("Undone.");
    expect(stateLine(UNDONE_AGAIN_FAILED)).toBe(`Undone. ${WORDS.undo_outcomes.failed}.`);
    // A new undo waits: the outcome of the one before it is not this one's.
    expect(stateLine(as(UNDONE_AGAIN_FAILED, { state: "undo_queued" }))).toBe("Undo queued.");
  });
});

describe("confirmLine", () => {
  // Fails when the line drops the org or the job, carries a hash, or leaves a value a shell
  // would split unquoted.
  it("names the org, namespace, source and job, quoted for a shell, and no hash", () => {
    expect(confirmLine(PLACE, FIXTURE.source, PREVIEWED)).toBe(
      "loom knowledge source import-archive --org acme --namespace eng --name eng-chat --job ai_1a2b3c4d5e6f708192a3b4c5",
    );
    const line = confirmLine({ org: "acme co", namespace: "it's" }, "eng-chat", PREVIEWED);
    expect(line).toContain("--org 'acme co' --namespace 'it'\\''s'");
    expect(line).not.toMatch(/sha256|preview/);
  });
});
