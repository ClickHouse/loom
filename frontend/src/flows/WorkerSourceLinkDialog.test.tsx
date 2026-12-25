// A team source's three dialogs: which account a link names, what each unlink sends, the
// sentence for each answer, that only an `ok` answer closes one, that an unanswered call
// takes no second press, and where an answer is said once its dialog has closed.
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import type { WorkerAccountChoice, WorkerAccountsPage, WorkerLinkResult } from "../api/knowledgeSources";
import { ToastViewport } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { WorkerSourceLinkDialog } from "./WorkerSourceLinkDialog";

const api = vi.hoisted(() => ({ listWorkerAccounts: vi.fn(), linkWorkerSource: vi.fn(), unlinkWorkerSource: vi.fn() }));
vi.mock("../api/knowledgeSources", () => api);

const WORKER = "5f0c2f0a-3d0e-4b57-8a37-2b6f0d1c9e42";
const digest = (pair: string) => pair.repeat(32);
const CONNECTION = "6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10";
const SECOND = "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d";
const LINK = "Read wiki with my account";
const SUBMIT = "Read with this account";

/** The caller's account on the profile whose digest repeats `pair`; null: none connected. */
const account = (pair: string, connection: string | null = CONNECTION): WorkerAccountChoice => ({
  worker_id: WORKER,
  profile_digest: digest(pair),
  approved_modes: ["live"],
  approved_team_access: true,
  authorization: "operator",
  account_linked: connection !== null,
  connection_id: connection,
  connection_generation: connection ? "1" : "0",
});
const accounts = (...profiles: WorkerAccountChoice[]): WorkerAccountsPage => ({ status: "ok", profiles });

const failure = () => new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" });
const absent = () => Promise.reject(new ApiError({ status: 404 }));
const answers = (status: string) => () => Promise.resolve({ status });

/** A call the case holds unanswered, and the two ways it ends it. */
function held() {
  const ends = {} as { answer: (out: WorkerLinkResult) => void; fail: (error: unknown) => void };
  const call = new Promise<WorkerLinkResult>((answer, fail) => Object.assign(ends, { answer, fail }));
  return { call, ...ends };
}

const SOURCE = { name: "wiki", worker: { mode: "live" as const } };

/** The dialog as the Sources list mounts it: only while it is open. */
function WhileOpen({ verb }: { verb: "unlink" | "unlink-reader" }) {
  const [shown, setShown] = useState(true);
  return (
    <>
      {shown && (
        <WorkerSourceLinkDialog
          org="org-a"
          namespace="docs"
          source={SOURCE}
          verb={verb}
          onClose={() => setShown(false)}
        />
      )}
      <ToastViewport />
    </>
  );
}

function open(verb: "link" | "unlink" | "unlink-reader", worker: { worker_id?: string; profile_digest?: string } = {}) {
  const onClose = vi.fn();
  const source = { ...SOURCE, worker: { ...SOURCE.worker, ...worker } };
  render(
    <>
      <WorkerSourceLinkDialog org="org-a" namespace="docs" source={source} verb={verb} onClose={onClose} />
      <ToastViewport />
    </>,
  );
  return onClose;
}

describe("a team source's link dialogs", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  // Fails when the link names another account than the caller's connected one, is sent
  // twice, or leaves the dialog open after the server took it.
  it("one connected account is chosen and linked", async () => {
    api.listWorkerAccounts.mockResolvedValue(accounts(account("a1"), account("b2", null)));
    api.linkWorkerSource.mockResolvedValue({ status: "ok", link_generation: "1" });
    const onClose = open("link");
    const dialog = await screen.findByRole("dialog", { name: LINK });
    expect(dialog).toHaveTextContent(
      "This source is read live through each member's own account. Loom reads it for you through the account you choose, and shows you only what that account can read at the source.",
    );
    const group = await within(dialog).findByRole("radiogroup", { name: "Account" });
    expect(within(group).getByRole("radio", { name: "Worker 5f0c2f0a…, profile a1a1a1a1…" })).toBeChecked();
    expect(within(group).getAllByRole("radio")).toHaveLength(1);
    expect(api.listWorkerAccounts).toHaveBeenCalledWith("org-a", "docs", { limit: 50 }, expect.anything());
    await userEvent.click(within(dialog).getByRole("button", { name: SUBMIT }));
    expect(await screen.findByText("You now read wiki through your account.")).toBeInTheDocument();
    expect(api.linkWorkerSource.mock.calls).toEqual([["org-a", "docs", "wiki", CONNECTION]]);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  // Fails when one of several accounts is linked without the person choosing it, or when
  // an entry that names the source's worker and profile does not choose the account on them.
  it("several accounts wait for a choice, and the one on the source's worker and profile is chosen where the entry names them", async () => {
    api.listWorkerAccounts.mockResolvedValue(accounts(account("a1"), account("b2", SECOND)));
    api.linkWorkerSource.mockResolvedValue({ status: "ok" });
    open("link");
    const radios = await screen.findAllByRole("radio");
    expect(radios.map((radio) => radio.getAttribute("aria-checked"))).toEqual(["false", "false"]);
    const submit = screen.getByRole("button", { name: SUBMIT });
    expect(submit).toBeDisabled();
    await userEvent.click(radios[1]);
    await userEvent.click(submit);
    await waitFor(() => expect(api.linkWorkerSource.mock.calls).toEqual([["org-a", "docs", "wiki", SECOND]]));
    cleanup();
    open("link", { worker_id: WORKER, profile_digest: digest("b2") });
    expect(await screen.findByRole("radio", { name: "Worker 5f0c2f0a…, profile b2b2b2b2…" })).toBeChecked();
    expect(screen.getByRole("button", { name: SUBMIT })).toBeEnabled();
  });

  // Fails when a person with nothing to link is shown a button that sends nothing, is not
  // told that the list stops at its first page, or is told that the collection holds no
  // account of theirs when only its first page was read.
  it("no connected account says where to connect and offers no submit", async () => {
    api.listWorkerAccounts.mockResolvedValue(accounts(account("b2", null)));
    open("link");
    expect(
      await screen.findByText(
        "You have no connected worker account in this collection. Connect one under Worker accounts, then come back.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Only the first 50 profiles are listed.")).toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
    expect(screen.queryByRole("button", { name: SUBMIT })).toBeNull();
    cleanup();
    const more = { worker_id: WORKER, profile_digest: digest("b2") };
    api.listWorkerAccounts.mockResolvedValue({ ...accounts(account("b2", null)), next_page: more });
    open("link");
    expect(
      await screen.findByText(
        "None of the first 50 profiles holds a connected account of yours. Connect one under Worker accounts, then come back.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Only the first 50 profiles are listed.")).toBeInTheDocument();
    expect(screen.queryByText(/You have no connected worker account/)).toBeNull();
    expect(screen.queryByRole("button", { name: SUBMIT })).toBeNull();
  });

  // Fails when a read Loom refused, or a server without it, shows an error page or a choice,
  // or when a failed read cannot be asked again.
  it.each([
    ["denied", answers("denied"), "You cannot manage worker accounts in this collection.", 0],
    ["unavailable", answers("unavailable"), "The source worker is unavailable", 0],
    ["absent", absent, "Worker accounts are not available on this deployment yet.", 0],
    ["failed", () => Promise.reject(failure()), "the store did not answer", 1],
  ])("an accounts read that is %s is said, with no choice", async (_name, answer, words, retries) => {
    api.listWorkerAccounts.mockImplementation(answer);
    open("link");
    expect(await screen.findByText(words, { exact: false })).toBeInTheDocument();
    expect(screen.queryByRole("radio")).toBeNull();
    expect(screen.queryByRole("button", { name: SUBMIT })).toBeNull();
    expect(screen.queryAllByRole("button", { name: "Retry" })).toHaveLength(retries);
  });

  // Fails when a refusal reads as a link, closes the dialog, or is sent again unasked.
  it.each([
    [
      "denied",
      answers("denied"),
      "This account cannot be linked to this source. Choose another of your accounts, or ask the source's owner or your operator.",
    ],
    ["overloaded", answers("overloaded"), "Loom was busy and changed nothing: try again."],
    ["unavailable", answers("unavailable"), "This deployment serves no team reads."],
    ["absent", absent, "Linking is not available on this deployment yet."],
    ["failed", () => Promise.reject(failure()), "the store did not answer"],
  ])("each refused link is worded and the dialog stays open: %s", async (_name, answer, words) => {
    api.listWorkerAccounts.mockResolvedValue(accounts(account("a1")));
    api.linkWorkerSource.mockImplementation(answer);
    const onClose = open("link");
    await userEvent.click(await screen.findByRole("button", { name: SUBMIT }));
    expect(await screen.findByText(words, { exact: false })).toHaveAttribute("aria-live", "polite");
    expect(screen.getByRole("dialog", { name: LINK })).toBeInTheDocument();
    expect(screen.queryByText("You now read wiki through your account.")).toBeNull();
    expect(onClose).not.toHaveBeenCalled();
    expect(api.linkWorkerSource).toHaveBeenCalledTimes(1);
  });

  // Fails when the caller's own unlink names a reader, or reads an accounts list it has no
  // use for.
  it("an unlink of the caller's own link sends no reader", async () => {
    api.unlinkWorkerSource.mockResolvedValue({ status: "ok" });
    const onClose = open("unlink");
    const dialog = await screen.findByRole("dialog", { name: "Stop reading wiki with my account?" });
    expect(dialog).toHaveTextContent(
      "Loom stops reading this source through your account now; a read in progress stops at its next step. Your account stays connected, and you can link it again. If you have no link to this source, nothing changes.",
    );
    await userEvent.click(within(dialog).getByRole("button", { name: "Stop reading" }));
    expect(await screen.findByText("No link of yours to wiki is active now.")).toBeInTheDocument();
    expect(api.unlinkWorkerSource.mock.calls).toEqual([["org-a", "docs", "wiki"]]);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(api.listWorkerAccounts).not.toHaveBeenCalled();
  });

  // Fails when a refused unlink reads as done, closes its dialog, or borrows another act's
  // sentence.
  it.each([
    ["unlink", answers("denied"), "Loom refused: you cannot unlink from this source here."],
    [
      "unlink-reader",
      answers("denied"),
      "Loom refused: you cannot end that reader's link here, or the source is gone.",
    ],
    ["unlink", answers("overloaded"), "Another change to the link landed first: try again."],
    ["unlink", answers("unavailable"), "This deployment provisions no source workers."],
    ["unlink-reader", absent, "Linking is not available on this deployment yet."],
    ["unlink", () => Promise.reject(failure()), "the store did not answer"],
  ] as const)("each refused unlink is worded: %s", async (verb, answer, words) => {
    api.unlinkWorkerSource.mockImplementation(answer);
    const onClose = open(verb);
    const dialog = await screen.findByRole("dialog");
    if (verb === "unlink-reader") await userEvent.type(within(dialog).getByRole("textbox", { name: "Reader" }), "ci");
    await userEvent.click(
      within(dialog).getByRole("button", { name: verb === "unlink" ? "Stop reading" : "End link" }),
    );
    expect(await within(dialog).findByText(words, { exact: false })).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByText(/is active now/)).toBeNull();
    expect(onClose).not.toHaveBeenCalled();
    expect(api.unlinkWorkerSource).toHaveBeenCalledTimes(1);
  });

  // Fails when an empty field ends the administrator's own link, when the reader is sent
  // with the spaces typed around it, or when a typed name is drawn as markup.
  it("an administrator's unlink sends the typed reader, trimmed, and nothing while the field is empty", async () => {
    api.unlinkWorkerSource.mockResolvedValue({ status: "ok" });
    const onClose = open("unlink-reader");
    const dialog = await screen.findByRole("dialog", { name: "End a reader's link to wiki" });
    expect(dialog).toHaveTextContent(
      "Ends one member's reads of this source through their own account. The approval, the source and every other reader stay as they are, and the member can link again while the source is shared.",
    );
    const field = within(dialog).getByRole("textbox", { name: "Reader" });
    expect(field).toHaveAccessibleDescription("Their sign-in subject or email.");
    expect(field).toHaveAttribute("autocomplete", "off");
    const submit = within(dialog).getByRole("button", { name: "End link" });
    expect(submit).toBeDisabled();
    await userEvent.type(field, "  ");
    expect(submit).toBeDisabled();
    await userEvent.type(field, "ci<b>@git.example ");
    await userEvent.click(submit);
    const said = await screen.findByText("No link of ci<b>@git.example to wiki is active now.");
    expect(said.querySelector("b")).toBeNull();
    expect(api.unlinkWorkerSource.mock.calls).toEqual([["org-a", "docs", "wiki", "ci<b>@git.example"]]);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  // Fails when a press during an unanswered call sends the link or the unlink a second
  // time.
  it.each([
    ["link", SUBMIT],
    ["unlink", "Stop reading"],
  ] as const)("an unanswered %s takes no second press", async (verb, label) => {
    api.listWorkerAccounts.mockResolvedValue(accounts(account("a1")));
    const pending = held();
    const send = verb === "link" ? api.linkWorkerSource : api.unlinkWorkerSource;
    send.mockReturnValue(pending.call);
    const onClose = open(verb);
    const submit = await screen.findByRole("button", { name: label });
    await userEvent.click(submit);
    expect(submit).toBeDisabled();
    await userEvent.click(submit);
    pending.answer({ status: "ok" });
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(send).toHaveBeenCalledTimes(1);
  });

  // Fails when an answer that is not `ok` and lands after the person closed the dialog is
  // said nowhere.
  it("a refusal that lands after the dialog closed is said in a toast", async () => {
    const pending = held();
    api.unlinkWorkerSource.mockReturnValue(pending.call);
    render(<WhileOpen verb="unlink-reader" />);
    const dialog = await screen.findByRole("dialog", { name: "End a reader's link to wiki" });
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Reader" }), "u2");
    await userEvent.click(within(dialog).getByRole("button", { name: "End link" }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
    pending.answer({ status: "denied" });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Loom refused: you cannot end that reader's link here, or the source is gone.",
    );
    expect(screen.queryByText(/is active now/)).toBeNull();
    expect(api.unlinkWorkerSource.mock.calls).toEqual([["org-a", "docs", "wiki", "u2"]]);
  });

  // Fails when a request that fails after the person closed the dialog is said nowhere, or
  // without the id that finds it in the server's log.
  it("a failed request that lands after the dialog closed is said in a toast, with its request id", async () => {
    const pending = held();
    api.unlinkWorkerSource.mockReturnValue(pending.call);
    render(<WhileOpen verb="unlink" />);
    const dialog = await screen.findByRole("dialog", { name: "Stop reading wiki with my account?" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Stop reading" }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    pending.fail(
      new ApiError({
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "the store did not answer",
        requestId: "req-7f3a",
      }),
    );
    const said = await screen.findByRole("alert");
    expect(said).toHaveTextContent("the store did not answer");
    expect(said).toHaveTextContent("request id req-7f3a");
    expect(api.unlinkWorkerSource).toHaveBeenCalledTimes(1);
  });

  it("the three dialogs have no accessibility violation", async () => {
    api.listWorkerAccounts.mockResolvedValue(accounts(account("a1"), account("b2", SECOND)));
    for (const verb of ["link", "unlink", "unlink-reader"] as const) {
      open(verb);
      await screen.findByRole("dialog");
      if (verb === "link") await screen.findAllByRole("radio");
      expect(await axeViolations(document.body)).toEqual([]);
      cleanup();
    }
  });
});
