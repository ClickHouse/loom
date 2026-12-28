/** A chat source's history import in its details' Jobs section: the newest job's state,
 *  figures and confirm command, the poll while a job is open, Cancel through a confirm, and
 *  Undo's dry run and its name step, each step one layer over the details; refusals in the
 *  dashboard's words, and a call the server did not apply never shown as done. */
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import FIXTURE from "../archiveImport.fixture.json";
import WORDS from "../../lib/archiveImportWords.json";
import type { KnowledgeSourceArchiveImport } from "../../lib/archiveImport";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import type { KnowledgeSourceDetail, SourceCaller } from "../../lib/knowledgeSources";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ROLE_NAMESPACE, roleState } from "../../test/renderAsRoles";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { ConfirmViewport } from "../../components/ConfirmDialog";
import { SourceDetailsDialog } from "../SourceDetailsDialog";
import {
  ArchiveImportJob,
  COUNT_AGAIN,
  ERASED,
  NO_UNDO_COUNT,
  NOT_APPLIED,
  NOTHING_LEFT,
  POLL_MS,
  UNDO,
  changedSince,
} from "./ArchiveImportJob";

type Job = KnowledgeSourceArchiveImport;
const PLACE = { org: "dev", namespace: ROLE_NAMESPACE };
const SOURCE = FIXTURE.source;
const IMPORT = "/v1/knowledge.source.import_archive";
const JOBS = FIXTURE.jobs;
const PREVIEWED = JOBS.previewed.inspect as Job;
const RUNNING = JOBS.running.inspect as Job;
const DONE = JOBS.done_undo_previewed.inspect as Job;
const UNDONE = JOBS.undone.inspect as Job;
const REFUSED = JOBS.refused.inspect as Job;
const ERASED_CONFIRM = JOBS.confirmer_erased.inspect as Job;
const STOPPED = JOBS.stopped_queued.inspect as Job;
const as = (job: Job, over: Partial<Job>): Job => ({ ...job, ...over });
const ADMIN: SourceCaller = {
  subject: "admin@example.com",
  admin: true,
  writer: true,
  platformAdmin: false,
  closed: false,
};

const SLACK: KnowledgeSourceDetail = {
  name: SOURCE,
  kind: "slack",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  created_by: "alice",
  created_at: "",
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "ok",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
  documents: [],
  channels: [],
  archive_imports: [],
};

// What the import op answers next: a body, a failure as [status, detail], or a promise.
type Answer = Record<string, unknown> | [number, unknown];
let answers: (Answer | Promise<Answer>)[];
let inspected: KnowledgeSourceDetail;
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path === "/v1/knowledge.source.inspect") return json(inspected);
  if (path !== IMPORT) return json({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
  const next = (await answers.shift()) ?? [500, { code: "INTERNAL", message: "no answer queued" }];
  return Array.isArray(next) ? json({ detail: next[1] }, next[0]) : json(next);
});
/** The bodies sent to the import op, without the place, the source and `consumer`. */
const sent = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === IMPORT)
    .map(([, init]) => {
      const {
        consumer: _c,
        org: _o,
        namespace: _n,
        name: _s,
        ...body
      } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));
const answer = (job: Job, extra: Record<string, unknown> = {}) => ({ name: SOURCE, job, starts_after: "", ...extra });
const counted = (documents: number, expires = "2099-01-01T00:00:00+00:00"): Job =>
  as(DONE, { undo: { ...DONE.undo!, documents, preview_sha256: "f".repeat(64), expires_at: expires } });
const group = () => screen.getByRole("group", { name: `History import of ${SOURCE}` });
const stateLine = () => within(group()).getAllByRole("status")[0];
const noteLine = () => within(group()).getAllByRole("status")[1];

beforeEach(() => {
  vi.clearAllMocks();
  answers = [];
  inspected = SLACK;
  useStore.setState(roleState("admin"));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function show(jobs: Job[], reload = vi.fn(), onChanged = vi.fn()) {
  const view = render(
    <>
      <ArchiveImportJob place={PLACE} source={SOURCE} jobs={jobs} reload={reload} onChanged={onChanged} />
      <ConfirmViewport />
    </>,
  );
  return { ...view, reload, onChanged };
}

/** The details of a chat source whose inspect answer lists `jobs`, opened as the Library
 *  opens them, for the cases about the steps over the details. */
async function details(jobs: Job[]) {
  inspected = { ...SLACK, archive_imports: jobs };
  render(
    <>
      <SourceDetailsDialog
        org={PLACE.org}
        namespace={PLACE.namespace}
        name={SOURCE}
        noun="namespace"
        caller={ADMIN}
        onChanged={() => {}}
        onClose={() => {}}
      />
      <ConfirmViewport />
    </>,
  );
  await screen.findByRole("group", { name: `History import of ${SOURCE}` });
  return userEvent.setup();
}

describe("the newest job", () => {
  // Fails when a preview's figures, its confirm-by time or its command are missing, the
  // command drops the org or the job or carries the hash, or the dashboard offers a confirm.
  it("shows a preview's figures and the command that confirms it, with no confirm control", async () => {
    const { container } = show([PREVIEWED]);
    expect(stateLine()).toHaveTextContent(`${WORDS.states.previewed}.`);
    expect(screen.getByText(/^Will write 120 documents/)).toBeInTheDocument();
    expect(screen.getByText("Confirm by")).toBeInTheDocument();
    expect(screen.getByText("Confirm it with this command:")).toBeInTheDocument();
    const command = container.querySelector("pre");
    expect(command).toHaveTextContent(
      `--org dev --namespace ${ROLE_NAMESPACE} --name ${SOURCE} --job ${PREVIEWED.job_id}`,
    );
    expect(command?.textContent).not.toContain(PREVIEWED.preview_sha256);
    expect(screen.getByRole("button", { name: "Copy the confirm command" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy job id" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Confirm/ })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when an empty preview offers a confirm, or an expired or replaced one still does.
  it("offers no confirm for an empty, expired or replaced preview", () => {
    show([as(PREVIEWED, { preview: { ...PREVIEWED.preview!, documents: 0 } })]);
    expect(screen.getByText("Nothing to import.")).toBeInTheDocument();
    expect(screen.queryByText("Confirm by")).toBeNull();
    expect(document.querySelector("pre")).toBeNull();
    for (const state of ["expired", "superseded"]) {
      cleanup();
      show([as(PREVIEWED, { state })]);
      expect(screen.getByText(/^Would have written 120 documents/)).toBeInTheDocument();
      expect(document.querySelector("pre")).toBeNull();
    }
  });

  // Fails when a preview under way shows no progress before any message is counted.
  it("shows the day files checked while a preview runs", () => {
    const counts = { ...RUNNING.counts, messages: 0, documents: 0, days_read: 12, days_total: 40 };
    show([as(PREVIEWED, { state: "previewing", preview: null, counts })]);
    expect(screen.getByText("Checked 12 of 40 day files; 0 messages read so far")).toBeInTheDocument();
    cleanup();
    show([as(PREVIEWED, { state: "previewing", preview: null, counts: { ...counts, days_total: 0 } })]);
    expect(screen.getByText("0 messages read so far")).toBeInTheDocument();
  });

  // Fails when a running import's count is not shown against its preview's, or the skips,
  // the unread day files and a channel's live status are missing.
  it("shows a running import's figures, skips per reason and the channels not read live", () => {
    show([RUNNING]);
    expect(screen.getByText("40 of 120 documents written; checked 30 of 40 day files")).toBeInTheDocument();
    expect(within(group()).getByText(RUNNING.job_id)).toBeInTheDocument();
    const skipped = within(screen.getByRole("list", { name: "Skipped messages" })).getAllByRole("listitem");
    expect(skipped.map((li) => li.textContent)).toEqual([
      `100 · ${WORDS.skip.live_window}`,
      `20 · ${WORDS.skip.exists_live}`,
    ]);
    expect(screen.getByRole("list", { name: "Not read" })).toHaveTextContent(
      `12 days of files, not read · ${WORDS.skip.not_read_live}`,
    );
    expect(screen.getByRole("list", { name: "Channels the source does not read live" })).toHaveTextContent(
      `random: ${WORDS.live_status.not_held}`,
    );
    expect(screen.getByText("ada@example.com")).toBeInTheDocument();
  });

  // Fails when a confirm whose person a user erasure blanked shows nobody or a raw blank.
  it("says the confirming person was removed after an erasure", () => {
    show([ERASED_CONFIRM]);
    const row = screen.getByText("Confirmed by").nextElementSibling;
    expect(row).toHaveTextContent(ERASED);
  });

  // Fails when a refusal's reason, an error's own words or a pause is not in the state line.
  it("words the error and the pause in the state line", () => {
    show([REFUSED]);
    expect(stateLine()).toHaveTextContent(
      "Refused. The file could not be read as a workspace export: the export holds too many files; export a shorter date range.",
    );
    cleanup();
    show([as(REFUSED, { state: "failed", error: "archive_parts_missing", error_reason: "part_not_found" })]);
    expect(stateLine()).toHaveTextContent(`Failed. ${WORDS.errors.archive_parts_missing}.`);
    cleanup();
    show([as(RUNNING, { paused_reason: "participants_unreadable" })]);
    expect(stateLine()).toHaveTextContent(WORDS.paused.participants_unreadable);
  });

  // Fails when a state this dashboard does not know is hidden or offered an action.
  it("shows an unknown state as sent, with no action", () => {
    show([as(DONE, { state: "rehydrating" })]);
    expect(stateLine()).toHaveTextContent("rehydrating");
    expect(within(group()).queryAllByRole("button", { name: /import|preview/i })).toEqual([]);
  });

  // Fails when the details are not read again while a job is open, the poll goes on after
  // it ends, or the status line is drawn anew instead of changing in place.
  it("reads the details every 15 s while a job is open and stops once it ends", () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    let move: (jobs: Job[]) => void = () => {};
    function Holder() {
      const [jobs, setJobs] = useState([RUNNING]);
      move = setJobs;
      return <ArchiveImportJob place={PLACE} source={SOURCE} jobs={jobs} reload={reload} onChanged={() => {}} />;
    }
    render(<Holder />);
    const line = stateLine();
    expect(line).toHaveTextContent(WORDS.states.running);
    act(() => vi.advanceTimersByTime(POLL_MS));
    expect(reload).toHaveBeenCalledTimes(1);
    act(() => move([as(RUNNING, { state: "done", ended_at: "2026-12-20T13:00:00+00:00" })]));
    expect(stateLine()).toBe(line);
    expect(line).toHaveTextContent(WORDS.states.done);
    act(() => vi.advanceTimersByTime(POLL_MS * 2));
    expect(reload).toHaveBeenCalledTimes(1);
  });
});

describe("Cancel", () => {
  // Fails when a stop or a discard is sent without its confirm, or asks the wrong question;
  // or when the discarded preview, which wrote nothing, takes the Undo of the import before
  // it.
  it("asks through a confirm by what the job is, then sends cancel_job", async () => {
    answers = [answer(as(RUNNING, { state: "cancelling" })), answer(as(PREVIEWED, { state: "cancelled" }))];
    const { reload, onChanged } = show([RUNNING]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Stop import" }));
    const confirm = await screen.findByRole("dialog", { name: "Stop the import?" });
    expect(confirm).toHaveTextContent("Documents already written stay.");
    expect(sent()).toEqual([]);
    await user.click(within(confirm).getByRole("button", { name: "Stop import" }));
    await settle();
    expect(sent()).toEqual([{ cancel_job: RUNNING.job_id }]);
    expect(stateLine()).toHaveTextContent(WORDS.states.cancelling);
    expect(reload).toHaveBeenCalledTimes(1);
    expect(onChanged).toHaveBeenCalledTimes(1);
    cleanup();
    show([PREVIEWED, DONE]);
    await user.click(screen.getByRole("button", { name: "Discard preview" }));
    const discard = await screen.findByRole("dialog", { name: "Discard this preview?" });
    expect(discard).toHaveTextContent("Nothing has been written.");
    await user.click(within(discard).getByRole("button", { name: "Discard preview" }));
    await settle();
    expect(sent()).toEqual([{ cancel_job: RUNNING.job_id }, { cancel_job: PREVIEWED.job_id }]);
    expect(stateLine()).toHaveTextContent(`${WORDS.states.cancelled}.`);
    expect(screen.getByText(/^Would have written 120 documents/)).toBeInTheDocument();
    const undo = screen.getAllByRole("button", { name: UNDO });
    expect(undo).toHaveLength(1);
    expect(screen.getByRole("list", { name: "Earlier imports" })).toContainElement(undo[0]);
  });

  // Fails when a poll's read that lands while the confirm is open drops the stop's answer:
  // the job would read Importing, with its Stop button, until the next read.
  it("updates the job in place when a poll's read lands while the confirm is open", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answers = [answer(as(RUNNING, { state: "cancelling" }))];
    let move: (jobs: Job[]) => void = () => {};
    // The poll's read lists the job again, in a new list; the read after the stop never
    // lands, so the stop's answer stays drawn.
    const reload = vi.fn().mockImplementationOnce(() => move([{ ...RUNNING }]));
    function Holder() {
      const [jobs, setJobs] = useState([RUNNING]);
      move = setJobs;
      return <ArchiveImportJob place={PLACE} source={SOURCE} jobs={jobs} reload={reload} onChanged={() => {}} />;
    }
    render(
      <>
        <Holder />
        <ConfirmViewport />
      </>,
    );
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole("button", { name: "Stop import" }));
    const confirm = await screen.findByRole("dialog", { name: "Stop the import?" });
    act(() => vi.advanceTimersByTime(POLL_MS));
    expect(reload).toHaveBeenCalledTimes(1);
    await user.click(within(confirm).getByRole("button", { name: "Stop import" }));
    await waitFor(() => expect(reload).toHaveBeenCalledTimes(2));
    expect(stateLine()).toHaveTextContent(WORDS.states.cancelling);
    expect(within(group()).queryByRole("button", { name: "Stop import" })).toBeNull();
  });

  // Fails when Escape in the stop's confirm closes the details too, or the focus is lost;
  // or when, once the stop is sent, the focus stays on a button that left.
  it("closes on Escape alone, and moves the focus to the state line once sent", async () => {
    const user = await details([RUNNING]);
    const stop = screen.getByRole("button", { name: "Stop import" });
    await user.click(stop);
    await screen.findByRole("dialog", { name: "Stop the import?" });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Stop the import?" })).toBeNull());
    expect(screen.getByRole("dialog", { name: SOURCE })).toBeInTheDocument();
    await waitFor(() => expect(stop).toHaveFocus());
    answers = [answer(as(RUNNING, { state: "cancelling" }))];
    await user.click(stop);
    const confirm = await screen.findByRole("dialog", { name: "Stop the import?" });
    await user.click(within(confirm).getByRole("button", { name: "Stop import" }));
    await settle();
    await settle();
    expect(stateLine()).toHaveFocus();
  });

  // Fails when a refusal shows the server's code, the fleet's refusal is not the upgrade
  // line, or the call is sent again.
  it("words a refusal, and sends a stop the fleet refused once", async () => {
    answers = [[503, { code: "OVERLOADED", message: "x", reason: "rollout_incomplete", retry_after_s: 30 }]];
    show([RUNNING]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Stop import" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Stop the import?" })).getByRole("button", {
        name: "Stop import",
      }),
    );
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
    expect(sent()).toHaveLength(1);
    expect(stateLine()).toHaveTextContent(WORDS.states.running);
  });

  // Fails when an answer that names the sent field as ignored reads as a stop.
  it("shows a call the server did not apply as a failure", async () => {
    answers = [answer(as(RUNNING, { state: "cancelling" }), { ignored_args: ["cancel_job"] })];
    const { onChanged } = show([RUNNING]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Stop import" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Stop the import?" })).getByRole("button", {
        name: "Stop import",
      }),
    );
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(NOT_APPLIED);
    expect(stateLine()).toHaveTextContent(WORDS.states.running);
    expect(onChanged).not.toHaveBeenCalled();
  });
});

describe("Undo", () => {
  // Fails when Undo is offered for an import that wrote nothing, or an undone one with
  // nothing a legal hold kept, or withheld from one with held documents or one a later undo
  // did not finish, whose failure must show too.
  it("is offered on an ended import that wrote documents, an undone one while a hold kept some or a later undo failed", () => {
    show([as(DONE, { counts: { ...DONE.counts, documents: 0 } })]);
    expect(screen.queryByRole("button", { name: UNDO })).toBeNull();
    cleanup();
    const nothingHeld = { ...UNDONE.undo!, documents: 3, confirmed: 3, removed: 0, held: 0, rewritten: 0 };
    show([as(UNDONE, { undo: nothingHeld })]);
    expect(screen.queryByRole("button", { name: UNDO })).toBeNull();
    cleanup();
    show([UNDONE]);
    expect(screen.getByRole("button", { name: UNDO })).toBeInTheDocument();
    cleanup();
    show([as(UNDONE, { undo: { ...nothingHeld, outcome: "failed" } })]);
    expect(stateLine()).toHaveTextContent(`${WORDS.states.undone}. ${WORDS.undo_outcomes.failed}.`);
    expect(screen.getByText("0 of 3 documents removed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: UNDO })).toBeInTheDocument();
  });

  // Fails when a newer preview that wrote nothing hides the undo of the import that did, or
  // Undo is offered while a job is open.
  it("stays on a done job under a newer refused preview, and leaves while a job is open", async () => {
    answers = [answer(counted(116)), answer(as(DONE, { state: "undo_queued" }))];
    show([REFUSED, DONE]);
    const earlier = within(screen.getByRole("list", { name: "Earlier imports" }));
    expect(earlier.getByText("118 of 120 documents written")).toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(earlier.getByRole("button", { name: UNDO }));
    await user.type(await screen.findByLabelText(/to confirm$/), SOURCE);
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: UNDO }));
    await settle();
    expect(sent().map((b) => b.undo_job)).toEqual([DONE.job_id, DONE.job_id]);
    // The newest job's state line says nothing of the earlier job: the focus goes to its line.
    const queued = earlier.getByText(`${WORDS.states.undo_queued}.`).closest("li");
    expect(queued).toHaveTextContent("116 documents to remove");
    await waitFor(() => expect(queued).toHaveFocus());
    cleanup();
    show([as(PREVIEWED, { state: "previewing", preview: null }), DONE]);
    expect(screen.queryByRole("button", { name: UNDO })).toBeNull();
  });

  // Fails when a job confirmed and then stopped before its import started claims documents
  // written or offers Undo, or hides the Undo of the import before it.
  it("is not offered on a job stopped before its import started, and stays on the import before", () => {
    show([STOPPED]);
    expect(stateLine()).toHaveTextContent(`${WORDS.states.cancelled}.`);
    expect(screen.getByText("Would have written 120 documents (3,400 messages, 210 threads)")).toBeInTheDocument();
    expect(screen.queryByText(/written$/)).toBeNull();
    expect(screen.queryByRole("button", { name: UNDO })).toBeNull();
    cleanup();
    show([STOPPED, DONE]);
    const earlier = within(screen.getByRole("list", { name: "Earlier imports" }));
    expect(earlier.getByText("118 of 120 documents written")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: UNDO })).toEqual([earlier.getByRole("button", { name: UNDO })]);
  });

  // Fails when a server from before the undo mode, which refuses the dry run as a call with
  // no mode, shows its refusal instead of the not-applied line.
  it("shows an undo a server from before the mode refuses as not applied", async () => {
    answers = [
      [422, { code: "MODE_REQUIRED", message: "a dry run needs upload_ids", modes: ["dry_run", "cancel_job"] }],
    ];
    const { onChanged } = show([DONE]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: UNDO }));
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(NOT_APPLIED);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(sent()).toHaveLength(1);
    expect(onChanged).not.toHaveBeenCalled();
  });

  // Fails when an earlier job's line leaves out how its last undo ended.
  it("says on an earlier job's line that its undo failed or stalled", () => {
    const failed = as(DONE, { undo: { ...DONE.undo!, confirmed: 116, removed: 0, outcome: "failed" } });
    show([REFUSED, failed]);
    const earlier = within(screen.getByRole("list", { name: "Earlier imports" }));
    expect(earlier.getByText(`${WORDS.states.done}. ${WORDS.undo_outcomes.failed}.`)).toBeInTheDocument();
    cleanup();
    show([REFUSED, as(UNDONE, { undo: { ...UNDONE.undo!, outcome: "stalled" } })]);
    const undone = within(screen.getByRole("list", { name: "Earlier imports" }));
    expect(undone.getByText(`${WORDS.states.undone}. ${WORDS.undo_outcomes.stalled}.`)).toBeInTheDocument();
  });

  // Fails when an earlier job's undo under way shows no progress or stops the poll.
  it("shows an earlier job's undo under way, and keeps reading while it runs", () => {
    vi.useFakeTimers();
    const undoing = as(DONE, { state: "undoing", undo: { ...DONE.undo!, confirmed: 116, removed: 30 } });
    const { reload } = show([REFUSED, undoing]);
    expect(
      within(screen.getByRole("list", { name: "Earlier imports" })).getByText("30 of 116 documents removed"),
    ).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(POLL_MS));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  // Fails when the undo is confirmed before the source's name is typed, the count is not
  // shown first, or the confirm drops the hash.
  it("sends the dry run, shows its count, and confirms with the hash once the name is typed", async () => {
    answers = [answer(counted(116)), answer(as(DONE, { state: "undo_queued" }))];
    const { onChanged } = show([DONE]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: UNDO }));
    const step = await screen.findByRole("dialog", { name: `Undo the import into ${SOURCE}?` });
    expect(sent()).toEqual([{ undo_job: DONE.job_id, dry_run: true }]);
    expect(step).toHaveTextContent("Undo removes 116 documents this import wrote.");
    const go = within(step).getByRole("button", { name: UNDO });
    expect(go).toBeDisabled();
    await user.type(within(step).getByLabelText(/to confirm$/), "eng");
    expect(go).toBeDisabled();
    await user.type(within(step).getByLabelText(/to confirm$/), "-chat");
    expect(sent()).toHaveLength(1);
    await user.click(go);
    await settle();
    expect(sent()[1]).toEqual({ undo_job: DONE.job_id, confirm: SOURCE, preview_sha256: "f".repeat(64) });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(stateLine()).toHaveTextContent(WORDS.states.undo_queued);
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  // Fails when a dry run with no count or a zero count opens the name step.
  it("opens no step for a dry run with no count or nothing left", async () => {
    answers = [answer(as(DONE, { undo: null })), answer(counted(0))];
    show([DONE]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: UNDO }));
    await settle();
    expect(noteLine()).toHaveTextContent(NO_UNDO_COUNT);
    await user.click(screen.getByRole("button", { name: UNDO }));
    await settle();
    expect(noteLine()).toHaveTextContent(NOTHING_LEFT);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // Fails when a stale confirm keeps the step open, misreads whether the server counted, or
  // loses the focus.
  it("closes the step on a stale count, with the new count when the server counted", async () => {
    const stale = (detail: Record<string, unknown>): Answer => [
      409,
      { code: "PRECONDITION_FAILED", message: "x", reason: "preview_stale", ...detail },
    ];
    answers = [answer(counted(116)), stale({ undo: { documents: 4 } }), answer(counted(4)), stale({})];
    show([DONE]);
    const user = userEvent.setup();
    for (const expected of [changedSince(4), COUNT_AGAIN]) {
      const undo = screen.getByRole("button", { name: UNDO });
      await user.click(undo);
      const step = await screen.findByRole("dialog");
      await user.type(within(step).getByLabelText(/to confirm$/), `${SOURCE}{Enter}`);
      await settle();
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(noteLine()).toHaveTextContent(expected);
      await waitFor(() => expect(undo).toHaveFocus());
    }
  });

  // Fails when a count past its expiry stays confirmable, or the hook is given milliseconds
  // and closes the step at once.
  it("closes the step when its count expires", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answers = [answer(counted(116, new Date(Date.now() + 60_000).toISOString()))];
    show([DONE]);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole("button", { name: UNDO }));
    await screen.findByRole("dialog");
    act(() => vi.advanceTimersByTime(30_000));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(31_000));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(noteLine()).toHaveTextContent(COUNT_AGAIN);
  });

  // Fails when a confirm that lands past the expiry, before the timer ran, is sent; or when
  // the expiry closes the step over a confirm in flight, whose answer then queues the undo
  // under a line that says to count again.
  it("sends no confirm past the expiry, and leaves one in flight to its answer", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let resolve: (a: Answer) => void = () => {};
    const inFlight = new Promise<Answer>((r) => {
      resolve = r;
    });
    const expires = (s: number) => new Date(Date.now() + s * 1000).toISOString();
    answers = [answer(counted(116, expires(60))), answer(counted(116, expires(180))), inFlight];
    show([DONE]);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole("button", { name: UNDO }));
    let step = await screen.findByRole("dialog");
    await user.type(within(step).getByLabelText(/to confirm$/), SOURCE);
    // The clock passes the expiry and the click lands before the timer reads it.
    act(() => {
      vi.setSystemTime(Date.now() + 61_000);
      fireEvent.click(within(step).getByRole("button", { name: UNDO }));
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(noteLine()).toHaveTextContent(COUNT_AGAIN);
    expect(sent()).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: UNDO }));
    step = await screen.findByRole("dialog");
    await user.type(within(step).getByLabelText(/to confirm$/), `${SOURCE}{Enter}`);
    act(() => vi.advanceTimersByTime(121_000));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    resolve(answer(as(DONE, { state: "undo_queued" })));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(stateLine()).toHaveTextContent(WORDS.states.undo_queued);
    expect(noteLine().textContent).toBe("");
    expect(sent()).toHaveLength(3);
  });

  // Fails when Escape in the name step closes the details too or loses the focus, when Enter
  // does not confirm a matching name, or when the focus stays on a button that left.
  it("closes on Escape alone, and moves the focus to the state line once sent", async () => {
    // jsdom lays nothing out: every control counts as shown, as in a browser.
    vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([new DOMRect()] as unknown as DOMRectList);
    answers = [answer(counted(116)), answer(counted(116)), answer(as(DONE, { state: "undo_queued" }))];
    const user = await details([DONE]);
    const undo = screen.getByRole("button", { name: UNDO });
    await user.click(undo);
    const step = await screen.findByRole("dialog", { name: `Undo the import into ${SOURCE}?` });
    await waitFor(() => expect(within(step).getByLabelText(/to confirm$/)).toHaveFocus());
    expect(await axeViolations(document.body)).toEqual([]);
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: /^Undo the import/ })).toBeNull());
    expect(screen.getByRole("dialog", { name: SOURCE })).toBeInTheDocument();
    await waitFor(() => expect(undo).toHaveFocus());
    await user.keyboard("{Enter}");
    await user.type(await screen.findByLabelText(/to confirm$/), `${SOURCE}{Enter}`);
    await settle();
    await settle();
    expect(sent()).toHaveLength(3);
    expect(stateLine()).toHaveFocus();
  });
});
