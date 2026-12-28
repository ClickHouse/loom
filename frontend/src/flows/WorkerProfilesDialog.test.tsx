// The Sources list's Worker profiles dialog: which rows it draws, what each change asks
// first and sends, the sentence for each answer, and the page it reads again after one.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import type { WorkerApprovalResult, WorkerProfileChoice, WorkerProfilesPage } from "../api/knowledgeSources";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { listTimeTitle } from "../lib/format";
import { axeViolations } from "../test/axe";
import { type ForSource, WorkerProfilesDialog } from "./WorkerProfilesDialog";

const api = vi.hoisted(() => ({
  listWorkerProfiles: vi.fn(),
  approveWorkerProfile: vi.fn(),
  requestQualification: vi.fn(),
}));
vi.mock("../api/knowledgeSources", () => ({
  listWorkerProfiles: api.listWorkerProfiles,
  approveWorkerProfile: api.approveWorkerProfile,
  requestQualification: api.requestQualification,
}));

const WORKER = "6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10";
const digest = (pair: string) => pair.repeat(32);
const ENDS =
  "Every source already registered on this profile in this collection ends, whatever you change: its live reads are refused, and a source that keeps copies is retired and its copies are queued for removal.";
const NONE = "No worker profile is provisioned for this organization";
const NO_SOURCE = "until the approval includes live reads.";
const NO_ENROLLMENT = "No account can be connected on this profile until its operator configures enrollment.";
// What a deployment serves only while its operator has turned it on, as a first approval
// and a change say it: for a ticked mode that keeps copies, for team reads, and for both.
const COPIES_SERVED =
  "A source that keeps copies is served only where your operator has turned that on for this deployment.";
const TEAM_SERVED = "Team reads are served only where your operator has turned them on for this deployment.";
const BOTH_SERVED =
  "Sources that keep copies, and team reads, are served only where your operator has turned them on for this deployment.";
/** The words the three sentences share, and no other sentence of a confirmation holds. */
const SERVED = "only where your operator has turned";
/** What every confirmation opens with: the row's two ids, whole. */
const named = (pair: string) => `Worker ${WORKER}, profile ${digest(pair)}.`;

/** A provisioned profile the collection does not approve, as the list answers it. */
function profile(pair: string, over: Partial<WorkerProfileChoice> = {}): WorkerProfileChoice {
  return {
    worker_id: WORKER,
    profile_digest: digest(pair),
    provisioned_modes: ["live", "snapshot"],
    approved_modes: [],
    provisioned_team_access: false,
    approved_team_access: false,
    enrollment_configured: true,
    approval_active: false,
    approval_generation: "0",
    ...over,
  };
}

/** The row of a profile the collection approves for live reads. */
const approved = (pair: string, generation: string, over: Partial<WorkerProfileChoice> = {}) =>
  profile(pair, { approved_modes: ["live"], approval_active: true, approval_generation: generation, ...over });

/** An approval of a profile the routes file dropped, as the list answers it. */
const dropped = (pair: string, generation: string) =>
  profile(pair, {
    provisioned_modes: [],
    enrollment_configured: false,
    approval_active: true,
    approval_generation: generation,
    fields: null,
  });

const page = (profiles: WorkerProfileChoice[], next: WorkerProfilesPage["next_page"] = null): WorkerProfilesPage => ({
  status: "ok",
  profiles,
  next_page: next,
});

const failure = () =>
  new ApiError({
    status: 503,
    code: "BACKEND_UNAVAILABLE",
    message: "the store did not answer",
    requestId: "req-7f3a",
  });

/** The row of the profile whose digest repeats `pair`: a group named by its two ids. */
const row = (pair: string): Promise<HTMLElement> =>
  screen.findByRole("group", { name: `Worker ${WORKER}, profile ${digest(pair)}` });

const box = async (pair: string, name: string) => within(await row(pair)).getByRole("checkbox", { name });
const button = async (pair: string, name: string) => within(await row(pair)).getByRole("button", { name });

/** The dialog, while `shown`, beside the confirm dialog's place, which stays mounted. */
const tree = (shown: boolean, onClose = vi.fn()) => (
  <>
    {shown && <WorkerProfilesDialog org="org-a" namespace="docs" onClose={onClose} />}
    <ConfirmViewport />
  </>
);

function open() {
  const onClose = vi.fn();
  render(tree(true, onClose));
  return onClose;
}

/** Whether no row takes a tick or a press: every checkbox and button of every row is off. */
const rowsOff = () =>
  screen
    .getAllByRole("group", { name: /^Worker / })
    .flatMap((item) => [...within(item).queryAllByRole("checkbox"), ...within(item).getAllByRole("button")])
    .every((control) => control.matches(":disabled"));

/** Press a row's button, then the confirm dialog's button of the name `confirm`. */
async function change(pair: string, press: string, title: string, confirm: string) {
  await userEvent.click(await button(pair, press));
  const dialog = await screen.findByRole("dialog", { name: title });
  await userEvent.click(within(dialog).getByRole("button", { name: confirm }));
}

const revoke = (pair: string) => change(pair, "Revoke approval", "Revoke this approval?", "Revoke approval");

describe("the Worker profiles dialog", () => {
  beforeEach(() => {
    api.listWorkerProfiles.mockResolvedValue(page([]));
  });
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  // Fails when a row the server answers is filtered out or reordered, when an id is cut
  // short of what the administrator compares, or when a mode this dashboard does not
  // know is dropped or sent under another word.
  it("lists every profile the server answers", async () => {
    api.listWorkerProfiles.mockResolvedValue(
      page([
        approved("a1", "3", { provisioned_team_access: true }),
        profile("b2", { enrollment_configured: false }),
        profile("c3", { provisioned_modes: ["live", "archive"] }),
      ]),
    );
    api.approveWorkerProfile.mockResolvedValue({ status: "ok", approval_generation: "1" });
    open();
    const first = await row("a1");
    expect(within(first).getByText(WORKER)).toBeInTheDocument();
    expect(within(first).getByText(digest("a1"))).toBeInTheDocument();
    expect(within(first).getByText("Approved")).toBeInTheDocument();
    expect(first).toHaveTextContent("Your operator allows live reads and snapshots; team reads allowed.");
    expect(first).not.toHaveTextContent("This worker cannot enroll accounts.");
    const second = await row("b2");
    expect(within(second).getByText("Not approved")).toBeInTheDocument();
    expect(second).toHaveTextContent("Your operator allows live reads and snapshots; team reads not allowed.");
    expect(second).toHaveTextContent("This worker cannot enroll accounts.");
    const third = await row("c3");
    expect(third).toHaveTextContent("Your operator allows live reads and archive; team reads not allowed.");
    expect(third).not.toHaveTextContent("This worker cannot enroll accounts.");
    // The server's order, every row.
    expect(screen.getAllByRole("group", { name: /^Worker / })).toEqual([first, second, third]);
    expect(api.listWorkerProfiles).toHaveBeenCalledWith("org-a", "docs", { limit: 20, after: null }, expect.anything());
    // The unknown mode is offered under the word the server sent, and sent as that word.
    await userEvent.click(await box("c3", "archive"));
    await change("c3", "Save approval", "Approve this profile?", "Approve");
    await waitFor(() => expect(api.approveWorkerProfile).toHaveBeenCalledTimes(1));
    expect(api.approveWorkerProfile.mock.calls[0][2]).toMatchObject({ modes: ["archive"] });
  });

  // Fails when a change is sent without its confirmation, when a second change can be
  // sent while the first is unanswered, when the page is not read again, when an unsaved
  // tick outlives the answer it was made against, or when an id reaches the address or
  // the browser's storage.
  it("a first approval asks, then sends the ticked modes with the generation read", async () => {
    api.listWorkerProfiles
      .mockResolvedValueOnce(page([profile("a1"), approved("b2", "1")]))
      .mockResolvedValue(page([approved("a1", "2"), approved("b2", "1")]));
    let answer: (out: WorkerApprovalResult) => void = () => {};
    api.approveWorkerProfile.mockReturnValue(
      new Promise<WorkerApprovalResult>((resolve) => {
        answer = resolve;
      }),
    );
    const address = window.location.href;
    open();
    await userEvent.click(await box("b2", "Snapshots"));
    await userEvent.click(await box("a1", "Live reads"));
    await userEvent.click(await button("a1", "Save approval"));
    const confirm = await screen.findByRole("dialog", { name: "Approve this profile?" });
    expect(confirm).toHaveTextContent(
      `${named("a1")} Members of this collection can then connect their own account on this profile, and its writers can add sources that read through it, for live reads.`,
    );
    expect(confirm).not.toHaveTextContent("Other members can read a live source");
    expect(api.approveWorkerProfile).not.toHaveBeenCalled();
    await userEvent.click(within(confirm).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(api.approveWorkerProfile).toHaveBeenCalledTimes(1));
    expect(api.approveWorkerProfile).toHaveBeenCalledWith("org-a", "docs", {
      workerId: WORKER,
      profileDigest: digest("a1"),
      modes: ["live"],
      teamAccess: false,
      expectedGeneration: "0",
    });
    // Unanswered: no row takes a tick or a second change, a revoke of another row included.
    for (const pair of ["a1", "b2"]) {
      for (const tick of within(await row(pair)).getAllByRole("checkbox")) expect(tick).toBeDisabled();
      expect(await button(pair, "Save approval")).toBeDisabled();
    }
    expect(await button("b2", "Revoke approval")).toBeDisabled();
    expect(api.listWorkerProfiles).toHaveBeenCalledTimes(1);
    answer({ status: "ok", approval_generation: "2" });
    expect(await screen.findByText("Approval saved.")).toHaveAttribute("aria-live", "polite");
    await waitFor(() => expect(api.listWorkerProfiles).toHaveBeenCalledTimes(2));
    expect(api.listWorkerProfiles).toHaveBeenLastCalledWith(
      "org-a",
      "docs",
      { limit: 20, after: null },
      expect.anything(),
    );
    expect(await within(await row("a1")).findByText("Approved")).toBeInTheDocument();
    await waitFor(async () => expect(await box("b2", "Snapshots")).toBeEnabled());
    expect(await box("b2", "Snapshots")).not.toBeChecked();
    expect(api.approveWorkerProfile).toHaveBeenCalledTimes(1);
    expect(window.location.href).toBe(address);
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
  });

  // Fails when a change of an approval does not say that the profile's sources end, when
  // it names neither the row nor the modes it will allow, when Cancel sends it, or when
  // the dialog hands the client a generation that went through a number, which reads the
  // largest one as 9223372036854776000.
  it("a change names its profile, what it will allow and what ends, and Cancel sends nothing", async () => {
    const generation = "9223372036854775807";
    api.listWorkerProfiles.mockResolvedValue(page([approved("a1", generation)]));
    api.approveWorkerProfile.mockResolvedValue({ status: "stale" });
    open();
    await userEvent.click(await box("a1", "Snapshots"));
    await userEvent.click(await button("a1", "Save approval"));
    const confirm = await screen.findByRole("dialog", { name: "Change this approval?" });
    expect(confirm).toHaveTextContent(
      `${named("a1")} The approval will then allow live reads and snapshots. ${ENDS} An owner adds the source again under the new approval. ${COPIES_SERVED}`,
    );
    expect(confirm).not.toHaveTextContent("team reads");
    // The digest has no place to break: the confirmation wraps inside it.
    expect(confirm).toHaveClass("break-words");
    await userEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Change this approval?" })).toBeNull());
    expect(api.approveWorkerProfile).not.toHaveBeenCalled();
    expect(api.listWorkerProfiles).toHaveBeenCalledTimes(1);
    // The ticks are as they were left.
    await change("a1", "Save approval", "Change this approval?", "Change approval");
    await waitFor(() => expect(api.approveWorkerProfile).toHaveBeenCalledTimes(1));
    expect(api.approveWorkerProfile.mock.calls[0][2]).toEqual({
      workerId: WORKER,
      profileDigest: digest("a1"),
      modes: ["live", "snapshot"],
      teamAccess: false,
      expectedGeneration: generation,
    });
  });

  // Fails when a revoke sends a mode or team reads, promises a new approval to add the
  // source under, does not name its row, or leaves out that the profile's sources end or
  // that the accounts people connected stay.
  it("revoke sends no mode and no team reads", async () => {
    const teamed = { provisioned_team_access: true, approved_team_access: true };
    api.listWorkerProfiles
      .mockResolvedValueOnce(page([approved("a1", "4", teamed)]))
      .mockResolvedValue(page([profile("a1", { provisioned_team_access: true, approval_generation: "5" })]));
    api.approveWorkerProfile.mockResolvedValue({ status: "ok", approval_generation: "5" });
    open();
    await userEvent.click(await button("a1", "Revoke approval"));
    const confirm = await screen.findByRole("dialog", { name: "Revoke this approval?" });
    expect(confirm).toHaveTextContent(
      `${named("a1")} Members can no longer connect an account or add a source on this profile here. ${ENDS} Accounts already connected stay connected at the worker until each person disconnects theirs.`,
    );
    expect(confirm).not.toHaveTextContent("adds the source again");
    await userEvent.click(within(confirm).getByRole("button", { name: "Revoke approval" }));
    expect(await screen.findByText("Approval revoked.")).toBeInTheDocument();
    expect(api.approveWorkerProfile).toHaveBeenCalledTimes(1);
    expect(api.approveWorkerProfile).toHaveBeenCalledWith("org-a", "docs", {
      workerId: WORKER,
      profileDigest: digest("a1"),
      modes: [],
      teamAccess: false,
      expectedGeneration: "4",
    });
    expect(await within(await row("a1")).findByText("Not approved")).toBeInTheDocument();
    expect(within(await row("a1")).queryByRole("button", { name: "Revoke approval" })).toBeNull();
  });

  // Fails when team reads is offered on a profile whose operator does not allow it, is
  // approved with no mode, stays ticked after the last mode is unticked, or is shown and
  // never sent.
  it("team reads is offered only where the operator allows it, and only with a mode, and a ticked one is sent", async () => {
    api.listWorkerProfiles.mockResolvedValue(page([profile("a1", { provisioned_team_access: true }), profile("b2")]));
    api.approveWorkerProfile.mockResolvedValue({ status: "ok", approval_generation: "1" });
    open();
    expect(within(await row("b2")).queryByRole("checkbox", { name: "Team reads" })).toBeNull();
    expect(await box("a1", "Team reads")).toBeDisabled();
    await userEvent.click(await box("a1", "Live reads"));
    await userEvent.click(await box("a1", "Team reads"));
    expect(await box("a1", "Team reads")).toBeChecked();
    // Without a mode there is nothing for team reads to belong to.
    await userEvent.click(await box("a1", "Live reads"));
    expect(await box("a1", "Team reads")).not.toBeChecked();
    expect(await box("a1", "Team reads")).toBeDisabled();
    await userEvent.click(await box("a1", "Live reads"));
    await userEvent.click(await box("a1", "Team reads"));
    await userEvent.click(await button("a1", "Save approval"));
    const confirm = await screen.findByRole("dialog", { name: "Approve this profile?" });
    expect(confirm).toHaveTextContent("Other members can read a live source through their own accounts.");
    await userEvent.click(within(confirm).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(api.approveWorkerProfile).toHaveBeenCalledTimes(1));
    expect(api.approveWorkerProfile.mock.calls[0][2]).toMatchObject({ modes: ["live"], teamAccess: true });
  });

  // Fails when an approval that leaves live reads out says that sources can be added, that
  // other members read through their accounts, or that an owner adds a source again: the
  // server lets a source be previewed, registered or linked only under live reads.
  it("an approval without live reads says that no source can be added, with team reads ticked too", async () => {
    const teamed = { provisioned_team_access: true };
    api.listWorkerProfiles.mockResolvedValue(
      page([profile("a1", teamed), approved("b2", "2", { ...teamed, approved_team_access: true })]),
    );
    open();
    await userEvent.click(await box("a1", "Snapshots"));
    await userEvent.click(await box("a1", "Team reads"));
    await userEvent.click(await button("a1", "Save approval"));
    const first = await screen.findByRole("dialog", { name: "Approve this profile?" });
    expect(first).toHaveTextContent(
      `${named("a1")} Members of this collection can then connect their own account on this profile. No source can be added on it ${NO_SOURCE} ${COPIES_SERVED}`,
    );
    for (const untrue of ["can add sources", "Other members", "team reads"])
      expect(first).not.toHaveTextContent(untrue);
    await userEvent.click(within(first).getByRole("button", { name: "Cancel" }));
    // A change that swaps live reads for snapshots, team reads still ticked.
    await userEvent.click(await box("b2", "Live reads"));
    await userEvent.click(await box("b2", "Snapshots"));
    await userEvent.click(await box("b2", "Team reads"));
    await userEvent.click(await button("b2", "Save approval"));
    const change = await screen.findByRole("dialog", { name: "Change this approval?" });
    expect(change).toHaveTextContent(
      `${named("b2")} The approval will then allow snapshots. ${ENDS} No source can be added on this profile ${NO_SOURCE} ${COPIES_SERVED}`,
    );
    for (const untrue of ["adds the source again", "Other members", "team reads"])
      expect(change).not.toHaveTextContent(untrue);
    expect(api.approveWorkerProfile).not.toHaveBeenCalled();
  });

  // Fails when a change that keeps live reads does not say that team reads go with it.
  it("a change that keeps live reads names team reads where they are ticked", async () => {
    api.listWorkerProfiles.mockResolvedValue(page([approved("a1", "2", { provisioned_team_access: true })]));
    open();
    await userEvent.click(await box("a1", "Team reads"));
    await userEvent.click(await button("a1", "Save approval"));
    expect(await screen.findByRole("dialog", { name: "Change this approval?" })).toHaveTextContent(
      `${named("a1")} The approval will then allow live reads, with team reads. ${ENDS} An owner adds the source again under the new approval. ${TEAM_SERVED}`,
    );
  });

  // Fails when a first approval promises a source that keeps copies, or team reads,
  // without saying that a deployment serves each only while its operator has turned it
  // on, or names the one the ticks leave out: the list answers neither switch.
  it("a first approval says where sources that keep copies and team reads are served", async () => {
    api.listWorkerProfiles.mockResolvedValue(page([profile("a1", { provisioned_team_access: true })]));
    open();
    const account = `${named("a1")} Members of this collection can then connect their own account on this profile, and its writers can add sources that read through it,`;
    const others = "Other members can read a live source through their own accounts.";
    const asked = async () => {
      await userEvent.click(await button("a1", "Save approval"));
      return screen.findByRole("dialog", { name: "Approve this profile?" });
    };
    const cancel = async (confirm: HTMLElement) => {
      await userEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "Approve this profile?" })).toBeNull());
    };
    await userEvent.click(await box("a1", "Live reads"));
    await userEvent.click(await box("a1", "Snapshots"));
    const copies = await asked();
    expect(copies).toHaveTextContent(`${account} for live reads and snapshots. ${COPIES_SERVED}`);
    expect(copies).not.toHaveTextContent("team reads");
    await cancel(copies);
    await userEvent.click(await box("a1", "Snapshots"));
    await userEvent.click(await box("a1", "Team reads"));
    const team = await asked();
    expect(team).toHaveTextContent(`${account} for live reads. ${others} ${TEAM_SERVED}`);
    expect(team).not.toHaveTextContent("keeps copies");
    await cancel(team);
    await userEvent.click(await box("a1", "Snapshots"));
    const both = await asked();
    expect(both).toHaveTextContent(`${account} for live reads and snapshots. ${others} ${BOTH_SERVED}`);
    expect(api.approveWorkerProfile).not.toHaveBeenCalled();
  });

  // Fails when a change that will allow a mode that keeps copies, with team reads, leaves
  // out that a deployment serves them only while its operator has turned them on.
  it("a change says where sources that keep copies and team reads are served", async () => {
    api.listWorkerProfiles.mockResolvedValue(page([approved("a1", "2", { provisioned_team_access: true })]));
    open();
    await userEvent.click(await box("a1", "Snapshots"));
    await userEvent.click(await box("a1", "Team reads"));
    await userEvent.click(await button("a1", "Save approval"));
    expect(await screen.findByRole("dialog", { name: "Change this approval?" })).toHaveTextContent(
      `${named("a1")} The approval will then allow live reads and snapshots, with team reads. ${ENDS} An owner adds the source again under the new approval. ${BOTH_SERVED}`,
    );
    expect(api.approveWorkerProfile).not.toHaveBeenCalled();
  });

  // Fails when the sentence on what the operator turns on is drawn whatever is ticked: an
  // approval of live reads alone names nothing that waits on a switch, and a revoke
  // approves nothing.
  it("live reads alone and a revoke say nothing of what the operator turns on", async () => {
    const teamed = { provisioned_team_access: true };
    api.listWorkerProfiles.mockResolvedValue(
      page([
        profile("a1", teamed),
        approved("b2", "2", { ...teamed, approved_modes: ["live", "snapshot"], approved_team_access: true }),
      ]),
    );
    open();
    const asked = async () => {
      await userEvent.click(await button("a1", "Save approval"));
      return screen.findByRole("dialog", { name: "Approve this profile?" });
    };
    // The same row says it once a mode that keeps copies is ticked.
    await userEvent.click(await box("a1", "Live reads"));
    await userEvent.click(await box("a1", "Snapshots"));
    const copies = await asked();
    expect(copies).toHaveTextContent(SERVED);
    await userEvent.click(within(copies).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Approve this profile?" })).toBeNull());
    await userEvent.click(await box("a1", "Snapshots"));
    const alone = await asked();
    expect(alone).toHaveTextContent(
      `${named("a1")} Members of this collection can then connect their own account on this profile, and its writers can add sources that read through it, for live reads.`,
    );
    expect(alone).not.toHaveTextContent(SERVED);
    await userEvent.click(within(alone).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Approve this profile?" })).toBeNull());
    // A revoke of an approval that holds snapshots and team reads.
    await userEvent.click(await button("b2", "Revoke approval"));
    const revoked = await screen.findByRole("dialog", { name: "Revoke this approval?" });
    expect(revoked).toHaveTextContent(`${named("b2")} Members can no longer connect an account`);
    expect(revoked).not.toHaveTextContent(SERVED);
    expect(api.approveWorkerProfile).not.toHaveBeenCalled();
  });

  // Fails when an approval on a worker that enrolls no account says that members can then
  // connect theirs, or that every other member reads a live source through an account of
  // their own: the server answers neither an enrollment nor the start of a connection
  // there, and links a reader only through that reader's connected account.
  it("an approval on a worker that cannot enroll accounts says that no account can be connected", async () => {
    api.listWorkerProfiles.mockResolvedValue(
      page([profile("b2", { enrollment_configured: false, provisioned_team_access: true })]),
    );
    open();
    expect(await row("b2")).toHaveTextContent("This worker cannot enroll accounts.");
    await userEvent.click(await box("b2", "Live reads"));
    await userEvent.click(await button("b2", "Save approval"));
    const withLive = await screen.findByRole("dialog", { name: "Approve this profile?" });
    const writer = `${named("b2")} ${NO_ENROLLMENT} A writer whose account is already connected on it can add sources that read through it, for live reads.`;
    expect(withLive).toHaveTextContent(writer);
    for (const untrue of ["can then connect", "Other members"]) expect(withLive).not.toHaveTextContent(untrue);
    await userEvent.click(within(withLive).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Approve this profile?" })).toBeNull());
    await userEvent.click(await box("b2", "Team reads"));
    await userEvent.click(await button("b2", "Save approval"));
    const withTeam = await screen.findByRole("dialog", { name: "Approve this profile?" });
    expect(withTeam).toHaveTextContent(
      `${writer} Other members whose accounts are already connected can read a live source through them. ${TEAM_SERVED}`,
    );
    for (const untrue of ["can then connect", "through their own accounts"])
      expect(withTeam).not.toHaveTextContent(untrue);
    await userEvent.click(within(withTeam).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Approve this profile?" })).toBeNull());
    await userEvent.click(await box("b2", "Live reads"));
    await userEvent.click(await box("b2", "Snapshots"));
    await userEvent.click(await button("b2", "Save approval"));
    const copies = await screen.findByRole("dialog", { name: "Approve this profile?" });
    expect(copies).toHaveTextContent(
      `${named("b2")} ${NO_ENROLLMENT} No source can be added on it ${NO_SOURCE} ${COPIES_SERVED}`,
    );
    for (const untrue of ["can then connect", "can add sources"]) expect(copies).not.toHaveTextContent(untrue);
  });

  // Fails when a row takes a tick or a change between an answer and the read that follows
  // it: the row still shows what was read before the change, so a change sent from it
  // names the generation the answer moved.
  it("from an answer to the end of the read that follows it, no row takes a tick or a change", async () => {
    let answer: (out: WorkerProfilesPage) => void = () => {};
    // What the rows showed at the moment the page was asked for again.
    const asked: boolean[] = [];
    api.listWorkerProfiles.mockResolvedValueOnce(page([approved("a1", "2"), profile("b2")])).mockImplementationOnce(
      () =>
        new Promise<WorkerProfilesPage>((resolve) => {
          asked.push(rowsOff());
          answer = resolve;
        }),
    );
    api.approveWorkerProfile.mockResolvedValue({ status: "ok", approval_generation: "3" });
    open();
    await revoke("a1");
    await waitFor(() => expect(api.listWorkerProfiles).toHaveBeenCalledTimes(2));
    expect(asked).toEqual([true]);
    expect(await screen.findByText("Approval revoked.")).toBeInTheDocument();
    // Unanswered: the rows are those of the first read, and off.
    expect(await button("a1", "Revoke approval")).toBeDisabled();
    expect(rowsOff()).toBe(true);
    answer(page([profile("a1", { approval_generation: "3" }), profile("b2")]));
    await waitFor(async () => expect(await box("b2", "Snapshots")).toBeEnabled());
    expect(within(await row("a1")).queryByRole("button", { name: "Revoke approval" })).toBeNull();
  });

  // Fails when a confirmation stays over the page after its dialog went away, or when its
  // button then sends the change.
  it("a confirmation left open goes away with the dialog, and nothing is sent", async () => {
    api.listWorkerProfiles.mockResolvedValue(page([approved("a1", "2")]));
    const view = render(tree(true));
    await userEvent.click(await button("a1", "Revoke approval"));
    expect(await screen.findByRole("dialog", { name: "Revoke this approval?" })).toBeInTheDocument();
    view.rerender(tree(false));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Revoke this approval?" })).toBeNull());
    expect(screen.queryByRole("dialog", { name: "Worker profiles" })).toBeNull();
    expect(api.approveWorkerProfile).not.toHaveBeenCalled();
  });

  // Fails when a row that changes nothing, or that approves no mode, can be saved, or
  // when unticking every mode of an approval leaves no word of how to revoke it.
  it("Save approval is off until a tick differs and a mode is ticked", async () => {
    api.listWorkerProfiles.mockResolvedValue(page([approved("a1", "2"), profile("b2")]));
    open();
    const hint = "Tick a mode to approve, or revoke the approval.";
    expect(await button("a1", "Save approval")).toBeDisabled();
    expect(await box("a1", "Live reads")).toBeChecked();
    expect(await row("a1")).not.toHaveTextContent(hint);
    await userEvent.click(await box("a1", "Live reads"));
    expect(await button("a1", "Save approval")).toBeDisabled();
    expect(await row("a1")).toHaveTextContent(hint);
    // Ticked back: what the row approves already.
    await userEvent.click(await box("a1", "Live reads"));
    expect(await button("a1", "Save approval")).toBeDisabled();
    expect(await row("a1")).not.toHaveTextContent(hint);
    await userEvent.click(await box("a1", "Snapshots"));
    expect(await button("a1", "Save approval")).toBeEnabled();
    // A row with no approval has nothing to revoke and nothing to save yet.
    expect(await button("b2", "Save approval")).toBeDisabled();
    expect(await row("b2")).not.toHaveTextContent(hint);
    expect(within(await row("b2")).queryByRole("button", { name: "Revoke approval" })).toBeNull();
    await userEvent.click(await box("b2", "Snapshots"));
    expect(await button("b2", "Save approval")).toBeEnabled();
  });

  // Fails when an approval of a profile the routes file dropped offers a mode the server
  // would refuse, or reads as an approval the operator's modes no longer cover.
  it("a profile the operator no longer provisions offers only Revoke approval", async () => {
    api.listWorkerProfiles.mockResolvedValue(page([dropped("d4", "7")]));
    open();
    const item = await row("d4");
    expect(within(item).getByText("No longer provisioned")).toBeInTheDocument();
    expect(within(item).queryByText("Approval allows nothing now")).toBeNull();
    expect(item).toHaveTextContent(
      "Your operator no longer provisions this profile. Its approval is still stored: revoke it.",
    );
    expect(within(item).queryAllByRole("checkbox")).toHaveLength(0);
    expect(within(item).getAllByRole("button")).toEqual([await button("d4", "Revoke approval")]);
    expect(item).not.toHaveTextContent("Your operator allows");
    expect(item).not.toHaveTextContent("This worker cannot enroll accounts.");
    expect(item).not.toHaveTextContent("field profile");
  });

  // Fails when a stored approval whose modes the operator withdrew reads as approved or
  // as no approval, or cannot be revoked.
  it("an approval that allows nothing now says so", async () => {
    api.listWorkerProfiles.mockResolvedValue(
      page([profile("e5", { approval_active: true, approval_generation: "2" })]),
    );
    open();
    const item = await row("e5");
    expect(within(item).getByText("Approval allows nothing now")).toBeInTheDocument();
    expect(within(item).queryByText("Not approved")).toBeNull();
    expect(await button("e5", "Revoke approval")).toBeEnabled();
    expect(await button("e5", "Save approval")).toBeDisabled();
  });

  // Fails when an answer that stored nothing reads as saved, when the row keeps what it
  // showed before the answer, or when the dialog sends the change again by itself.
  it.each([
    [
      "stale",
      () => Promise.resolve({ status: "stale" }),
      "This approval changed since it was shown. Check it and try again.",
    ],
    ["denied", () => Promise.resolve({ status: "denied" }), "Loom refused the change and stored nothing."],
    ["unavailable", () => Promise.resolve({ status: "unavailable" }), "This deployment provisions no source workers."],
    ["quarantined", () => Promise.resolve({ status: "quarantined" }), "quarantined"],
    [
      "not served",
      () => Promise.reject(new ApiError({ status: 404 })),
      "Worker profiles are not available on this deployment yet.",
    ],
  ])(
    "a stale, a denied and an unavailable answer are each worded, and the page is read again: %s",
    async (_name, answer, words) => {
      api.listWorkerProfiles
        .mockResolvedValueOnce(page([approved("a1", "2")]))
        .mockResolvedValue(page([approved("a1", "3", { approved_modes: ["snapshot"] })]));
      api.approveWorkerProfile.mockImplementation(answer);
      open();
      await userEvent.click(await box("a1", "Snapshots"));
      await change("a1", "Save approval", "Change this approval?", "Change approval");
      expect(await screen.findByText(words)).toHaveAttribute("aria-live", "polite");
      expect(screen.queryByText("Approval saved.")).toBeNull();
      await waitFor(() => expect(api.listWorkerProfiles).toHaveBeenCalledTimes(2));
      // The row is the one the second read answered.
      await waitFor(async () => expect(await box("a1", "Live reads")).not.toBeChecked());
      expect(await box("a1", "Snapshots")).toBeChecked();
      expect(api.approveWorkerProfile).toHaveBeenCalledTimes(1);
    },
  );

  it("a failed approval is said, read again and not sent twice", async () => {
    const error = failure();
    api.listWorkerProfiles.mockResolvedValue(page([approved("a1", "2")]));
    api.approveWorkerProfile.mockRejectedValue(error);
    open();
    await revoke("a1");
    expect(await screen.findByText(humanizeError(error))).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByText("Approval revoked.")).toBeNull();
    await waitFor(() => expect(api.listWorkerProfiles).toHaveBeenCalledTimes(2));
    expect(api.approveWorkerProfile).toHaveBeenCalledTimes(1);
    expect(await button("a1", "Revoke approval")).toBeInTheDocument();
  });

  // Fails when a refusal reads as an empty list or an error page, or when a deployment
  // with no source worker is said to have an unavailable one.
  it.each([
    ["denied", "You cannot approve worker profiles in this collection."],
    ["unavailable", "This deployment provisions no source workers."],
    ["quarantined", "quarantined"],
  ])("a refused list shows its sentence and no row: %s", async (status, words) => {
    api.listWorkerProfiles.mockResolvedValue({ status, profiles: [profile("a1")] });
    open();
    expect(await screen.findByText(words)).toBeInTheDocument();
    expect(screen.queryByRole("group")).toBeNull();
    expect(screen.queryByText(NONE)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("a server without the operation says so", async () => {
    api.listWorkerProfiles.mockRejectedValue(new ApiError({ status: 404 }));
    open();
    expect(await screen.findByText("Worker profiles are not available on this deployment yet.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("an empty list says no profile is provisioned", async () => {
    open();
    expect(await screen.findByText(NONE)).toBeInTheDocument();
  });

  // Fails when a failed read shows the empty state, or its Retry reads nothing.
  it("a failed read shows an error and its retry reads again", async () => {
    api.listWorkerProfiles.mockRejectedValueOnce(failure()).mockResolvedValue(page([profile("a1")]));
    open();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load worker profiles");
    expect(screen.queryByText(NONE)).toBeNull();
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await row("a1")).toBeInTheDocument();
    expect(api.listWorkerProfiles).toHaveBeenCalledTimes(2);
  });

  const twenty = Array.from({ length: 20 }, (_, i) => profile((i + 16).toString(16)));
  const cursor = { worker_id: WORKER, profile_digest: twenty[19].profile_digest };

  // Fails when the next page is asked for without the cursor the page before it answered.
  it("the next page is read from the answered cursor", async () => {
    api.listWorkerProfiles.mockResolvedValueOnce(page(twenty, cursor)).mockResolvedValueOnce(page([profile("ff")]));
    open();
    await row("10");
    await userEvent.click(await screen.findByRole("button", { name: "Next page" }));
    await row("ff");
    expect(screen.getByRole("navigation", { name: "Worker profile pages" })).toBeInTheDocument();
    expect(api.listWorkerProfiles).toHaveBeenLastCalledWith(
      "org-a",
      "docs",
      { limit: 20, after: cursor },
      expect.anything(),
    );
  });

  // Fails when the revoke of a page's only row leaves the dialog on a page with nothing
  // on it, reads that page from the start of the list, or says that no profile is
  // provisioned while the page before it is read.
  it("a later page that reads empty after a change goes back one page", async () => {
    let answer: (out: WorkerProfilesPage) => void = () => {};
    api.listWorkerProfiles
      .mockResolvedValueOnce(page(twenty, cursor))
      .mockResolvedValueOnce(page([dropped("ff", "6")]))
      // The list no longer answers a dropped profile whose approval is revoked.
      .mockResolvedValueOnce(page([]))
      .mockReturnValue(
        new Promise<WorkerProfilesPage>((resolve) => {
          answer = resolve;
        }),
      );
    api.approveWorkerProfile.mockResolvedValue({ status: "ok", approval_generation: "7" });
    open();
    await row("10");
    await userEvent.click(await screen.findByRole("button", { name: "Next page" }));
    await row("ff");
    await revoke("ff");
    expect(await screen.findByText("Approval revoked.")).toBeInTheDocument();
    // The first page is asked for and unanswered: the empty answer was the second page's.
    await waitFor(() => expect(api.listWorkerProfiles).toHaveBeenCalledTimes(4));
    expect(screen.queryByText(NONE)).toBeNull();
    answer(page(twenty));
    expect(await row("10")).toBeInTheDocument();
    expect(api.listWorkerProfiles.mock.calls.map((call) => call[2])).toEqual([
      { limit: 20, after: null },
      { limit: 20, after: cursor },
      { limit: 20, after: cursor },
      { limit: 20, after: null },
    ]);
    expect(screen.queryByText(NONE)).toBeNull();
  });

  // Fails when a string of the operator's routes file is drawn as markup or as a link,
  // when a profile with no statement reads as one that lets nothing leave, or when a
  // server that sends no statement is said to state none.
  it("what leaves the worker shows the operator's statement as sent, a null statement says none is stated, and an absent one shows nothing", async () => {
    api.listWorkerProfiles.mockResolvedValue(
      page([
        profile("a1", {
          fields: { keep: ["title", "body.<b>text</b>", "https://git.example/acme"], redact: ["author.email: domain"] },
        }),
        profile("b2", { fields: null }),
        profile("c3"),
      ]),
    );
    open();
    const stated = await row("a1");
    const details = within(stated).getByText("What leaves the worker").closest("details");
    if (!(details instanceof HTMLDetailsElement)) throw new Error("no disclosure");
    expect(details.open).toBe(false);
    expect(details).toHaveTextContent(
      "Your operator states this. Loom shows it and does not enforce it: the worker applies its own configuration.",
    );
    for (const sent of ["title", "body.<b>text</b>", "https://git.example/acme", "author.email: domain"])
      expect(within(details).getByText(sent).tagName).toBe("CODE");
    expect(details.querySelector("b, a")).toBeNull();
    expect(stated).not.toHaveTextContent("states no field profile");
    const unstated = await row("b2");
    expect(unstated).toHaveTextContent("Your operator states no field profile for this profile.");
    expect(within(unstated).queryByText("What leaves the worker")).toBeNull();
    const silent = await row("c3");
    expect(silent).not.toHaveTextContent("field profile");
    expect(within(silent).queryByText("What leaves the worker")).toBeNull();
  });

  it("the dialog has no accessibility violation", async () => {
    api.listWorkerProfiles.mockResolvedValue(
      page([
        approved("a1", "3", {
          provisioned_team_access: true,
          fields: { keep: ["title"], redact: ["author.email: domain"] },
        }),
        dropped("d4", "7"),
      ]),
    );
    open();
    const details = within(await row("a1"))
      .getByText("What leaves the worker")
      .closest("details");
    if (!(details instanceof HTMLDetailsElement)) throw new Error("no disclosure");
    details.open = true;
    await row("d4");
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a profile's proven ceiling, a data set's words (labelled and ordered as the
  // Contract section prints them), the API version or when its report ran is not shown, or
  // a server that sends no spec reads as a spec with no report.
  it("says what each profile's spec is proven to do, as the server reports it", async () => {
    api.listWorkerProfiles.mockResolvedValue(
      page([
        profile("a1", {
          spec: {
            api_version: "2024-06",
            transport: "http",
            ceiling: "rolling",
            data_sets: [
              { name: "documents", declared_words: ["list_changes", "custom_word", "listing"], ceiling: "rolling" },
            ],
            qualified_at: "2026-12-01T09:30:00Z",
          },
        }),
        profile("b2", { spec: null }),
        profile("c3"),
      ]),
    );
    open();
    const reported = await row("a1");
    expect(reported).toHaveTextContent("Computed ceiling: rolling");
    expect(within(reported).getByRole("list", { name: "Data sets" })).toHaveTextContent(
      "documents: rolling (words: Listing, List changes, custom_word)",
    );
    expect(reported).toHaveTextContent("API version 2024-06 over HTTP");
    expect(reported).toHaveTextContent(`Qualified ${listTimeTitle("2026-12-01T09:30:00Z")}`);
    expect(await row("b2")).toHaveTextContent(
      "Spec details: no source in this collection holds a qualification report of this digest yet.",
    );
    expect(await row("c3")).toHaveTextContent("Spec details: not reported by this server.");
  });

  describe("opened for a source", () => {
    const forSource = (): ForSource => ({ name: "tracker", assignedDigest: digest("a1"), onRequested: vi.fn() });
    const openFor = (source: ForSource) =>
      render(
        <>
          <WorkerProfilesDialog org="org-a" namespace="docs" forSource={source} onClose={vi.fn()} />
          <ConfirmViewport />
        </>,
      );
    const QUALIFY = "Qualify as a revision of tracker";

    // Fails when the assigned profile offers itself as a revision, another profile's
    // request omits its whole digest or a field, or the section is not handed the digest.
    it("offers Qualify as a revision on every other profile, and hands the digest on", async () => {
      api.listWorkerProfiles.mockResolvedValue(page([approved("a1", "3"), profile("b2")]));
      api.requestQualification.mockResolvedValue({ name: "tracker", enabled: true });
      const source = forSource();
      openFor(source);
      expect(await screen.findByRole("dialog", { name: "Worker profiles: tracker" })).toBeInTheDocument();
      const assigned = await row("a1");
      expect(assigned).toHaveTextContent("Assigned to tracker");
      expect(within(assigned).queryByRole("button", { name: QUALIFY })).toBeNull();
      await userEvent.click(within(await row("b2")).getByRole("button", { name: QUALIFY }));
      expect(api.requestQualification).toHaveBeenCalledExactlyOnceWith(
        { org: "org-a", namespace: "docs" },
        "tracker",
        digest("b2"),
      );
      await waitFor(() => expect(source.onRequested).toHaveBeenCalledExactlyOnceWith(digest("b2")));
    });

    // Fails when a refusal is not shown on its profile in the server's words, or goes
    // unannounced, or a request a server did not apply is waited on.
    it("shows a refusal or an unapplied digest on the profile, and hands nothing on", async () => {
      api.listWorkerProfiles.mockResolvedValue(page([profile("b2")]));
      api.requestQualification.mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "Only a source assigned to a worker subject is qualified.",
          detail: { reason: "qualify_not_applicable" },
        }),
      );
      const source = forSource();
      openFor(source);
      const other = await row("b2");
      await userEvent.click(within(other).getByRole("button", { name: QUALIFY }));
      expect(await within(other).findByRole("alert")).toHaveTextContent(
        /^Only a source assigned to a worker subject is qualified\.$/,
      );
      api.requestQualification.mockResolvedValueOnce({
        name: "tracker",
        enabled: true,
        ignored_args: ["profile_digest"],
      });
      await userEvent.click(within(other).getByRole("button", { name: QUALIFY }));
      expect(await within(other).findByText(/^Not applied by this server: profile digest\./)).toBeInTheDocument();
      expect(source.onRequested).not.toHaveBeenCalled();
    });

    // Fails when the list opened from the Sources list offers a revision.
    it("is not offered without a source", async () => {
      api.listWorkerProfiles.mockResolvedValue(page([profile("b2")]));
      open();
      await row("b2");
      expect(screen.queryByRole("button", { name: /^Qualify as a revision/ })).toBeNull();
    });
  });

  it("closing the dialog tells the list", async () => {
    const onClose = open();
    await screen.findByText(NONE);
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });
});
