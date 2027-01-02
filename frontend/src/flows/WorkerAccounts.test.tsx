// The Sources list's Worker accounts dialog: which profile offers what, what a connect and a
// disconnect send, the sentence for each answer, and where a worker source is added from.
// An enrollment's cases say the same of a connection an operator provisions.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import type { WorkerAccountChoice, WorkerAccountsPage, WorkerEnrollResult } from "../api/knowledgeSources";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { WorkerAccountsDialog } from "./WorkerAccounts";

const api = vi.hoisted(() => ({
  listWorkerAccounts: vi.fn(),
  disconnectWorkerAccount: vi.fn(),
  enrollWorkerAccount: vi.fn(),
  workerCapabilities: vi.fn(),
  previewWorkerSource: vi.fn(),
  registerWorkerSource: vi.fn(),
  startWorkerConnect: vi.fn(),
  goToConnectionConsent: vi.fn(),
}));
vi.mock("../api/knowledgeSources", () => ({
  listWorkerAccounts: api.listWorkerAccounts,
  disconnectWorkerAccount: api.disconnectWorkerAccount,
  enrollWorkerAccount: api.enrollWorkerAccount,
  workerCapabilities: api.workerCapabilities,
  previewWorkerSource: api.previewWorkerSource,
  registerWorkerSource: api.registerWorkerSource,
}));
vi.mock("../api/connections", () => ({ startWorkerConnect: api.startWorkerConnect }));
vi.mock("../lib/navigation", () => ({ goToConnectionConsent: api.goToConnectionConsent }));

const WORKER = "6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10";
const digest = (pair: string) => pair.repeat(32);
// A connection an operator provisions, and the largest generation a store holds.
const PROVISIONED = "0d2e4f6a-8b1c-4d3e-9f5a-7b6c5d4e3f2a";
const LARGEST = "9223372036854775807";

function profile(pair: string, over: Partial<WorkerAccountChoice> = {}): WorkerAccountChoice {
  return {
    worker_id: WORKER,
    profile_digest: digest(pair),
    approved_modes: ["live", "snapshot"],
    approved_team_access: false,
    authorization: "person",
    account_linked: false,
    connection_id: null,
    connection_generation: "0",
    ...over,
  };
}

const page = (profiles: WorkerAccountChoice[], next: WorkerAccountsPage["next_page"] = null): WorkerAccountsPage => ({
  status: "ok",
  profiles,
  next_page: next,
});

/** The row of the profile whose digest repeats `pair`. */
async function row(pair: string): Promise<HTMLElement> {
  const id = await screen.findByTitle(digest(pair));
  const item = id.closest("li");
  if (!item) throw new Error(`no row for ${pair}`);
  return item;
}

function open(props: { canAdd?: boolean; onAdded?: () => void } = {}) {
  const onClose = vi.fn();
  render(
    <>
      <WorkerAccountsDialog org="acme" namespace="docs" onClose={onClose} {...props} />
      <ConfirmViewport />
    </>,
  );
  return onClose;
}

describe("the Worker accounts dialog", () => {
  beforeEach(() => {
    api.listWorkerAccounts.mockResolvedValue(page([]));
  });
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  // Fails when an operator's profile, an older server's row or a connected account offers
  // a connect, which the start route would refuse or which would replace nothing.
  it("connect is offered only for a profile a person authorizes", async () => {
    api.listWorkerAccounts.mockResolvedValue(
      page([
        profile("a1"),
        profile("b2", { authorization: "operator" }),
        profile("c3", { account_linked: true }),
        profile("d4", { authorization: undefined }),
      ]),
    );
    open();
    expect(within(await row("a1")).getByRole("button", { name: "Connect my account" })).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Connect my account" })).toHaveLength(1);
    // A connected person-authorized profile offers Disconnect only.
    expect(within(await row("c3")).getByRole("button", { name: "Disconnect" })).toBeInTheDocument();
    expect(within(await row("c3")).getByText("Connected")).toBeInTheDocument();
    expect(within(await row("a1")).getByText("Not connected")).toBeInTheDocument();
    expect(await row("a1")).toHaveTextContent("Approved for live reads, snapshots; team reads not approved");
    expect(api.listWorkerAccounts).toHaveBeenCalledWith("acme", "docs", { limit: 20, after: null }, expect.anything());
  });

  it("connect calls start and leaves for the answered address", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("a1")]));
    api.startWorkerConnect.mockResolvedValue({ status: "ok", authorization_url: "https://idp.example/authorize?s=1" });
    open();
    await userEvent.click(within(await row("a1")).getByRole("button", { name: "Connect my account" }));
    await waitFor(() => expect(api.goToConnectionConsent).toHaveBeenCalledWith("https://idp.example/authorize?s=1"));
    expect(api.startWorkerConnect).toHaveBeenCalledWith({
      org: "acme",
      namespace: "docs",
      worker_id: WORKER,
      profile_digest: digest("a1"),
    });
  });

  // Fails when a refused start, or a server without the route, leaves the page or says nothing.
  it.each([
    ["answers unavailable", () => Promise.resolve({ status: "unavailable" })],
    ["answers ok without an address", () => Promise.resolve({ status: "ok" })],
    ["is not served", () => Promise.reject(new ApiError({ status: 404 }))],
  ])("a start that %s says connecting is not available here", async (_name, answer) => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("a1"), profile("b2")]));
    api.startWorkerConnect.mockImplementation(answer);
    open();
    await userEvent.click(within(await row("a1")).getByRole("button", { name: "Connect my account" }));
    expect(await within(await row("a1")).findByText("Connecting is not available here")).toBeInTheDocument();
    expect(await row("b2")).not.toHaveTextContent("Connecting is not available here");
    expect(api.goToConnectionConsent).not.toHaveBeenCalled();
  });

  const operator = (pair: string, over: Partial<WorkerAccountChoice> = {}) =>
    profile(pair, { authorization: "operator", enrollment_configured: true, ...over });
  const field = async (pair: string, name: string) => within(await row(pair)).getByRole("textbox", { name });

  const enrollButton = async (pair: string) =>
    within(await row(pair)).getByRole("button", { name: "Enroll connection" });

  /** Type a connection's ID and generation into `pair`'s row. */
  async function typeInto(pair: string, id: string, generation: string) {
    for (const [name, text] of Object.entries({ "Connection ID": id, Generation: generation })) {
      await userEvent.clear(await field(pair, name));
      await userEvent.type(await field(pair, name), text);
    }
  }

  /** Type the two values into `pair`'s row, then press Enroll connection. */
  async function enroll(pair: string, id: string, generation: string) {
    await typeInto(pair, id, generation);
    await userEvent.click(await enrollButton(pair));
  }

  // Fails when the row still prints the command, offers a connect the start route refuses,
  // or lets a press send before both values are typed.
  it("an operator profile takes the connection's ID and generation, and shows no command and no connect", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([operator("b2")]));
    open();
    const item = await row("b2");
    expect(item).toHaveTextContent("Your operator provisions this connection and gives you its ID and generation.");
    const button = within(item).getByRole("button", { name: "Enroll connection" });
    expect(button).toBeDisabled();
    await userEvent.type(await field("b2", "Connection ID"), PROVISIONED);
    expect(button).toBeDisabled();
    await userEvent.type(await field("b2", "Generation"), "1");
    expect(button).toBeEnabled();
    // The browser offers neither value again on another visit.
    for (const name of ["Connection ID", "Generation"]) {
      expect(await field("b2", name)).toHaveAttribute("autocomplete", "off");
    }
    expect(item).not.toHaveTextContent("worker-enroll");
    expect(within(item).queryByRole("button", { name: "Copy the enroll command" })).toBeNull();
    expect(within(item).queryByRole("button", { name: "Connect my account" })).toBeNull();
    expect(within(item).queryByRole("button", { name: "Disconnect" })).toBeNull();
    expect(api.enrollWorkerAccount).not.toHaveBeenCalled();
  });

  // Fails when the generation passes through a number, which rounds one above 2^53, when
  // the ID is sent with the spaces typed around it, when values typed into one row show in
  // another, when another profile than the typed row's is named, or when the page is not
  // read again after the account is connected.
  it("an enrollment sends the row's profile and the typed values as text", async () => {
    api.listWorkerAccounts
      .mockResolvedValueOnce(page([operator("a1"), operator("b2")]))
      .mockResolvedValue(page([operator("a1"), operator("b2", { account_linked: true, connection_id: PROVISIONED })]));
    api.enrollWorkerAccount.mockResolvedValue({ status: "ok" });
    open();
    await typeInto("b2", `  ${PROVISIONED} `, LARGEST);
    expect(await field("a1", "Connection ID")).toHaveValue("");
    expect(await field("a1", "Generation")).toHaveValue("");
    expect(await enrollButton("a1")).toBeDisabled();
    await userEvent.click(await enrollButton("b2"));
    expect(await screen.findByText("Your account is connected.")).toHaveAttribute("aria-live", "polite");
    expect(api.enrollWorkerAccount.mock.calls).toEqual([
      [
        "acme",
        "docs",
        { workerId: WORKER, profileDigest: digest("b2"), connectionId: PROVISIONED, connectionGeneration: LARGEST },
      ],
    ]);
    await waitFor(() => expect(api.listWorkerAccounts).toHaveBeenCalledTimes(2));
    expect(await within(await row("b2")).findByText("Connected")).toBeInTheDocument();
  });

  // Fails when a press during an unanswered enrollment sends it a second time, or when a
  // row takes a value or another change meanwhile.
  it("an unanswered enrollment takes no second press, and no row takes a value or a change", async () => {
    api.listWorkerAccounts.mockResolvedValue(
      page([operator("a1"), operator("b2"), profile("c3", { account_linked: true })]),
    );
    let answer: (out: WorkerEnrollResult) => void = () => {};
    api.enrollWorkerAccount.mockReturnValue(
      new Promise<WorkerEnrollResult>((resolve) => {
        answer = resolve;
      }),
    );
    open();
    await typeInto("b2", PROVISIONED, "7");
    const button = await enrollButton("b2");
    await userEvent.click(button);
    expect(button).toBeDisabled();
    for (const pair of ["a1", "b2"]) {
      expect(await field(pair, "Connection ID")).toBeDisabled();
      expect(await field(pair, "Generation")).toBeDisabled();
    }
    expect(within(await row("c3")).getByRole("button", { name: "Disconnect" })).toBeDisabled();
    await userEvent.click(button);
    answer({ status: "ok" });
    expect(await screen.findByText("Your account is connected.")).toBeInTheDocument();
    expect(api.enrollWorkerAccount).toHaveBeenCalledTimes(1);
  });

  // Fails when a value the server's input model refuses is sent, or is refused without
  // saying which field is wrong.
  it("a malformed ID or generation is said under its field and not sent", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([operator("b2")]));
    open();
    await enroll("b2", "6f1c9a52", "1");
    expect(await field("b2", "Connection ID")).toHaveAccessibleDescription(
      "A connection ID looks like 6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10.",
    );
    expect(await field("b2", "Connection ID")).toHaveAttribute("aria-invalid", "true");
    expect(await field("b2", "Generation")).not.toHaveAttribute("aria-invalid");
    // A well-formed ID is typed once, and each press after it judges one more generation.
    // The last two have the digits of a generation and are above the largest a store holds.
    await userEvent.clear(await field("b2", "Connection ID"));
    await userEvent.type(await field("b2", "Connection ID"), PROVISIONED);
    for (const generation of [
      "0",
      "1.5",
      "-1",
      "1e3",
      "12345678901234567890",
      "9223372036854775808",
      "9999999999999999999",
    ]) {
      await userEvent.clear(await field("b2", "Generation"));
      await userEvent.type(await field("b2", "Generation"), generation);
      await userEvent.click(await enrollButton("b2"));
      expect(await field("b2", "Generation")).toHaveAccessibleDescription(
        "A generation is a whole number from 1 to 9223372036854775807.",
      );
      expect(await field("b2", "Connection ID")).not.toHaveAttribute("aria-invalid");
    }
    expect(api.enrollWorkerAccount).not.toHaveBeenCalled();
  });

  // The row the list answers for `pair` once its account is connected.
  const enrolled = (pair: string) => operator(pair, { account_linked: true, connection_id: PROVISIONED });

  // Fails when a failure that may have left the enrollment behind keeps the row as it was
  // read before the press, says nothing, or sends the enrollment a second time.
  it.each([
    ["the connection dropped", new TypeError("Failed to fetch"), "Lost connection to Loom mid-request."],
    [
      "the dashboard stopped waiting",
      new DOMException("timed out", "TimeoutError"),
      "Loom didn't answer in time. It may still finish; check before trying again.",
    ],
    [
      "the answer could not be read",
      new ApiError({ status: 200, code: "ANSWER_UNREADABLE" }),
      "Loom's answer could not be read; a proxy in front of it may have answered instead. It may have been saved; check before trying again.",
    ],
    [
      "the server failed",
      new ApiError({ status: 503, message: "the store did not answer" }),
      "Loom didn't answer: the store did not answer. It may have been saved; check before trying again.",
    ],
  ])("an enrollment whose answer did not arrive reads the list again: %s", async (_name, failure, words) => {
    api.listWorkerAccounts
      .mockResolvedValueOnce(page([operator("a1"), operator("b2")]))
      .mockResolvedValue(page([operator("a1"), enrolled("b2")]));
    api.enrollWorkerAccount.mockRejectedValue(failure);
    open();
    await enroll("b2", PROVISIONED, "7");
    expect(await screen.findByText(words, { exact: false })).toHaveAttribute("aria-live", "polite");
    await waitFor(() => expect(api.listWorkerAccounts).toHaveBeenCalledTimes(2));
    expect(await within(await row("b2")).findByText("Connected")).toBeInTheDocument();
    expect(within(await row("b2")).queryByRole("textbox")).toBeNull();
    expect(within(await row("a1")).getByText("Not connected")).toBeInTheDocument();
    expect(api.enrollWorkerAccount).toHaveBeenCalledTimes(1);
  });

  // Fails when the read after such a failure drops the typed values of a row the list
  // still answers as not connected, or when no such read is made.
  it("a row still not connected after that read keeps what was typed", async () => {
    // The answer after the failure approves team reads, so the row drawn from it is told
    // from the row drawn before.
    api.listWorkerAccounts
      .mockResolvedValueOnce(page([operator("b2")]))
      .mockResolvedValue(page([operator("b2", { approved_team_access: true })]));
    api.enrollWorkerAccount.mockRejectedValue(new TypeError("Failed to fetch"));
    open();
    await enroll("b2", PROVISIONED, "7");
    await screen.findByText("Lost connection to Loom mid-request.", { exact: false });
    await waitFor(async () => expect(await row("b2")).toHaveTextContent("team reads approved"));
    expect(api.listWorkerAccounts).toHaveBeenCalledTimes(2);
    expect(await field("b2", "Connection ID")).toHaveValue(PROVISIONED);
    expect(await field("b2", "Generation")).toHaveValue("7");
    expect(within(await row("b2")).getByText("Not connected")).toBeInTheDocument();
    expect(api.enrollWorkerAccount).toHaveBeenCalledTimes(1);
  });

  // Fails when a failed read after such a failure shows a row the server did not answer,
  // drops the enrollment's words, or loses the typed values before the list is read again.
  it("a read after it that fails too shows the list's error state, and Retry brings the row back with what was typed", async () => {
    const lost = new TypeError("Failed to fetch");
    api.listWorkerAccounts
      .mockResolvedValueOnce(page([operator("b2")]))
      .mockRejectedValueOnce(lost)
      .mockResolvedValue(page([operator("b2")]));
    api.enrollWorkerAccount.mockRejectedValue(lost);
    open();
    await enroll("b2", PROVISIONED, "7");
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(screen.queryByTitle(digest("b2"))).toBeNull();
    expect(screen.getByText("Lost connection to Loom mid-request.", { exact: false })).toHaveAttribute(
      "aria-live",
      "polite",
    );
    await userEvent.click(retry);
    expect(await field("b2", "Connection ID")).toHaveValue(PROVISIONED);
    expect(await field("b2", "Generation")).toHaveValue("7");
    expect(within(await row("b2")).getByText("Not connected")).toBeInTheDocument();
    expect(api.listWorkerAccounts).toHaveBeenCalledTimes(3);
    expect(api.enrollWorkerAccount).toHaveBeenCalledTimes(1);
  });

  // Fails when a refusal reads as success, guesses which check refused, clears what the
  // person typed, or sends the enrollment a second time, or when the page is read again
  // after an answer that says the call enrolled nothing: the read belongs to a failure
  // that may have left the enrollment behind.
  it.each([
    ["denied", "This connection cannot be enrolled here. Check the ID and the generation with your operator."],
    ["overloaded", "An enrollment is still running or the worker is busy: try again in a moment."],
    ["timeout", "The source worker did not answer in time"],
    ["unavailable", "This profile cannot enroll accounts now."],
    [new ApiError({ status: 404 }), "Enrolling is not available on this deployment yet."],
    [new ApiError({ status: 403, message: "not allowed here" }), "Not allowed: not allowed here."],
    [
      new ApiError({ status: 503, message: "busy", detail: { retryable: true } }),
      "Loom didn't answer: busy. Try again in a moment.",
    ],
  ])("each refused enrollment is worded and keeps what was typed: %s", async (answer, words) => {
    api.listWorkerAccounts.mockResolvedValue(page([operator("b2")]));
    // A status the server answers, or a request that fails.
    if (typeof answer === "string") api.enrollWorkerAccount.mockResolvedValue({ status: answer });
    else api.enrollWorkerAccount.mockRejectedValue(answer);
    open();
    await enroll("b2", PROVISIONED, "7");
    const said = await screen.findByText(words, { exact: false });
    expect(said).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByText("Your account is connected.")).toBeNull();
    expect(await field("b2", "Connection ID")).toHaveValue(PROVISIONED);
    expect(await field("b2", "Generation")).toHaveValue("7");
    expect(within(await row("b2")).getByText("Not connected")).toBeInTheDocument();
    expect(api.enrollWorkerAccount).toHaveBeenCalledTimes(1);
    expect(api.listWorkerAccounts).toHaveBeenCalledTimes(1);
  });

  // Fails when a row's fields and buttons are in no group, or the group is not named by
  // the row's own worker and profile, so that the controls of two rows read alike.
  it("each profile's controls are a group named by its worker and profile, with no accessibility violation", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([operator("a1"), operator("b2"), enrolled("c3")]));
    open();
    for (const pair of ["a1", "b2"]) {
      const group = await screen.findByRole("group", { name: `Worker 6f1c9a52…, profile ${pair.repeat(4)}…` });
      expect(within(group).getByRole("textbox", { name: "Connection ID" })).toBeInTheDocument();
      expect(within(group).getByRole("textbox", { name: "Generation" })).toBeInTheDocument();
      expect(within(group).getByRole("button", { name: "Enroll connection" })).toBeInTheDocument();
    }
    const connected = screen.getByRole("group", { name: "Worker 6f1c9a52…, profile c3c3c3c3…" });
    expect(within(connected).getByRole("button", { name: "Disconnect" })).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a worker that enrolls no account takes values the server answers
  // `unavailable` to, or when a server that sends no such field offers no way to enroll.
  it("a worker that cannot enroll says so and takes no value, and a server that does not say shows the fields", async () => {
    api.listWorkerAccounts.mockResolvedValue(
      page([operator("b2", { enrollment_configured: false }), profile("d4", { authorization: "operator" })]),
    );
    open();
    const off = await row("b2");
    expect(off).toHaveTextContent("This worker cannot enroll accounts now. Ask your operator.");
    expect(within(off).queryByRole("textbox")).toBeNull();
    expect(within(off).queryByRole("button", { name: "Enroll connection" })).toBeNull();
    expect(await field("d4", "Connection ID")).toBeInTheDocument();
    expect(await field("d4", "Generation")).toBeInTheDocument();
    expect(await row("d4")).not.toHaveTextContent("This worker cannot enroll accounts now.");
  });

  // Fails when the confirm leaves out what happens to the copies, or a cancel disconnects.
  it("the disconnect dialog says what is kept", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("c3", { account_linked: true })]));
    open();
    await userEvent.click(within(await row("c3")).getByRole("button", { name: "Disconnect" }));
    const confirm = await screen.findByRole("dialog", { name: "Disconnect this account?" });
    expect(confirm).toHaveTextContent(
      "Loom stops reading with this account now. Sources that read through it stop; their stored copies are kept, are not served, and are removed when you retire the source.",
    );
    await userEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Disconnect this account?" })).toBeNull());
    expect(api.disconnectWorkerAccount).not.toHaveBeenCalled();
  });

  async function disconnect(pair: string) {
    await userEvent.click(within(await row(pair)).getByRole("button", { name: "Disconnect" }));
    const confirm = await screen.findByRole("dialog", { name: "Disconnect this account?" });
    await userEvent.click(within(confirm).getByRole("button", { name: "Disconnect" }));
  }

  // Fails when a word is said with another's sentence, or the list is not read again once
  // Loom's half and the worker's are both done.
  it.each([
    ["deleted", "The stored token was deleted.", 2],
    ["kept", "The credential stays with your operator: ask them to delete it.", 2],
    ["pending", "Loom has stopped reading. The worker has not confirmed the deletion yet: try again.", 1],
    ["none", "You have no account on this profile here.", 2],
  ])("each credential word has its sentence: %s", async (credential, sentence, reads) => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("c3", { account_linked: true })]));
    api.disconnectWorkerAccount.mockResolvedValue({ status: "ok", credential });
    open();
    await disconnect("c3");
    const said = await screen.findByText(sentence);
    expect(said).toHaveAttribute("aria-live", "polite");
    expect(api.disconnectWorkerAccount).toHaveBeenCalledWith("acme", "docs", WORKER, digest("c3"));
    await waitFor(() => expect(api.listWorkerAccounts).toHaveBeenCalledTimes(reads));
  });

  it("a pending disconnect keeps the row and offers the call again", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("c3", { account_linked: true })]));
    api.disconnectWorkerAccount
      .mockResolvedValueOnce({ status: "ok", credential: "pending" })
      .mockResolvedValueOnce({ status: "ok", credential: "deleted" });
    open();
    await disconnect("c3");
    const again = await within(await row("c3")).findByRole("button", { name: "Try again" });
    expect(within(await row("c3")).getByText("Connected")).toBeInTheDocument();
    expect(api.listWorkerAccounts).toHaveBeenCalledTimes(1);
    // The same call, with no second confirm.
    await userEvent.click(again);
    expect(await screen.findByText("The stored token was deleted.")).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Disconnect this account?" })).toBeNull();
    expect(api.disconnectWorkerAccount).toHaveBeenCalledTimes(2);
    expect(api.disconnectWorkerAccount.mock.calls[1]).toEqual(api.disconnectWorkerAccount.mock.calls[0]);
    await waitFor(() => expect(api.listWorkerAccounts).toHaveBeenCalledTimes(2));
  });

  // Fails when a read of the page, which answers a revoked account as not connected, takes
  // away the only way to ask the worker again, or offers a connect over the waiting deletion.
  it("a pending row still offers the call again after the page is read again", async () => {
    api.listWorkerAccounts
      .mockResolvedValueOnce(page([profile("c3", { account_linked: true }), profile("e5", { account_linked: true })]))
      .mockResolvedValue(page([profile("c3"), profile("e5")]));
    api.disconnectWorkerAccount
      .mockResolvedValueOnce({ status: "ok", credential: "pending" })
      .mockResolvedValueOnce({ status: "ok", credential: "deleted" })
      .mockResolvedValueOnce({ status: "ok", credential: "deleted" });
    open();
    await disconnect("c3");
    await within(await row("c3")).findByRole("button", { name: "Try again" });
    await disconnect("e5");
    // The second row's answer reads the page again: Loom holds neither account now.
    expect(await within(await row("e5")).findByRole("button", { name: "Connect my account" })).toBeInTheDocument();
    expect(api.listWorkerAccounts).toHaveBeenCalledTimes(2);
    const waiting = await row("c3");
    expect(within(waiting).getByText("Not connected")).toBeInTheDocument();
    expect(within(waiting).queryByRole("button", { name: "Connect my account" })).toBeNull();
    await userEvent.click(within(waiting).getByRole("button", { name: "Try again" }));
    // Once the worker confirms, the row is an unconnected profile's again.
    expect(await within(await row("c3")).findByRole("button", { name: "Connect my account" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Disconnect this account?" })).toBeNull();
    expect(api.disconnectWorkerAccount).toHaveBeenLastCalledWith("acme", "docs", WORKER, digest("c3"));
    expect(within(await row("c3")).queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("an empty list says no profile is approved", async () => {
    open();
    expect(await screen.findByText("No worker profile is approved for this collection")).toBeInTheDocument();
  });

  // Fails when a refusal after the entry was shown reads as an empty list or an error page,
  // or when Loom's own refusal is blamed on the source.
  it.each([
    ["denied", "You cannot manage worker accounts in this collection."],
    ["unavailable", "The source worker is unavailable"],
  ])("a list that answers %s says so in the shared words", async (status, words) => {
    api.listWorkerAccounts.mockResolvedValue({ status, profiles: [] });
    open();
    expect(await screen.findByText(words)).toBeInTheDocument();
    expect(screen.queryByText("No worker profile is approved for this collection")).toBeNull();
  });

  // Fails when a disconnect Loom refused before it changed anything says it is being tried
  // again, which nothing does, or blames the source for Loom's refusal.
  it("a disconnect that answers another status, or is not served, is worded from the shared words", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("c3", { account_linked: true })]));
    api.disconnectWorkerAccount
      .mockResolvedValueOnce({ status: "overloaded" })
      .mockResolvedValueOnce({ status: "denied" })
      .mockRejectedValueOnce(new ApiError({ status: 404 }));
    open();
    await disconnect("c3");
    expect(await screen.findByText("Loom was busy and changed nothing: try again.")).toBeInTheDocument();
    await disconnect("c3");
    expect(await screen.findByText("You cannot manage worker accounts in this collection.")).toBeInTheDocument();
    await disconnect("c3");
    expect(await screen.findByText("The source worker is unavailable")).toBeInTheDocument();
    expect(within(await row("c3")).getByRole("button", { name: "Disconnect" })).toBeInTheDocument();
    expect(api.listWorkerAccounts).toHaveBeenCalledTimes(1);
  });

  // Fails when the next page is asked for without the cursor the page before it answered.
  it("the next page is read from the answered cursor", async () => {
    const twenty = Array.from({ length: 20 }, (_, i) => profile((i + 16).toString(16)));
    const cursor = { worker_id: WORKER, profile_digest: twenty[19].profile_digest };
    api.listWorkerAccounts.mockResolvedValueOnce(page(twenty, cursor)).mockResolvedValueOnce(page([profile("ff")]));
    open();
    await row("10");
    await userEvent.click(await screen.findByRole("button", { name: "Next page" }));
    await row("ff");
    expect(api.listWorkerAccounts).toHaveBeenLastCalledWith(
      "acme",
      "docs",
      { limit: 20, after: cursor },
      expect.anything(),
    );
  });

  // Fails when a connected account offers no way to what its server supports, when the
  // panel asks about another account than the row's, or when a row with no account, or
  // with an account the server names no connection for, offers it.
  it("the panel opens from the account and from the source", async () => {
    const connection = "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d";
    api.listWorkerAccounts.mockResolvedValue(
      page([
        profile("a1"),
        profile("c3", { account_linked: true, connection_id: connection, connection_generation: "2" }),
        profile("d4", { account_linked: true, connection_id: null }),
      ]),
    );
    api.workerCapabilities.mockResolvedValue({ status: "denied" });
    open();
    const item = await row("c3");
    expect(screen.getAllByRole("button", { name: "What this server supports" })).toHaveLength(1);
    await userEvent.click(within(item).getByRole("button", { name: "What this server supports" }));
    const panel = await screen.findByRole("dialog", { name: "What this server supports" });
    expect(await within(panel).findByText("Not available for this account")).toBeInTheDocument();
    expect(api.workerCapabilities).toHaveBeenCalledTimes(1);
    expect(api.workerCapabilities).toHaveBeenCalledWith(
      "acme",
      "docs",
      { workerId: WORKER, profileDigest: digest("c3"), connectionId: connection },
      expect.anything(),
    );
    // Closing the panel leaves the accounts dialog open.
    await userEvent.click(within(panel).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "What this server supports" })).toBeNull());
    expect(screen.getByRole("dialog", { name: "Worker accounts" })).toBeInTheDocument();
  });

  it("closing the dialog tells the list", async () => {
    const onClose = open();
    await screen.findByText("No worker profile is approved for this collection");
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });

  const CONNECTION = "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d";
  const connected = (pair: string, over: Partial<WorkerAccountChoice> = {}) =>
    profile(pair, { account_linked: true, connection_id: CONNECTION, connection_generation: "2", ...over });

  /** Open Add a source on `pair`'s row, name the source and list one resource. */
  async function startAdding(pair: string) {
    await userEvent.click(within(await row(pair)).getByRole("button", { name: "Add a source" }));
    const dialog = await screen.findByRole("dialog", { name: "Add a worker source" });
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Name" }), "wiki");
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Resource ids" }), "page/x");
    return dialog;
  }

  // Fails when a caller who cannot add sources here is offered a dialog the server refuses,
  // when a row with no account to read through offers it, when the dialog asks which
  // account, or when the list behind is not read again after the source is added.
  it("add a source is offered on a connected account to a caller who may add sources, and nowhere else", async () => {
    const rows = page([
      profile("a1"),
      connected("c3", { approved_modes: ["snapshot", "live"], approved_team_access: true }),
      // The server names no connection, or the collection approves no mode the dialog offers.
      connected("d4", { connection_id: null }),
      connected("e5", { approved_modes: [] }),
    ]);
    api.listWorkerAccounts.mockResolvedValue(rows);
    open();
    await row("c3");
    expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
    cleanup();

    const onAdded = vi.fn();
    api.previewWorkerSource.mockResolvedValue({
      status: "ok",
      reader_policy: "owner_only",
      stores_copy: false,
      disclosure: "Read when asked.",
      selected: 1,
      fingerprint: "f".repeat(64),
      evidence: "sealed-evidence",
      expires_at: Math.floor(Date.now() / 1000) + 600,
    });
    api.registerWorkerSource.mockResolvedValue({ status: "ok", name: "wiki" });
    open({ canAdd: true, onAdded });
    await row("c3");
    expect(screen.getAllByRole("button", { name: "Add a source" })).toHaveLength(1);
    const dialog = await startAdding("c3");
    // The row's own approvals: both of its modes, and team reads.
    expect(within(dialog).getAllByRole("radio")).toHaveLength(2);
    expect(within(dialog).getByRole("checkbox", { name: /Other members/ })).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    await userEvent.click(await within(dialog).findByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
    expect(api.previewWorkerSource.mock.calls[0][0]).toEqual({ org: "acme", namespace: "docs" });
    expect(api.previewWorkerSource.mock.calls[0][1]).toMatchObject({
      name: "wiki",
      worker_id: WORKER,
      profile_digest: digest("c3"),
      connection_id: CONNECTION,
      mode: "live",
    });
    // The accounts stay open under the closed dialog.
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Add a worker source" })).toBeNull());
    expect(screen.getByRole("dialog", { name: "Worker accounts" })).toBeInTheDocument();
  });

  // Fails when a server a release behind shows an error for a dialog it cannot serve, or
  // keeps offering it.
  it("an unknown preview operation hides the entry", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([connected("c3"), connected("f6")]));
    api.previewWorkerSource.mockRejectedValue(new ApiError({ status: 404 }));
    open({ canAdd: true });
    await row("c3");
    expect(screen.getAllByRole("button", { name: "Add a source" })).toHaveLength(2);
    const dialog = await startAdding("f6");
    await userEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Add a worker source" })).toBeNull());
    expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    // The rest of each row stays.
    expect(within(await row("c3")).getByRole("button", { name: "Disconnect" })).toBeInTheDocument();
  });
});
