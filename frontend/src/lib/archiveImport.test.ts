/** A history import job's words, figures by state, which job Cancel and Undo apply to, and
 *  the command that confirms a preview. */
import { describe, expect, it } from "vitest";
import FIXTURE from "../flows/archiveImport.fixture.json";
import WORDS from "./archiveImportWords.json";
import {
  canCancel,
  canUndo,
  confirmLine,
  errorLine,
  figures,
  isOpen,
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
const PLACE = { org: FIXTURE.org, namespace: FIXTURE.namespace };
const as = (job: Job, over: Partial<Job>): Job => ({ ...job, ...over });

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
    expect(figures(as(DONE, { state: "undoing", undo: { ...DONE.undo!, removed: 30 } })).headline).toBe(
      "30 of 116 documents removed",
    );
    expect(figures(as(DONE, { state: "undo_queued" })).headline).toBe("116 documents to remove");
    expect(figures(UNDONE).headline).toBe(
      "Removed 85 documents; 3 kept by a legal hold; 2 rewritten or removed since the count",
    );
    expect(figures(REFUSED).headline).toBe("");
    expect(figures(as(DONE, { state: "rehydrating" })).headline).toBe("");
  });

  // Fails when a job that ended before a confirm claims to have written its planned count.
  it("says a preview that ended before a confirm wrote nothing", () => {
    expect(figures(as(PREVIEWED, { state: "cancelled" })).headline).toBe(
      "Would have written 120 documents (3,400 messages, 210 threads)",
    );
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
  // nothing a legal hold kept.
  it("offers Undo on an ended import that wrote documents, an undone one only while a hold kept some", () => {
    expect(canUndo(DONE)).toBe(true);
    expect(canUndo(as(DONE, { counts: { ...DONE.counts, documents: 0 } }))).toBe(false);
    expect(canUndo(UNDONE)).toBe(true);
    expect(canUndo(as(UNDONE, { undo: { ...UNDONE.undo!, held: 0 } }))).toBe(false);
    expect(canUndo(RUNNING)).toBe(false);
    expect(canUndo(REFUSED)).toBe(false);
  });

  // Fails when a newer job that wrote nothing hides the undo of the import that did, or
  // Undo is offered while a job is open.
  it("targets the newest undoable job while none is open", () => {
    expect(undoTarget([REFUSED, DONE])).toBe(DONE);
    expect(undoTarget([as(PREVIEWED, { state: "previewing" }), DONE])).toBeNull();
    const newer = as(DONE, { job_id: "ai_000000000000000000000001" });
    expect(undoTarget([newer, DONE])).toBe(newer);
    expect(undoTarget([REFUSED])).toBeNull();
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

  // Fails when an undo that gave the job back its state is not said, or is said of a job
  // that is undone.
  it("says how an undo that gave the job back its state ended", () => {
    const back = as(DONE, { undo: { ...DONE.undo!, outcome: "failed" } });
    expect(stateLine(back)).toBe(`Imported. ${WORDS.undo_outcomes.failed}.`);
    expect(stateLine(UNDONE)).toBe("Undone.");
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
