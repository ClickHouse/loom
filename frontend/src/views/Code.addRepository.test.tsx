/**
 * The Add-repository dialog keeps two questions apart: whether GitHub lets Loom FETCH the
 * source (a token only when GitHub refuses, or when the person says the repository is
 * private), and who may READ the index in Loom (open / restricted) — two different axes.
 * An answer goes with the value it was asked for: a branch lookup's list or refusal that
 * arrives while the Repository field holds another value is dropped, one for a value typed
 * away and back is kept, an add that fails for another value is said in a toast that names
 * the value, and an add that went through is applied. The token step shows only while the
 * field holds the refused value. A typed token stays through every edit of that field and
 * is sent only by a press: with one on screen the field starts no lookup of its own. A
 * lookup of another value does not wait for one in flight, and the buttons that ask for
 * branches are busy for the value on screen alone. The token field takes the focus from
 * the press of the offer, from a lookup's refusal while the offer or the Add button holds
 * the focus and from an add refused for a token, never from its mount. Find branches and Search the remote
 * keep the focus while their lookup runs, and the search field takes it from Search the
 * remote when the answer removes that button.
 * Under Advanced, its compiler tier select sends the producer `code.repo.add` takes.
 * The one user of a single-user server may name a checkout on the server's disk instead of
 * a remote: the form sends the path as typed, asks for no token and shows the server's
 * refusal; for anyone else a path stays a value the form does not take.
 * Under Advanced, a name stands in the namespace of each index in place of the repository's
 * own: sent only when filled, and checked against the server's rule before the call. A
 * refusal for a branch already indexed or a namespace already taken reads true of both.
 * An add that would give a remote a second name is refused until the new name is sent as
 * `confirm`: the dialog asks for it then, and sends it for the refused value alone.
 * The Add branch dialog says what the branch takes from the entry it is added from. On a
 * card that holds more than one remote the maintainer chooses which one it comes from.
 */
import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { CodeRepoSummary } from "../api/code";
import { ApiError } from "../lib/errors";
import { buildCodeFacet } from "../lib/repositoryCard";
import { axeViolations } from "../test/axe";
import { stubCodeFetch } from "../test/codeRepos";
import { AddBranchDialog, AddRepositoryDialog, sandboxProblem } from "./Code";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    addCodeBranch: vi.fn(),
    addCodeRepo: vi.fn(),
    remoteBranches: vi.fn(),
    isAuthDisabled: () => false,
    isSingleUser: vi.fn(() => false),
  };
});
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

import { addCodeBranch, addCodeRepo, codeRepos, isSingleUser, remoteBranches } from "../api";
import { toast, toastError } from "../components/Toast";

const added = () => ({
  org: "dev",
  namespace: "code-acme-app",
  repo: "acme/app",
  remote: "https://github.com/acme/app.git",
  provider: "github",
  branch: "master",
  join_policy: "open",
  classification: "standard",
  index_stage: "queued",
  my_role: "admin",
  remote_head: "abc",
});

function mount(onSandboxRefused?: () => void) {
  const onAdded = vi.fn();
  const onOpenChange = vi.fn();
  render(
    <AddRepositoryDialog
      open
      org="dev"
      onOpenChange={onOpenChange}
      onAdded={onAdded}
      onSandboxRefused={onSandboxRefused}
    />,
  );
  return { onAdded, onOpenChange };
}

async function fillRepo(repo = "acme/app") {
  fireEvent.change(screen.getByLabelText("Repository"), { target: { value: repo } });
}

const REMOTE = {
  org: "dev",
  repo: "acme/app",
  remote: "https://github.com/acme/app.git",
  provider: "github",
  warnings: [],
  default_branch: "master",
  branches: [
    { name: "master", sha: "a" },
    { name: "26.8", sha: "b" },
    { name: "26.7", sha: "c" },
    { name: "feature/x", sha: "d" },
  ],
  suggested: ["26.8"],
  indexed: [{ branch: "26.7", namespace: "code-app-26-7" }],
  cap: 5,
  total: 4,
  matched: 4,
  truncated: false,
  query: "",
};
/** A remote with more branches than one page holds. */
const LONG = { ...REMOTE, total: 15898, matched: 15898, truncated: true };

describe("Add repository — fetching versus reading are two questions", () => {
  beforeEach(() => {
    vi.mocked(addCodeRepo).mockReset();
    vi.mocked(remoteBranches).mockReset();
    vi.mocked(remoteBranches).mockRejectedValue(new ApiError({ status: 422, code: "REMOTE_REFUSED", message: "no" }));
  });
  afterEach(cleanup);

  it("labels the two sections and never asks for a token up front", () => {
    mount();
    expect(screen.getByText("Fetching from Git")).toBeTruthy();
    expect(screen.getByText("Who can read the index in Loom")).toBeTruthy();
    expect(screen.queryByLabelText("Access token")).toBeNull();
    // the Restricted hint does not tie Loom's rule to the source's visibility
    const restrictedHint = screen.getByText(/approve each reader/);
    expect(screen.getByRole("radio", { name: "Restricted" })).toHaveAccessibleDescription(restrictedHint.textContent);
    expect(restrictedHint.textContent).not.toMatch(/public/i);
    // the fast path for someone who knows: opt into the token field
    fireEvent.click(screen.getByText("It is private — add a token now"));
    expect(screen.getByLabelText("Access token")).toHaveAccessibleDescription(/read access to Contents/);
  });

  it("asks for the token only after GitHub refuses, then resubmits with it", async () => {
    vi.mocked(addCodeRepo)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "REMOTE_REFUSED",
          message: "GitHub did not show acme/app @ master with no token",
        }),
      )
      .mockResolvedValueOnce(added());
    const { onAdded } = mount();
    await fillRepo();
    fireEvent.click(screen.getByRole("button", { name: /Add and start indexing/ }));
    // first attempt: no token sent
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({ repo: "acme/app", access_token: "" });
    // the refusal becomes the token step, in place, with the sentence — not an error banner
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/remote will not show/i);
    expect(alert.textContent).toMatch(/acme\/app/);
    expect(alert.textContent).toMatch(/read access to Contents/);
    expect(alert.textContent).toMatch(/never shown again/);
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeTruthy();
    // no token typed → the submit stays disabled
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: "github_pat_x" } });
    fireEvent.click(screen.getByRole("button", { name: /Add with token/ }));
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(2));
    expect(vi.mocked(addCodeRepo).mock.calls[1][1]).toMatchObject({ access_token: "github_pat_x" });
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
  });

  it.each([
    ["Open", "standard", "open", ""],
    ["Open", "restricted", "approval", "; restricted, as its namespace was"],
    ["Restricted", "restricted", "approval", ""],
    ["Restricted", "restricted", "closed", "; restricted and closed to joins, as its namespace was"],
  ])(
    "the toast says what a namespace taken back kept: asked %s, answered %s %s",
    async (asked, classification, join_policy, note) => {
      vi.mocked(toast).mockClear();
      vi.mocked(addCodeRepo).mockResolvedValueOnce({ ...added(), classification, join_policy });
      mount();
      await fillRepo();
      if (asked === "Restricted") fireEvent.click(screen.getByLabelText(/Restricted/));
      fireEvent.click(screen.getByRole("button", { name: /Add and start indexing/ }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^Added acme\/app/), "ok"));
      const [text] = vi.mocked(toast).mock.calls.find(([t]) => String(t).startsWith("Added")) ?? [""];
      expect(String(text).endsWith(`you maintain them${note}`)).toBe(true);
    },
  );

  it("keeps the reading rule independent of the token, and other refusals stay errors", async () => {
    vi.mocked(addCodeRepo).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "REPO_QUOTA", message: "this org already holds 20 repository indexes" }),
    );
    mount();
    await fillRepo();
    fireEvent.click(screen.getByLabelText(/Restricted/));
    fireEvent.click(screen.getByRole("button", { name: /Add and start indexing/ }));
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({
      join_policy: "approval",
      classification: "restricted",
      access_token: "",
    });
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/20 repository indexes/);
    expect(screen.queryByLabelText("Access token")).toBeNull();
  });

  it("offers the branches GitHub shows, default pre-selected, and adds them in one call", async () => {
    vi.mocked(remoteBranches).mockResolvedValueOnce(REMOTE);
    vi.mocked(addCodeRepo).mockResolvedValueOnce({
      ...added(),
      also: [{ branch: "26.8", namespace: "code-app-26-8", remote_head: "b" }],
      skipped: [],
    });
    const { onAdded } = mount();
    await fillRepo();
    fireEvent.click(screen.getByRole("button", { name: /Find branches/ }));
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledWith("dev", "acme/app", "", ""));
    const list = await screen.findByRole("list", { name: "Branches" });
    expect(list.textContent).toMatch(/master/);
    expect(list.textContent).toMatch(/26\.8/);
    // the default is pre-selected, the indexed one is disabled, the release one is marked
    expect(within(list).getByRole("button", { name: /^master/ })).toHaveAttribute("aria-pressed", "true");
    expect(within(list).getByRole("button", { name: /26\.7 · indexed/ })).toHaveAttribute("aria-disabled", "true");
    expect(within(list).getByRole("button", { name: "26.8 · release" })).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(within(list).getByRole("button", { name: /26\.8/ }));
    fireEvent.click(screen.getByRole("button", { name: /Add 2 branches/ }));
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({
      repo: "acme/app",
      branch: "master",
      branches: ["26.8"],
    });
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
  });

  it("a long branch list is bounded: the search box shows, Search the remote asks GitHub with the query", async () => {
    vi.mocked(remoteBranches)
      .mockResolvedValueOnce(LONG)
      .mockResolvedValueOnce({
        ...REMOTE,
        branches: [
          { name: "master", sha: "a" },
          { name: "22.3", sha: "z" },
        ],
        total: 15898,
        matched: 1,
        truncated: false,
        query: "22.3",
      });
    mount();
    await fillRepo();
    fireEvent.click(screen.getByRole("button", { name: /Find branches/ }));
    const search = await screen.findByLabelText("Search branches");
    expect(screen.getByText(/showing 4 of 15,898/)).toBeTruthy();
    fireEvent.change(search, { target: { value: "22.3" } });
    // not in the page: Search the remote asks the remote's full list
    expect(screen.queryByText(/press Enter/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Search the remote" }));
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(2));
    expect(vi.mocked(remoteBranches).mock.calls[1]).toEqual(["dev", "acme/app", "", "22.3"]);
    await waitFor(() => expect(screen.getByRole("button", { name: /^22\.3/ })).toBeTruthy());
    // the pre-selected default survives the re-query
    expect(screen.getByRole("button", { name: /^master/ })).toHaveAttribute("aria-pressed", "true");
  });

  // After a remote search the page answers that query in full (truncated=false). The text
  // the page answered, in any case, offers no button even where nothing on the page matches
  // it; a different text that misses offers the remote's full list again.
  it("after one remote search, only a different text that misses offers Search the remote", async () => {
    vi.mocked(remoteBranches)
      .mockResolvedValueOnce(LONG)
      .mockResolvedValueOnce({
        ...REMOTE,
        branches: [{ name: "master", sha: "a" }],
        total: 15898,
        matched: 0,
        truncated: false,
        query: "Release-99",
      })
      .mockResolvedValueOnce({
        ...REMOTE,
        branches: [
          { name: "master", sha: "a" },
          { name: "Release-24", sha: "y" },
        ],
        total: 15898,
        matched: 1,
        truncated: false,
        query: "Release-24",
      });
    mount();
    await fillRepo();
    fireEvent.click(screen.getByRole("button", { name: /Find branches/ }));
    const search = await screen.findByLabelText("Search branches");
    fireEvent.change(search, { target: { value: "Release-99" } });
    fireEvent.click(screen.getByRole("button", { name: "Search the remote" }));
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(2));
    // The same text, nothing on the page matching it: the remote already answered it.
    await waitFor(() => expect(screen.queryByRole("button", { name: "Search the remote" })).toBeNull());
    expect(screen.queryByRole("button", { name: /^Release-99/ })).toBeNull();
    // The same text in another case is the same query.
    fireEvent.change(search, { target: { value: "release-99" } });
    expect(screen.queryByRole("button", { name: "Search the remote" })).toBeNull();
    // A different text that misses the page asks the remote again.
    fireEvent.change(search, { target: { value: "Release-24" } });
    fireEvent.click(screen.getByRole("button", { name: "Search the remote" }));
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(3));
    expect(vi.mocked(remoteBranches).mock.calls[2]).toEqual(["dev", "acme/app", "", "Release-24"]);
    await waitFor(() => expect(screen.getByRole("button", { name: /^Release-24/ })).toBeTruthy());
  });

  // A page the server calls whole (not truncated, answering no query) offers no button,
  // whatever the text.
  it("a whole page with no query offers no Search the remote for a text that misses", async () => {
    vi.mocked(remoteBranches).mockResolvedValueOnce({ ...REMOTE, total: 10, matched: 10, truncated: false });
    mount();
    await fillRepo();
    fireEvent.click(screen.getByRole("button", { name: /Find branches/ }));
    const search = await screen.findByLabelText("Search branches");
    fireEvent.change(search, { target: { value: "nothing-like-it" } });
    // Only the pre-selected default stays shown, and it does not match.
    expect(screen.getByText(/showing 1 of 10/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Search the remote" })).toBeNull();
  });

  it("a refused branch listing becomes the token step, and the typed branch still works without a listing", async () => {
    mount();
    await fillRepo("acme/private");
    fireEvent.click(screen.getByRole("button", { name: /Find branches/ }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/remote will not show/i);
    expect(screen.getByLabelText("Access token")).toBeTruthy();
    // A listing asked a question: the focus stays where the person is, so the Repository
    // field is not left and asks nothing a second time.
    expect(screen.getByLabelText("Repository")).toHaveFocus();
    expect(remoteBranches).toHaveBeenCalledTimes(1);
    // without a listing the single Branch field remains the way in
    expect(screen.getByLabelText("Branch")).toBeTruthy();
  });

  it("words a branch listing that lost its connection as a read, which leaves nothing behind", async () => {
    vi.mocked(remoteBranches).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    mount();
    await fillRepo();
    fireEvent.click(screen.getByRole("button", { name: /Find branches/ }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/Lost connection to Loom\.$/);
    expect(alert.textContent).not.toMatch(/may still have committed/);
  });
});

// What the server answers for a checkout: a name it derives from the path, the path as its
// remote, and the branch the checkout is on as the default.
const PATH = "/home/me/src/widgets";
const LOCAL = {
  ...REMOTE,
  repo: "local/0123456789/widgets",
  remote: PATH,
  provider: "git",
  default_branch: "main",
  branches: [
    { name: "main", sha: "a" },
    { name: "fix/thing", sha: "b" },
  ],
  suggested: [],
  indexed: [],
  total: 2,
  matched: 2,
};
const refused = (code: string, message: string) => new ApiError({ status: 422, code, message });
const repoField = () => screen.getByLabelText("Repository");
const findBranches = () => screen.getByRole("button", { name: /Find branches/ });
const addButton = () => screen.getByRole("button", { name: /Add and start indexing/ });
const tokenField = () => screen.queryByLabelText("Access token");
const TOKEN_OFFER = "It is private — add a token now";
/** The next call of `mock` is not answered until `answer` or `refuse` ends it. */
function pending<T>(mock: { mockImplementationOnce(fn: () => Promise<T>): unknown }) {
  let answer: (value: T) => void = () => {};
  let refuse: (reason: unknown) => void = () => {};
  mock.mockImplementationOnce(
    () =>
      new Promise<T>((resolve, reject) => {
        answer = resolve;
        refuse = reject;
      }),
  );
  return {
    answer: (value: T) => act(async () => answer(value)),
    refuse: (reason: unknown) => act(async () => refuse(reason)),
  };
}
/** The dialog's texts for a remote, which it keeps wherever the value is not a path. */
const expectRemoteTexts = () => {
  expect(screen.getByText("Fetching from Git")).toBeTruthy();
  expect(screen.getByText(TOKEN_OFFER)).toBeTruthy();
  expect(screen.getByText("The remote is asked first; nothing is written if it refuses.")).toBeTruthy();
  expect(screen.getByLabelText("Branch")).toHaveAccessibleDescription(
    "Or use Find branches to choose from what the remote shows.",
  );
  expect(screen.getByRole("radio", { name: "Open" })).toHaveAccessibleDescription(
    "Anyone in the org joins as a reader at once.",
  );
  expect(screen.getByRole("radio", { name: "Restricted" })).toHaveAccessibleDescription(
    "You approve each reader. Access is per person; the source's own visibility does not change this.",
  );
};

describe("Add repository — an answer goes with the value it was asked for", () => {
  const refusalWords = () => screen.getByRole("alert").textContent;
  const REFUSALS: [string, ApiError][] = [
    ["for a token", refused("REMOTE_REFUSED", "no")],
    ["for another reason", refused("BAD_REPO", "no such repository")],
  ];

  beforeEach(() => {
    vi.mocked(addCodeRepo).mockReset();
    vi.mocked(remoteBranches).mockReset();
    vi.mocked(toast).mockClear();
    vi.mocked(toastError).mockClear();
  });
  afterEach(cleanup);

  it("shows a refused remote's words only while the field holds it, and keeps a typed token on screen for another remote", async () => {
    // A remote that shows nothing without a token, and its branches with one.
    vi.mocked(remoteBranches).mockImplementation(async (_org, _repo, token) => {
      if (!token) throw refused("REMOTE_REFUSED", "no");
      return REMOTE;
    });
    mount();
    await fillRepo("acme/private");
    fireEvent.click(findBranches());
    await screen.findByLabelText("Access token");
    expect(refusalWords()).toMatch(/will not show acme\/private without a token/);
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: "github_pat_x" } });
    // Another remote was never asked: no words about it, and the plain Add. The token is the
    // person's input: it stays, in its field.
    await fillRepo("acme/other");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText(/without a token/)).toBeNull();
    expect(tokenField()).toHaveValue("github_pat_x");
    expect(addButton()).toBeEnabled();
    // What the field shows is what goes with the call.
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/other", "github_pat_x", ""));
    await screen.findByRole("list", { name: "Branches" });
    // Emptied, the field stays under the person's hands and holds no add of this remote.
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: "" } });
    expect(tokenField()).toHaveValue("");
    expect(addButton()).toBeEnabled();
    // The refused remote again: its words are back, and Add waits for a token.
    await fillRepo("acme/private");
    expect(refusalWords()).toMatch(/will not show acme\/private without a token/);
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeDisabled();
  });

  it("offers the token again for another remote while none was typed, and the step again for the refused one", async () => {
    vi.mocked(remoteBranches).mockRejectedValue(refused("REMOTE_REFUSED", "no"));
    mount();
    // The value is the one the call sends: what the field holds, less the white space around it.
    await fillRepo(" acme/private");
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/private", "", ""));
    await screen.findByLabelText("Access token");
    // One more character is another remote: the dialog as it was before the refusal.
    await fillRepo("acme/private2");
    expect(tokenField()).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText(TOKEN_OFFER)).toBeTruthy();
    expect(addButton()).toBeEnabled();
    // The refused value again, with other white space around it. The field that returns takes
    // no focus.
    await fillRepo("acme/private  ");
    expect(refusalWords()).toMatch(/will not show acme\/private without a token/);
    expect(tokenField()).toHaveValue("");
    expect(repoField()).toHaveFocus();
  });

  /** The lookup, asked for `repo` by Find branches and not answered yet. */
  const askedLookup = async (repo: string) => {
    const lookup = pending(vi.mocked(remoteBranches));
    mount();
    await fillRepo(repo);
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
    return lookup;
  };

  it("drops a branch list that arrives after the value changed", async () => {
    const { answer } = await askedLookup("acme/app");
    await fillRepo("acme/other");
    await answer(REMOTE);
    // The list is acme/app's: acme/other keeps the Branch field, and is asked on its own.
    expect(screen.queryByRole("list", { name: "Branches" })).toBeNull();
    expect(screen.getByLabelText("Branch")).toBeTruthy();
    vi.mocked(remoteBranches).mockResolvedValueOnce(REMOTE);
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/other", "", ""));
    expect(await screen.findByRole("list", { name: "Branches" })).toBeTruthy();
  });

  it.each(REFUSALS)("drops a branch lookup's refusal %s that arrives after the value changed", async (_why, error) => {
    const { refuse } = await askedLookup("acme/private");
    await fillRepo("acme/other");
    await refuse(error);
    // acme/other was not asked: no token step and no error is about it.
    expect(tokenField()).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText(TOKEN_OFFER)).toBeTruthy();
    // Nor is the refusal kept for the value it was of.
    await fillRepo("acme/private");
    expect(tokenField()).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // What decides is the value the field holds when the answer arrives, not an edit before it.
  it("shows a branch list that arrives after the value was typed away and back", async () => {
    const { answer } = await askedLookup("acme/app");
    await fillRepo("acme/other");
    await fillRepo("acme/app");
    await answer(REMOTE);
    expect(screen.getByRole("list", { name: "Branches" })).toBeTruthy();
    expect(remoteBranches).toHaveBeenCalledTimes(1);
  });

  it("opens the token step for a refusal that arrives after the value was typed away and back", async () => {
    const { refuse } = await askedLookup("acme/private");
    await fillRepo("acme/other");
    await fillRepo("acme/private");
    await refuse(refused("REMOTE_REFUSED", "no"));
    expect(refusalWords()).toMatch(/will not show acme\/private without a token/);
    expect(tokenField()).toHaveValue("");
    expect(remoteBranches).toHaveBeenCalledTimes(1);
  });

  it("takes an error off the screen when the value changes", async () => {
    vi.mocked(remoteBranches).mockRejectedValueOnce(refused("BAD_REPO", "no such repository"));
    mount();
    await fillRepo("acme/gone");
    fireEvent.click(findBranches());
    expect((await screen.findByRole("alert")).textContent).toMatch(/no such repository/);
    await fillRepo("acme/other");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // The person pressed Add: what it came to is said. The dialog's error line names no value,
  // so once the field holds another, a toast that names the value says it.
  it.each(REFUSALS)(
    "says an add's refusal %s that arrives after the value changed in a toast that names the value",
    async (_why, error) => {
      const { refuse } = pending(vi.mocked(addCodeRepo));
      mount();
      await fillRepo("acme/private");
      fireEvent.click(addButton());
      await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
      await fillRepo("acme/other");
      await refuse(error);
      expect(toastError).toHaveBeenCalledTimes(1);
      expect(toastError).toHaveBeenCalledWith("Couldn't add acme/private", error);
      // Nothing in the dialog is about acme/other, and nothing is kept for acme/private.
      expect(screen.queryByRole("alert")).toBeNull();
      expect(tokenField()).toBeNull();
      await fillRepo("acme/private");
      expect(screen.queryByRole("alert")).toBeNull();
      expect(tokenField()).toBeNull();
      // The add ended: the button sends the next one.
      vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
      fireEvent.click(addButton());
      await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(2));
    },
  );

  it("says an add that fails after Cancel in a toast, and leaves the emptied dialog as it is", async () => {
    const { refuse } = pending(vi.mocked(addCodeRepo));
    mount();
    await fillRepo("acme/private");
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(repoField()).toHaveValue("");
    const lost = new TypeError("Failed to fetch");
    await refuse(lost);
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledWith("Couldn't add acme/private", lost);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // An add that went through is a fact of the server whatever the field holds by then.
  it("applies an add that goes through after the value changed: its toast, the closed dialog and the page's reload", async () => {
    const { answer } = pending(vi.mocked(addCodeRepo));
    const { onAdded, onOpenChange } = mount();
    await fillRepo("acme/app");
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    await fillRepo("acme/other");
    await answer(added());
    expect(toast).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith(
      "Added acme/app — 1 branch indexing within two minutes; you maintain them",
      "ok",
    );
    expect(toastError).not.toHaveBeenCalled();
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(onAdded).toHaveBeenCalledTimes(1);
    // The form is emptied with the dialog it closes.
    expect(repoField()).toHaveValue("");
  });

  // What a refusal says of the server is passed on whatever the field holds by then.
  const NO_SANDBOX = refused(
    "SANDBOX_UNAVAILABLE",
    "adding repositories or branches from the page needs the repository-job sandbox, which this deployment cannot run",
  );

  it("tells the page of a missing sandbox from a branch lookup's refusal that arrives after the value changed", async () => {
    const lookup = pending(vi.mocked(remoteBranches));
    const onSandboxRefused = vi.fn();
    mount(onSandboxRefused);
    await fillRepo("acme/app");
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
    await fillRepo("acme/other");
    await lookup.refuse(NO_SANDBOX);
    // The lookup's words are dropped with its answer; the page still hears of the sandbox.
    expect(screen.queryByRole("alert")).toBeNull();
    expect(onSandboxRefused).toHaveBeenCalledTimes(1);
  });

  it("tells the page of a missing sandbox from an add's refusal that arrives after the value changed", async () => {
    const { refuse } = pending(vi.mocked(addCodeRepo));
    const onSandboxRefused = vi.fn();
    mount(onSandboxRefused);
    await fillRepo("acme/app");
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    await fillRepo("acme/other");
    await refuse(NO_SANDBOX);
    expect(toastError).toHaveBeenCalledWith("Couldn't add acme/app", NO_SANDBOX);
    expect(onSandboxRefused).toHaveBeenCalledTimes(1);
  });

  // Pressed, the offer leaves the screen, and the focus with it unless the field takes it.
  it("puts the focus in the token field at the press of the offer, and the add does not wait for a token", async () => {
    vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
    const user = userEvent.setup();
    mount();
    await user.click(screen.getByText(TOKEN_OFFER));
    expect(tokenField()).toHaveFocus();
    // The field the person opened is a plain one: no words, and Add as for any remote.
    await fillRepo();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(addButton()).toBeEnabled();
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({ repo: "acme/app", access_token: "" });
  });

  // A lookup's refusal replaces the offer with the token step. With the focus on the offer,
  // the field takes it; on any other control it stays, as the refused branch listing of the
  // first block has it.
  it("moves the focus from the offer to the token field when a lookup's refusal replaces the offer", async () => {
    const { refuse } = await askedLookup("acme/private");
    act(() => screen.getByRole("button", { name: TOKEN_OFFER }).focus());
    await refuse(refused("REMOTE_REFUSED", "no"));
    expect(refusalWords()).toMatch(/will not show acme\/private without a token/);
    expect(tokenField()).toHaveFocus();
  });

  // A lookup's refusal also disables Add, which waits for a token: with the focus on Add,
  // the field takes it.
  it("moves the focus from Add to the token field when a lookup's refusal disables Add", async () => {
    const { refuse } = await askedLookup("acme/private");
    act(() => addButton().focus());
    await refuse(refused("REMOTE_REFUSED", "no"));
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeDisabled();
    expect(tokenField()).toHaveFocus();
  });

  // Refused, Add waits for a token: the field that takes it has the focus.
  it("puts the focus in the token field when an add is refused for a token", async () => {
    vi.mocked(addCodeRepo).mockRejectedValueOnce(refused("REMOTE_REFUSED", "no"));
    // The Repository field asks for the branches as the focus leaves it, and is refused too.
    vi.mocked(remoteBranches).mockRejectedValue(refused("REMOTE_REFUSED", "no"));
    mount();
    await fillRepo("acme/private");
    expect(repoField()).toHaveFocus();
    fireEvent.click(addButton());
    await waitFor(() => expect(tokenField()).toHaveFocus());
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeDisabled();
  });

  // The field is on screen before the refusal, so it does not mount at it: the focus moves
  // only if the refusal itself moves it.
  it("moves the focus to a token field already on screen when an add is refused for a token", async () => {
    vi.mocked(addCodeRepo).mockRejectedValueOnce(refused("REMOTE_REFUSED", "no"));
    vi.mocked(remoteBranches).mockRejectedValue(refused("REMOTE_REFUSED", "no"));
    mount();
    // The person opened the field, left it empty and went back to the Repository field.
    fireEvent.click(screen.getByText(TOKEN_OFFER));
    act(() => repoField().focus());
    await fillRepo("acme/private");
    expect(tokenField()).toHaveValue("");
    expect(repoField()).toHaveFocus();
    fireEvent.click(addButton());
    await waitFor(() => expect(tokenField()).toHaveFocus());
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeDisabled();
  });

  // Tab from the Repository field lands on Find branches as the field's own lookup starts: a
  // button that turned disabled there would drop the focus to the page.
  it("keeps Find branches focusable while the lookup the Repository field started runs", async () => {
    pending(vi.mocked(remoteBranches));
    const user = userEvent.setup();
    mount();
    await user.type(repoField(), "acme/app");
    await user.tab();
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
    expect(findBranches()).toHaveFocus();
    expect(findBranches()).toBeEnabled();
    expect(findBranches()).toHaveAttribute("aria-busy", "true");
  });

  // A typo corrected while its lookup runs. The corrected value is asked at once, and the
  // button is busy for a value only while the field holds it.
  it("asks a corrected value while the lookup of the first one runs, drops the first answer and shows the second", async () => {
    const first = pending(vi.mocked(remoteBranches));
    const second = pending(vi.mocked(remoteBranches));
    const user = userEvent.setup();
    mount();
    await user.type(repoField(), "acme/ap");
    await user.tab();
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
    expect(findBranches()).toHaveAttribute("aria-busy", "true");
    await user.type(repoField(), "p");
    expect(findBranches()).not.toHaveAttribute("aria-busy");
    await user.tab();
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(2));
    expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/app", "", "");
    expect(findBranches()).toHaveAttribute("aria-busy", "true");
    // The first lookup ends: nothing of it is shown, and the button stays busy for the second.
    await first.refuse(refused("BAD_REPO", "no such repository"));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(findBranches()).toHaveAttribute("aria-busy", "true");
    await second.answer(REMOTE);
    expect(screen.getByRole("list", { name: "Branches" })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Refresh branches/ })).not.toHaveAttribute("aria-busy");
  });

  // Cancel forgets the lookups in flight, and the end of one of them ends no later lookup,
  // of another value or of the same one.
  it.each([
    ["another value", "acme/other"],
    ["the same value", "acme/app"],
  ])("keeps a lookup of %s made after Cancel busy when the lookup from before it ends", async (_which, next) => {
    const first = await askedLookup("acme/app");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(repoField()).toHaveValue("");
    const second = pending(vi.mocked(remoteBranches));
    await fillRepo(next);
    expect(findBranches()).not.toHaveAttribute("aria-busy");
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(2));
    await first.refuse(new TypeError("Failed to fetch"));
    expect(findBranches()).toHaveAttribute("aria-busy", "true");
    // Busy, the button takes no press.
    fireEvent.click(findBranches());
    expect(remoteBranches).toHaveBeenCalledTimes(2);
    await second.answer(REMOTE);
    expect(screen.getByRole("button", { name: /Refresh branches/ })).not.toHaveAttribute("aria-busy");
  });

  // Its own answer removes Search the remote. A button that turned disabled for the lookup
  // would drop the focus to the page at the press; one that left with it, at the answer.
  /** A long list, a text its page misses, and Search the remote pressed by keyboard: the
   *  lookup it started is not answered yet. */
  const pressedSearchRemote = async () => {
    vi.mocked(remoteBranches).mockResolvedValueOnce(LONG);
    const { answer } = pending(vi.mocked(remoteBranches));
    const user = userEvent.setup();
    mount();
    await fillRepo();
    fireEvent.click(findBranches());
    const search = await screen.findByLabelText("Search branches");
    await user.type(search, "22.3");
    const button = screen.getByRole("button", { name: "Search the remote" });
    act(() => button.focus());
    await user.keyboard("{Enter}");
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(2));
    return { answer, button, search };
  };

  it("keeps Search the remote focusable while its lookup runs, and gives the focus to the search field when the answer removes the button", async () => {
    const { answer, button, search } = await pressedSearchRemote();
    expect(button).toHaveFocus();
    expect(button).toBeEnabled();
    expect(button).toHaveAttribute("aria-busy", "true");
    await answer({
      ...REMOTE,
      branches: [
        { name: "master", sha: "a" },
        { name: "22.3", sha: "z" },
      ],
      total: 15898,
      matched: 1,
      truncated: false,
      query: "22.3",
    });
    expect(screen.queryByRole("button", { name: "Search the remote" })).toBeNull();
    expect(search).toHaveFocus();
  });

  // An answer that still leaves the text unanswered keeps the button, and the focus on it.
  it("leaves the focus on Search the remote when its answer keeps the button on screen", async () => {
    const { answer, button } = await pressedSearchRemote();
    await answer(LONG);
    expect(screen.getByRole("button", { name: "Search the remote" })).toBe(button);
    expect(button).toHaveFocus();
    expect(button).not.toHaveAttribute("aria-busy");
  });
});

describe("Add repository — a token is sent only by a press", () => {
  const typeToken = (value: string) => fireEvent.change(screen.getByLabelText("Access token"), { target: { value } });
  /** The focus leaves the Repository field, which asks for the branches on its own: no press. */
  const leaveRepoField = () => fireEvent.blur(repoField());
  const PRESSES: [string, () => void][] = [
    ["Find branches", () => fireEvent.click(findBranches())],
    ["Enter in the Repository field", () => fireEvent.keyDown(repoField(), { key: "Enter" })],
  ];

  beforeEach(() => {
    vi.mocked(addCodeRepo).mockReset();
    vi.mocked(remoteBranches).mockReset();
    // Every remote here shows nothing without a token, and its branches with one.
    vi.mocked(remoteBranches).mockImplementation(async (_org, repo, token) => {
      if (repo === PATH) return LOCAL;
      if (!token) throw refused("REMOTE_REFUSED", "no");
      return REMOTE;
    });
  });
  afterEach(() => {
    cleanup();
    vi.mocked(isSingleUser).mockReturnValue(false);
  });

  /** acme/private refused, then a token typed for it and not sent: one call. */
  const tokenTypedForPrivate = async () => {
    mount();
    await fillRepo("acme/private");
    fireEvent.click(findBranches());
    await screen.findByLabelText("Access token");
    typeToken("github_pat_x");
    expect(remoteBranches).toHaveBeenCalledTimes(1);
  };

  it.each(PRESSES)(
    "starts no lookup of another remote as the focus leaves the field with a token on screen, and %s sends the token",
    async (_press, press) => {
      await tokenTypedForPrivate();
      await fillRepo("acme/other");
      leaveRepoField();
      // Nothing is asked, so nothing is refused: the token stays in its field for a press.
      expect(remoteBranches).toHaveBeenCalledTimes(1);
      expect(screen.queryByRole("alert")).toBeNull();
      expect(tokenField()).toHaveValue("github_pat_x");
      press();
      await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(2));
      expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/other", "github_pat_x", "");
    },
  );

  it.each(PRESSES)(
    "starts no lookup as the focus leaves the field when the token was typed before the remote, and %s sends the token",
    async (_press, press) => {
      mount();
      fireEvent.click(screen.getByText(TOKEN_OFFER));
      typeToken("github_pat_x");
      await fillRepo("acme/app");
      leaveRepoField();
      expect(remoteBranches).not.toHaveBeenCalled();
      press();
      await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
      expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/app", "github_pat_x", "");
    },
  );

  // Which remote the token was typed for, or went to before, changes nothing.
  it("starts no lookup of the remote the token was typed for, or of one it already went to", async () => {
    await tokenTypedForPrivate();
    leaveRepoField();
    expect(remoteBranches).toHaveBeenCalledTimes(1);
    fireEvent.click(findBranches());
    await screen.findByRole("list", { name: "Branches" });
    expect(remoteBranches).toHaveBeenCalledTimes(2);
    expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/private", "github_pat_x", "");
    // Typed away and back, the value has no list on screen.
    await fillRepo("acme/other");
    await fillRepo("acme/private");
    expect(screen.queryByRole("list", { name: "Branches" })).toBeNull();
    leaveRepoField();
    expect(remoteBranches).toHaveBeenCalledTimes(2);
  });

  // A click takes the focus out of the Repository field before it presses. The field starts
  // no lookup there, so the press is the one call, and the token goes with it.
  it("sends the token with a click on Find branches that takes the focus from the Repository field", async () => {
    const user = userEvent.setup();
    await tokenTypedForPrivate();
    await user.clear(repoField());
    await user.type(repoField(), "acme/other");
    await user.click(findBranches());
    await screen.findByRole("list", { name: "Branches" });
    expect(remoteBranches).toHaveBeenCalledTimes(2);
    expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/other", "github_pat_x", "");
  });

  it("starts the lookup as the focus leaves the field once the token field is emptied", async () => {
    await tokenTypedForPrivate();
    typeToken("");
    await fillRepo("acme/other");
    leaveRepoField();
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/other", "", ""));
  });

  it("starts the lookup of a path, which takes no token, while a token is kept", async () => {
    vi.mocked(isSingleUser).mockReturnValue(true);
    await tokenTypedForPrivate();
    await fillRepo(PATH);
    leaveRepoField();
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", PATH, "", ""));
  });

  it("sends the token with the branch search of a long list", async () => {
    vi.mocked(remoteBranches).mockResolvedValue(LONG);
    mount();
    fireEvent.click(screen.getByText(TOKEN_OFFER));
    typeToken("github_pat_x");
    await fillRepo("acme/app");
    fireEvent.click(findBranches());
    const search = await screen.findByLabelText("Search branches");
    fireEvent.change(search, { target: { value: "22.3" } });
    fireEvent.keyDown(search, { key: "Enter" });
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/app", "github_pat_x", "22.3"));
  });

  it("sends the token with an add of another remote, and starts no lookup of it as the focus leaves the field", async () => {
    vi.mocked(addCodeRepo).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "REPO_QUOTA", message: "this org already holds 20 repository indexes" }),
    );
    await tokenTypedForPrivate();
    await fillRepo("acme/other");
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({ repo: "acme/other", access_token: "github_pat_x" });
    await screen.findByRole("alert");
    leaveRepoField();
    expect(remoteBranches).toHaveBeenCalledTimes(1);
  });
});

describe("Add repository — a checkout on a single-user server", () => {
  beforeEach(() => {
    vi.mocked(isSingleUser).mockReturnValue(true);
    vi.mocked(addCodeRepo).mockReset();
    vi.mocked(remoteBranches).mockReset();
    vi.mocked(toast).mockClear();
  });
  afterEach(() => {
    cleanup();
    vi.mocked(isSingleUser).mockReturnValue(false);
  });

  it.each([[PATH], [`file://${PATH}`], [`FILE://${PATH}`]])(
    "takes %s: Find branches and Add are enabled, and the hint gives the setting as a step",
    async (value) => {
      mount();
      expect(screen.getByLabelText("Repository")).toHaveAccessibleDescription(
        "owner/name, an HTTPS/SSH Git URL, or the absolute path of a checkout on this machine. For a path, first list a directory that holds it in LOOM_CODE_LOCAL_ROOTS and restart the server.",
      );
      expect(findBranches()).toBeDisabled();
      expect(addButton()).toBeDisabled();
      await fillRepo(value);
      expect(findBranches()).toBeEnabled();
      expect(addButton()).toBeEnabled();
    },
  );

  // The server refuses a path that is not absolute and a file URL with a host: the form
  // sends neither.
  it.each([["~/src/widgets"], ["file://localhost/home/me/src/widgets"]])("does not take %s", async (value) => {
    mount();
    await fillRepo(value);
    expect(findBranches()).toBeDisabled();
    expect(addButton()).toBeDisabled();
  });

  it("sends the path as typed, less the whitespace around it, with no token, and says what was added", async () => {
    vi.mocked(remoteBranches).mockResolvedValueOnce(LOCAL);
    vi.mocked(addCodeRepo).mockResolvedValueOnce({
      ...added(),
      repo: "local/0123456789/my-repo",
      remote: "/home/me/src/My Repo",
      provider: "git",
      branch: "main",
      join_policy: "approval",
    });
    const { onAdded, onOpenChange } = mount();
    await fillRepo("  /home/me/src/My Repo/  ");
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledWith("dev", "/home/me/src/My Repo/", "", ""));
    const list = await screen.findByRole("list", { name: "Branches" });
    expect(within(list).getByRole("button", { name: /^main/ })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({
      repo: "/home/me/src/My Repo/",
      branch: "main",
      access_token: "",
    });
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    // What the person sees: the toast names the entry the server made, and the dialog
    // closes, empty for the next add.
    expect(toast).toHaveBeenCalledWith(
      "Added local/0123456789/my-repo — 1 branch indexing within two minutes; you maintain them",
      "ok",
    );
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.getByLabelText("Repository")).toHaveValue("");
  });

  it("offers no path to anyone else: the texts are a remote's and a path keeps both buttons disabled", async () => {
    vi.mocked(isSingleUser).mockReturnValue(false);
    mount();
    const field = screen.getByLabelText("Repository");
    expect(field).toHaveAccessibleDescription("owner/name, or paste an HTTPS/SSH Git URL");
    expect(
      screen.getByText(/whether the Git host lets Loom fetch the source, and who may read the index/),
    ).toBeTruthy();
    for (const value of [PATH, `file://${PATH}`]) {
      await fillRepo(value);
      expect(findBranches()).toBeDisabled();
      expect(addButton()).toBeDisabled();
      expectRemoteTexts();
      // Neither leaving the field nor Enter in it asks the server about the value.
      fireEvent.blur(field);
      fireEvent.keyDown(field, { key: "Enter" });
    }
    expect(remoteBranches).not.toHaveBeenCalled();
  });

  it("says what is read, which branch an empty field means and what each reading rule does", async () => {
    mount();
    // Before anything is typed the dialog names both sources, and its text stays as the
    // value changes: it sits above the field.
    const intro =
      /whether Loom can get the source, from a Git host that lets it fetch or from a checkout on this machine, and who may read the index/;
    expect(screen.getByText(intro)).toBeTruthy();
    // A remote reads on this server as on any other: the path's texts follow the value,
    // not the server.
    await fillRepo("acme/app");
    expectRemoteTexts();
    await fillRepo(PATH);
    expect(screen.getByText(intro)).toBeTruthy();
    expect(screen.getByText("Reading from this machine")).toBeTruthy();
    expect(screen.queryByText("Fetching from Git")).toBeNull();
    expect(
      screen.getByText(
        "Loom reads what the branch has committed, from this disk and with no token. Uncommitted changes and untracked files are not indexed.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("The repository is read first; nothing is written if that fails.")).toBeTruthy();
    expect(screen.queryByText("The remote is asked first; nothing is written if it refuses.")).toBeNull();
    expect(screen.getByLabelText("Branch")).toHaveAccessibleDescription(
      "Empty means the branch the checkout is on. Or use Find branches to choose one.",
    );
    // The server registers a path with approval under either choice: Open promises no
    // instant join, and Restricted says what it adds.
    expect(screen.getByRole("radio", { name: "Open" })).toHaveAccessibleDescription(
      "A checkout on this machine starts with approval: a maintainer approves each reader, and nobody joins at once.",
    );
    expect(screen.getByRole("radio", { name: "Restricted" })).toHaveAccessibleDescription(
      "A maintainer approves each reader here too. Restricted adds that a reader's token must name the index, and that it is never open to the whole org.",
    );
    expect(await axeViolations(screen.getByRole("dialog"))).toEqual([]);
  });

  it("a refused branch lookup of a path shows the server's words and opens no token step", async () => {
    vi.mocked(remoteBranches).mockRejectedValueOnce(
      refused("REMOTE_REFUSED", "local/0123456789/widgets has no branches"),
    );
    mount();
    await fillRepo(PATH);
    fireEvent.click(findBranches());
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/local\/0123456789\/widgets has no branches/);
    expect(alert.textContent).not.toMatch(/without a token/);
    expect(tokenField()).toBeNull();
    // The typed branch is still the way in.
    expect(screen.getByLabelText("Branch")).toBeTruthy();
    expect(addButton()).toBeEnabled();
  });

  it("a refused add of a path shows the server's words; the button stays Add and stays enabled", async () => {
    vi.mocked(addCodeRepo)
      .mockRejectedValueOnce(refused("REMOTE_REFUSED", "local/0123456789/widgets has no branch named 'nope'"))
      .mockResolvedValueOnce({ ...added(), repo: "local/0123456789/widgets", join_policy: "approval" });
    const { onAdded } = mount();
    await fillRepo(PATH);
    fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "nope" } });
    fireEvent.click(addButton());
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/local\/0123456789\/widgets has no branch named 'nope'/);
    expect(screen.queryByRole("button", { name: /Add with token/ })).toBeNull();
    expect(tokenField()).toBeNull();
    expect(addButton()).toBeEnabled();
    // Fixed, the same button sends it again.
    fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "main" } });
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(2));
    expect(vi.mocked(addCodeRepo).mock.calls[1][1]).toMatchObject({ repo: PATH, branch: "main", access_token: "" });
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
  });

  it.each([
    // No directory is listed: the refusal of a path, then what to set.
    "repository must use HTTPS or SSH; local and file remotes are not allowed; to add a path on this machine, list its directory in LOOM_CODE_LOCAL_ROOTS and restart the server",
    // The path is under no listed directory: the list as the server holds it.
    "the path is not under a directory LOOM_CODE_LOCAL_ROOTS lists; it is compared as written, with no symlink followed, against the list as the server resolved it: /home/me/code",
    "/home/me/src/widgets is a linked worktree; add its main repository /home/me/src/main instead",
    // Another entry holds the checkout's name: BAD_REPO, so no lead-in says it is indexed already.
    "another entry already holds the name this checkout gets; rename the checkout's folder",
  ])("shows the server's reason for a path it does not take: %s", async (sentence) => {
    vi.mocked(remoteBranches).mockRejectedValueOnce(refused("BAD_REPO", sentence));
    vi.mocked(addCodeRepo).mockRejectedValueOnce(refused("BAD_REPO", sentence));
    mount();
    await fillRepo(PATH);
    fireEvent.click(findBranches());
    expect((await screen.findByRole("alert")).textContent).toBe(`Not accepted: ${sentence}.`);
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect((await screen.findByRole("alert")).textContent).toBe(`Not accepted: ${sentence}.`);
    expect(tokenField()).toBeNull();
    expect(screen.queryByRole("button", { name: /Add with token/ })).toBeNull();
    expect(addButton()).toBeEnabled();
  });

  it("a repository whose HEAD names no branch is refused in the server's words, with the Branch field to fill", async () => {
    const sentence = "the repository's HEAD names no branch that has a commit; name a branch";
    vi.mocked(addCodeRepo).mockRejectedValueOnce(refused("BAD_BRANCH", sentence));
    mount();
    await fillRepo(PATH);
    fireEvent.click(addButton());
    expect((await screen.findByRole("alert")).textContent).toBe(`Not accepted: ${sentence}.`);
    // The add went without a branch, which the server reads as the one the checkout is on.
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({ repo: PATH, branch: "" });
    expect(tokenField()).toBeNull();
    expect(screen.queryByRole("button", { name: /Add with token/ })).toBeNull();
    expect(screen.getByLabelText("Branch")).toBeTruthy();
    expect(addButton()).toBeEnabled();
  });

  it("a host without the sandbox refuses a path in the server's words, with no token step", async () => {
    // The sentence `_require_sandbox` (server/code/app/repo_admin.py) gives where the
    // deployment cannot run the sandbox.
    const sentence =
      "adding repositories or branches from the page needs the repository-job sandbox, which this deployment cannot run (`loom doctor` says why); ask the operator, who can list the repository in LOOM_CODE_REPOS_JSON instead";
    vi.mocked(remoteBranches).mockRejectedValueOnce(refused("SANDBOX_UNAVAILABLE", sentence));
    vi.mocked(addCodeRepo).mockRejectedValueOnce(refused("SANDBOX_UNAVAILABLE", sentence));
    const onSandboxRefused = vi.fn();
    mount(onSandboxRefused);
    await fillRepo(PATH);
    fireEvent.click(findBranches());
    expect((await screen.findByRole("alert")).textContent).toContain(sentence);
    expect(onSandboxRefused).toHaveBeenCalledTimes(1);
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect((await screen.findByRole("alert")).textContent).toContain(sentence);
    // The page reads the server's health again after each refusal.
    await waitFor(() => expect(onSandboxRefused).toHaveBeenCalledTimes(2));
    expect(tokenField()).toBeNull();
    expect(screen.queryByRole("button", { name: /Add with token/ })).toBeNull();
    expect(addButton()).toBeEnabled();
  });

  it("keeps the token step a remote's refusal opened through a path: off screen and unsent for the path, back with its token for the remote", async () => {
    vi.mocked(remoteBranches).mockImplementation(async (_org, repo) => {
      if (repo !== PATH) throw refused("REMOTE_REFUSED", "no");
      return LOCAL;
    });
    mount();
    const field = screen.getByLabelText("Repository");
    // A remote refuses: the token step opens, and Add waits for a token.
    await fillRepo("acme/private");
    expect(screen.getByText("Fetching from Git")).toBeTruthy();
    expect(screen.getByText(TOKEN_OFFER)).toBeTruthy();
    fireEvent.click(findBranches());
    await screen.findByLabelText("Access token");
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: "github_pat_x" } });
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeEnabled();
    // A path: no token field, no offer of one, and the plain Add, enabled.
    await fillRepo(PATH);
    expect(tokenField()).toBeNull();
    expect(screen.queryByText(TOKEN_OFFER)).toBeNull();
    expect(screen.queryByText(/without a token/)).toBeNull();
    expect(screen.queryByRole("button", { name: /Add with token/ })).toBeNull();
    expect(addButton()).toBeEnabled();
    // The token typed for the remote does not go with the path.
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", PATH, "", ""));
    await screen.findByRole("list", { name: "Branches" });
    // The refused remote again: the step is back with its words and the token typed for it,
    // and the field that returns takes no focus.
    await fillRepo("acme/private");
    expect(screen.getByRole("alert").textContent).toMatch(/will not show acme\/private without a token/);
    expect(tokenField()).toHaveValue("github_pat_x");
    expect(field).toHaveFocus();
    // The remote's token goes with its add: only a path is sent without one.
    vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
    fireEvent.click(screen.getByRole("button", { name: /Add with token/ }));
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({
      repo: "acme/private",
      access_token: "github_pat_x",
    });
  });

  // Typed, as a person does it: the keys after the one that makes the value a remote again
  // must land in the Repository field, not in a token field that opens under them.
  it("typing a path and then a remote after a refusal keeps the focus in the Repository field", async () => {
    vi.mocked(remoteBranches).mockImplementation(async (_org, repo) => {
      if (repo === "acme/x") throw refused("REMOTE_REFUSED", "no");
      return repo === "/src/w" ? LOCAL : REMOTE;
    });
    const user = userEvent.setup();
    mount();
    const field = screen.getByLabelText("Repository");
    await user.type(field, "acme/x");
    await user.click(findBranches());
    await user.type(await screen.findByLabelText("Access token"), "tok");
    // Back in the Repository field, a path is typed over the remote: the token field is off
    // screen.
    await user.clear(field);
    await user.keyboard("/src/w");
    expect(field).toHaveValue("/src/w");
    expect(tokenField()).toBeNull();
    // A remote is typed over the path, select-all first. The token field is back at the
    // Backspace, since an empty value is no path, and every letter typed after it is the
    // Repository field's.
    await user.keyboard("{Control>}a{/Control}{Backspace}acme/y");
    expect(tokenField()).toHaveValue("tok");
    expect(field).toHaveFocus();
    expect(field).toHaveValue("acme/y");
    await user.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", "acme/y", "tok", ""));
  }, 20_000);

  it("a remote's refusal that arrives after a path is typed opens no token step, then or when the path is left", async () => {
    const { refuse } = pending(vi.mocked(remoteBranches));
    mount();
    const field = screen.getByLabelText("Repository");
    await fillRepo("acme/private");
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
    await fillRepo(PATH);
    await refuse(refused("REMOTE_REFUSED", "no"));
    // The path keeps its plain Add: the refusal was of the remote typed before it.
    expect(tokenField()).toBeNull();
    expect(screen.queryByRole("button", { name: /Add with token/ })).toBeNull();
    expect(addButton()).toBeEnabled();
    // The path is replaced by a remote: the late refusal asks for no token and moves no focus.
    await fillRepo("acme/other");
    expect(tokenField()).toBeNull();
    expect(screen.getByText(TOKEN_OFFER)).toBeTruthy();
    expect(field).toHaveFocus();
    // Nor is it kept for the remote it was of.
    await fillRepo("acme/private");
    expect(tokenField()).toBeNull();
  });

  it("hides a token field the person asked for while the value is a path, and sends its token with neither call", async () => {
    vi.mocked(remoteBranches).mockResolvedValue(LOCAL);
    vi.mocked(addCodeRepo).mockResolvedValueOnce({ ...added(), repo: "local/0123456789/widgets" });
    mount();
    const field = screen.getByLabelText("Repository");
    await fillRepo("acme/private");
    fireEvent.click(screen.getByText(TOKEN_OFFER));
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: "github_pat_x" } });
    // The press put the focus in the token field: the person goes back to the Repository
    // field to type the path.
    act(() => field.focus());
    await fillRepo(PATH);
    expect(tokenField()).toBeNull();
    expect(screen.queryByText(TOKEN_OFFER)).toBeNull();
    // The remote again: the field is back with what was typed, and takes no focus.
    await fillRepo("acme/private");
    expect(tokenField()).toHaveValue("github_pat_x");
    expect(field).toHaveFocus();
    // The path: the token goes with neither call.
    await fillRepo(PATH);
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", PATH, "", ""));
    await screen.findByRole("list", { name: "Branches" });
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({ repo: PATH, branch: "main", access_token: "" });
  });

  it("searches a long branch list of a path as its branches, and a remote's as the remote", async () => {
    vi.mocked(remoteBranches).mockResolvedValue({ ...LOCAL, total: 300, matched: 300, truncated: true });
    mount();
    await fillRepo(PATH);
    fireEvent.click(findBranches());
    fireEvent.change(await screen.findByLabelText("Search branches"), { target: { value: "release" } });
    expect(screen.getByRole("button", { name: "Search all branches" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Search the remote" })).toBeNull();
    // A remote on the same server gets a fresh search box once its own search text is typed.
    await fillRepo("acme/app");
    fireEvent.click(findBranches());
    fireEvent.change(await screen.findByLabelText("Search branches"), { target: { value: "release" } });
    expect(await screen.findByRole("button", { name: "Search the remote" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Search all branches" })).toBeNull();
  });
});

describe("Add repository — a name for the index's namespace", () => {
  const NAME_HINT =
    "Each branch's index gets the namespace code-<name>, or code-<name>-<branch> for a branch other than main or master, cut at 63 characters.";
  const NAME_RULE = "Lowercase letters, digits and single hyphens between them, at most 56 characters.";
  const nameField = () => screen.getByLabelText("Index name");
  const openAdvanced = () => fireEvent.click(screen.getByRole("button", { name: "Advanced" }));
  const typeName = (value: string) => fireEvent.change(nameField(), { target: { value } });
  const sentBody = (call = 0) => vi.mocked(addCodeRepo).mock.calls[call][1];

  beforeEach(() => {
    vi.mocked(addCodeRepo).mockReset();
    vi.mocked(remoteBranches).mockReset();
    vi.mocked(toast).mockClear();
  });
  afterEach(() => {
    cleanup();
    vi.mocked(isSingleUser).mockReturnValue(false);
  });

  it("sends no name while the field is empty", async () => {
    vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
    mount();
    await fillRepo();
    openAdvanced();
    expect(nameField()).toHaveValue("");
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(sentBody()).not.toHaveProperty("name");
    expect(toast).toHaveBeenCalledWith(
      "Added acme/app — 1 branch indexing within two minutes; you maintain them",
      "ok",
    );
  });

  it("sends a filled name, less the whitespace around it, for every branch chosen, and says the namespace it gave", async () => {
    vi.mocked(remoteBranches).mockResolvedValueOnce(REMOTE);
    vi.mocked(addCodeRepo).mockResolvedValueOnce({
      ...added(),
      namespace: "code-team-app",
      also: [{ branch: "26.8", namespace: "code-team-app-26-8", remote_head: "b" }],
    });
    mount();
    await fillRepo();
    fireEvent.click(findBranches());
    fireEvent.click(await screen.findByRole("button", { name: /26\.8/ }));
    openAdvanced();
    typeName("  team-app ");
    expect(nameField()).not.toBeInvalid();
    fireEvent.click(screen.getByRole("button", { name: "Add 2 branches" }));
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    // One name for the call: the server names each branch's namespace with it.
    expect(sentBody()).toMatchObject({ repo: "acme/app", branch: "master", branches: ["26.8"], name: "team-app" });
    expect(toast).toHaveBeenCalledWith(
      "Added acme/app as code-team-app — 2 branches indexing within two minutes; you maintain them",
      "ok",
    );
  });

  it("ties the hint to the field, and says what an empty field means for a remote", async () => {
    mount();
    await fillRepo();
    openAdvanced();
    expect(nameField()).toHaveAccessibleDescription(`${NAME_HINT} Empty means the repository's own name.`);
    expect(await axeViolations(screen.getByRole("dialog"))).toEqual([]);
  });

  it("ties the hint of every other control under Advanced to its control", async () => {
    mount();
    await fillRepo();
    openAdvanced();
    expect(screen.getByLabelText("Only these paths")).toHaveAccessibleDescription(
      "Comma-separated prefixes. Empty = the whole tree.",
    );
    expect(screen.getByLabelText("Skip these paths")).toHaveAccessibleDescription(
      "Globs, comma-separated. Vendored and generated code usually.",
    );
    expect(screen.getByLabelText("Skip generated files")).toHaveAccessibleDescription(
      /^Files that say so in their header .* Their sources stay indexed\.$/,
    );
    expect(screen.getByLabelText("Compiler tier")).toHaveAccessibleDescription(
      /^A parser indexes the repository's files; .* or build\.sbt\.$/,
    );
  });

  it.each([
    ["an upper-case letter", "Team"],
    ["an underscore", "team_app"],
    ["a hyphen at the start", "-team"],
    ["two hyphens together", "team--app"],
    ["two hyphens at the end", "team--"],
    ["57 characters", "a".repeat(57)],
    ["a hyphen at the end with no room for a next part", `${"a".repeat(55)}-`],
  ])("refuses %s before the call, under the field", async (_what, value) => {
    mount();
    await fillRepo();
    openAdvanced();
    typeName(value);
    expect(nameField()).toBeInvalid();
    // The rule is the field's own error, read after its hint.
    expect(nameField()).toHaveAccessibleDescription(`${NAME_HINT} Empty means the repository's own name. ${NAME_RULE}`);
    expect(addButton()).toBeDisabled();
    // The form's own guard: a submit event that reaches it sends nothing either.
    fireEvent.submit(nameField());
    await act(async () => {});
    expect(addCodeRepo).not.toHaveBeenCalled();
    expect(await axeViolations(screen.getByRole("dialog"))).toEqual([]);
  });

  // `team-` is on the way to `team-widgets`: the rule would be shown at every hyphen typed.
  it.each([
    ["a short part", "team-"],
    // 55 with the hyphen: one more character fits.
    ["54 characters", `${"a".repeat(54)}-`],
  ])("shows no rule while a hyphen after %s waits for its next part, and still holds the add", async (_what, value) => {
    vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
    mount();
    await fillRepo();
    openAdvanced();
    typeName(value);
    expect(nameField()).not.toBeInvalid();
    expect(screen.queryByText(NAME_RULE)).toBeNull();
    expect(nameField()).toHaveAccessibleDescription(`${NAME_HINT} Empty means the repository's own name.`);
    // The server refuses a name that ends in a hyphen: it is not sent.
    expect(addButton()).toBeDisabled();
    fireEvent.submit(nameField());
    await act(async () => {});
    expect(addCodeRepo).not.toHaveBeenCalled();
    typeName(`${value}w`);
    expect(addButton()).toBeEnabled();
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(sentBody()).toMatchObject({ name: `${value}w` });
  });

  // Left there, the waiting hyphen is all the form has: the rule says what holds the add.
  it.each([
    ["the field is left", () => fireEvent.blur(nameField())],
    ["Enter is pressed in it", () => fireEvent.keyDown(nameField(), { key: "Enter" })],
  ])("shows the rule for a waiting hyphen once %s, and hides it at the next change", async (_when, finish) => {
    mount();
    await fillRepo();
    openAdvanced();
    typeName("team-");
    expect(screen.queryByText(NAME_RULE)).toBeNull();
    finish();
    expect(nameField()).toBeInvalid();
    expect(nameField()).toHaveAccessibleDescription(`${NAME_HINT} Empty means the repository's own name. ${NAME_RULE}`);
    expect(addButton()).toBeDisabled();
    expect(await axeViolations(screen.getByRole("dialog"))).toEqual([]);
    // Typed on, the text can still become a name: the rule goes, the add stays held.
    typeName("team-wid-");
    expect(nameField()).not.toBeInvalid();
    expect(screen.queryByText(NAME_RULE)).toBeNull();
    expect(addButton()).toBeDisabled();
    expect(addCodeRepo).not.toHaveBeenCalled();
    // A name the server takes shows no rule, however the field is finished with.
    typeName("team-wid");
    finish();
    expect(nameField()).not.toBeInvalid();
    expect(screen.queryByText(NAME_RULE)).toBeNull();
    expect(addButton()).toBeEnabled();
  });

  // Typed, as a person does it: the key that shows a refused name its rule is also the one
  // that asks for the add.
  it("sends the form at Enter in the field when the name is one the server takes", async () => {
    // Leaving the Repository field asks the remote for its branches.
    vi.mocked(remoteBranches).mockResolvedValue(REMOTE);
    vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
    const user = userEvent.setup();
    mount();
    await fillRepo();
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    await user.type(nameField(), "team-wid{Enter}");
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(sentBody()).toMatchObject({ name: "team-wid" });
  });

  it("takes 56 characters, and a refused name that is corrected", async () => {
    vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
    mount();
    await fillRepo();
    openAdvanced();
    typeName("Team");
    expect(screen.getByText(NAME_RULE)).toBeTruthy();
    typeName("a".repeat(56));
    expect(screen.queryByText(NAME_RULE)).toBeNull();
    expect(nameField()).not.toBeInvalid();
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(sentBody()).toMatchObject({ name: "a".repeat(56) });
  });

  // Typed and clicked, as a person does it: the click on the toggle is what leaves the field.
  it("keeps Advanced open while its name is refused, and the click that leaves the field puts the rule on screen", async () => {
    // Leaving the Repository field asks the remote for its branches.
    vi.mocked(remoteBranches).mockResolvedValue(REMOTE);
    const user = userEvent.setup();
    mount();
    await fillRepo();
    const advanced = screen.getByRole("button", { name: "Advanced" });
    await user.click(advanced);
    await user.type(nameField(), "team-");
    expect(nameField()).toHaveFocus();
    expect(screen.queryByText(NAME_RULE)).toBeNull();
    await user.click(advanced);
    expect(advanced).toHaveAttribute("aria-expanded", "true");
    expect(nameField()).toBeInvalid();
    expect(screen.getByText(NAME_RULE)).toBeTruthy();
    // The hyphen taken back, the name stands and the section closes.
    await user.type(nameField(), "{Backspace}");
    expect(screen.queryByText(NAME_RULE)).toBeNull();
    await user.click(advanced);
    expect(advanced).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByLabelText("Index name")).toBeNull();
    // Closed, the section keeps what was typed.
    await user.click(advanced);
    expect(nameField()).toHaveValue("team");
  });

  it("a path takes a name as a remote does, and its hint names the folder", async () => {
    vi.mocked(isSingleUser).mockReturnValue(true);
    vi.mocked(addCodeRepo).mockResolvedValueOnce({
      ...added(),
      repo: "local/0123456789/widgets",
      namespace: "code-team-widgets",
      join_policy: "approval",
    });
    mount();
    await fillRepo(PATH);
    openAdvanced();
    expect(nameField()).toHaveAccessibleDescription(`${NAME_HINT} Empty means the name of the checkout's folder.`);
    typeName("team-widgets");
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(sentBody()).toMatchObject({ repo: PATH, branch: "", access_token: "", name: "team-widgets" });
    expect(toast).toHaveBeenCalledWith(
      "Added local/0123456789/widgets as code-team-widgets — 1 branch indexing within two minutes; you maintain them",
      "ok",
    );
  });

  it("says so when a server one release behind did not take the name", async () => {
    vi.mocked(addCodeRepo).mockResolvedValueOnce({ ...added(), namespace: "code-app", ignored_args: ["name"] });
    const { onAdded } = mount();
    await fillRepo();
    openAdvanced();
    typeName("team-app");
    fireEvent.click(addButton());
    await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
    expect(toast).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith(
      "Added acme/app as code-app — 1 branch indexing within two minutes; you maintain them. This server did not take the name team-app: it is one release behind.",
      "info",
      { durationMs: expect.any(Number) },
    );
  });

  it("leaves the toast as it is when no name was sent, whatever the answer says was ignored", async () => {
    vi.mocked(addCodeRepo).mockResolvedValueOnce({ ...added(), ignored_args: ["name"] });
    const { onAdded } = mount();
    await fillRepo();
    fireEvent.click(addButton());
    await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
    expect(toast).toHaveBeenCalledWith(
      "Added acme/app — 1 branch indexing within two minutes; you maintain them",
      "ok",
    );
  });

  // `REPO_EXISTS` carries both reasons; the lead-in is true of each, and the server's
  // sentence for a taken namespace ends with the way through.
  it.each([
    ["the branch is indexed", "acme/app @ master is already indexed here; join it instead"],
    [
      "the namespace is taken",
      "the namespace code-app that acme/app @ master would get is taken in this org; give the index another name",
    ],
  ])("a refusal because %s reads Not added, then the server's words", async (_why, message) => {
    vi.mocked(addCodeRepo).mockRejectedValueOnce(refused("REPO_EXISTS", message));
    const { onAdded } = mount();
    await fillRepo();
    fireEvent.click(addButton());
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe(`Not added: ${message}.`);
    expect(onAdded).not.toHaveBeenCalled();
    // No token step: the remote did not refuse.
    expect(tokenField()).toBeNull();
    expect(addButton()).toBeEnabled();
  });
});

describe("Add repository — a second name for a remote is confirmed", () => {
  const WORDS =
    "this remote is already indexed here under another name. 'acme/widgets' would be a repository of its own";
  const refusal = () => new ApiError({ status: 422, code: "CONFIRM_REQUIRED", message: WORDS });
  // A real click: it takes the focus from the Repository field, which asks for the branches.
  const press = () => userEvent.click(screen.getByRole("button", { name: /Add and start indexing/ }));
  const field = () => screen.getByLabelText("New name, to confirm");
  beforeEach(() => {
    vi.mocked(addCodeRepo).mockReset();
    vi.mocked(remoteBranches).mockReset().mockResolvedValue(REMOTE);
  });
  afterEach(cleanup);

  it("asks for the new name after the refusal, and the retry sends it", async () => {
    vi.mocked(addCodeRepo).mockRejectedValueOnce(refusal()).mockResolvedValueOnce(added());
    const { onAdded } = mount();
    await fillRepo("https://github.com/acme/widgets");
    expect(screen.queryByLabelText("New name, to confirm")).toBeNull();
    await press();
    expect((await screen.findByRole("alert")).textContent).toContain(WORDS);
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).not.toHaveProperty("confirm");
    // The refusal disables Add until a name is typed, so the field takes the focus from it.
    expect(field()).toHaveFocus();
    expect(screen.getByRole("button", { name: /Add and start indexing/ })).toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.change(field(), { target: { value: " acme/widgets " } });
    await press();
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(2));
    expect(vi.mocked(addCodeRepo).mock.calls[1][1]).toMatchObject({
      repo: "https://github.com/acme/widgets",
      confirm: "acme/widgets",
    });
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
  });

  it("shows the exact name the server asks for, host included", async () => {
    const name = "git.example.com/acme/widgets";
    vi.mocked(addCodeRepo).mockRejectedValueOnce(
      new ApiError({ status: 422, code: "CONFIRM_REQUIRED", message: WORDS, detail: { repo_name: name } }),
    );
    mount();
    await fillRepo("https://git.example.com/acme/widgets.git");
    await press();
    await screen.findByRole("alert");
    expect(field()).toHaveAccessibleDescription(expect.stringContaining(`type the name it gets: ${name}.`));
  });

  it("a name that is not the new one is refused again, and the step stays", async () => {
    vi.mocked(addCodeRepo).mockRejectedValue(refusal());
    mount();
    await fillRepo("acme/widgets");
    await press();
    await screen.findByRole("alert");
    fireEvent.change(field(), { target: { value: "acme/widget" } });
    await press();
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(2));
    expect((await screen.findByRole("alert")).textContent).toContain(WORDS);
    expect(field()).toHaveValue("acme/widget");
  });

  it("sends no confirmation for another repository than the one that was refused", async () => {
    vi.mocked(addCodeRepo).mockRejectedValueOnce(refusal()).mockRejectedValueOnce(refusal());
    mount();
    await fillRepo("acme/widgets");
    await press();
    await screen.findByRole("alert");
    fireEvent.change(field(), { target: { value: "acme/widgets" } });
    await fillRepo("acme/other");
    expect(screen.queryByLabelText("New name, to confirm")).toBeNull();
    await press();
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(2));
    expect(vi.mocked(addCodeRepo).mock.calls[1][1]).not.toHaveProperty("confirm");
    // Refused too, it asks for its own name: the text typed for the first is gone.
    await waitFor(() => expect(field()).toHaveValue(""));
  });
});

describe("Add repository — typed branch, cancel, search reset and focus races", () => {
  const repoField = () => screen.getByLabelText("Repository");
  const branchField = () => screen.getByLabelText("Branch");
  const tokenField = () => screen.queryByLabelText("Access token");
  const findBranches = () => screen.getByRole("button", { name: /Find branches|Refresh branches/ });
  const addButton = () =>
    screen.getByRole("button", { name: /Add and start indexing|Add with token|Add \d+ branches/ });
  const sentBody = (call = 0) => vi.mocked(addCodeRepo).mock.calls[call][1];
  const refused = (code: string, message: string) => new ApiError({ status: 422, code, message });
  const pending = <T,>(mock: { mockImplementationOnce: (fn: () => Promise<T>) => unknown }) => {
    let answer!: (value: T) => void;
    let reject!: (err: unknown) => void;
    mock.mockImplementationOnce(
      () =>
        new Promise<T>((res, rej) => {
          answer = res;
          reject = rej;
        }),
    );
    return {
      answer: (value: T) => act(async () => answer(value)),
      refuse: (err: unknown) => act(async () => reject(err)),
    };
  };

  beforeEach(() => {
    vi.mocked(addCodeRepo).mockReset();
    vi.mocked(remoteBranches).mockReset();
    vi.mocked(toast).mockClear();
    vi.mocked(toastError).mockClear();
  });
  afterEach(cleanup);

  it("keeps the Branch field mounted while focused and sends the typed branch", async () => {
    const lookup = pending(vi.mocked(remoteBranches));
    vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
    const user = userEvent.setup();
    mount();
    await user.type(repoField(), "acme/app");
    await user.click(branchField());
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
    await user.keyboard("feature/x");
    expect(branchField()).toHaveValue("feature/x");
    expect(branchField()).toHaveFocus();
    await lookup.answer(REMOTE);
    // Still focused: the field is not unmounted under the cursor.
    expect(branchField()).toHaveValue("feature/x");
    expect(branchField()).toHaveFocus();
    await user.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(sentBody()).toMatchObject({ repo: "acme/app", branch: "feature/x" });
  });

  it("selects the typed branch in the arriving list once Branch loses focus", async () => {
    const lookup = pending(vi.mocked(remoteBranches));
    vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
    const user = userEvent.setup();
    mount();
    await user.type(repoField(), "acme/app");
    await user.click(branchField());
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
    await user.keyboard("feature/x");
    await lookup.answer(REMOTE);
    // Moving focus off Branch applies the arrived list with the typed branch selected.
    await user.tab();
    expect(screen.getByRole("button", { name: /^feature\/x/ })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: /^master/ })).toHaveAttribute("aria-pressed", "false");
    await user.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(sentBody()).toMatchObject({ repo: "acme/app", branch: "feature/x" });
  });

  it("clears unmounted Branch text so Refresh and a later repository fall back to default_branch", async () => {
    vi.mocked(remoteBranches)
      .mockResolvedValueOnce(REMOTE)
      .mockResolvedValueOnce(REMOTE)
      .mockResolvedValueOnce({
        ...REMOTE,
        repo: "acme/other",
        default_branch: "main",
        branches: [
          { name: "main", sha: "m" },
          { name: "feature/x", sha: "d" },
        ],
        suggested: [],
        indexed: [],
      });
    const user = userEvent.setup();
    mount();
    await user.type(repoField(), "acme/app");
    await user.type(branchField(), "feature/x");
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
    await user.tab();
    expect(await screen.findByRole("button", { name: /^feature\/x/ })).toHaveAttribute("aria-pressed", "true");

    await user.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("button", { name: /^master/ })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: /^feature\/x/ })).toHaveAttribute("aria-pressed", "false");

    await user.clear(repoField());
    await user.type(repoField(), "acme/other");
    expect(branchField()).toHaveValue("");
    await user.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(3));
    expect(await screen.findByRole("button", { name: /^main/ })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: /^feature\/x/ })).toHaveAttribute("aria-pressed", "false");
  });

  function ReopenablePage({ onAdded }: { onAdded: () => void }) {
    const [open, setOpen] = useState(true);
    return (
      <>
        <button type="button" onClick={() => setOpen(true)}>
          Open add dialog
        </button>
        <AddRepositoryDialog open={open} org="dev" onOpenChange={setOpen} onAdded={onAdded} />
      </>
    );
  }

  const reopenDuringAdd = async (onAdded = vi.fn()) => {
    const first = pending(vi.mocked(addCodeRepo));
    render(<ReopenablePage onAdded={onAdded} />);
    await fillRepo("acme/app");
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Open add dialog" }));
    expect(await screen.findByLabelText("Repository")).toHaveValue("");
    return { first, onAdded };
  };

  it("resets busy on Cancel so a reopened dialog offers Add enabled", async () => {
    await reopenDuringAdd();
    await fillRepo("acme/other");
    expect(addButton()).toBeEnabled();
  });

  it("keeps the reopened dialog open with its value when an earlier add resolves", async () => {
    const { first, onAdded } = await reopenDuringAdd();
    await fillRepo("acme/other");
    await first.answer(added());
    expect(screen.queryByRole("dialog")).not.toBeNull();
    expect(repoField()).toHaveValue("acme/other");
    expect(addButton()).toBeEnabled();
    expect(onAdded).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^Added acme\/app/), "ok");
  });

  it("toasts a failed earlier add even after reopening with the same repository", async () => {
    const { first } = await reopenDuringAdd();
    await fillRepo("acme/app");
    await first.refuse(refused("REPO_EXISTS", "already exists"));
    expect(screen.queryByRole("dialog")).not.toBeNull();
    expect(repoField()).toHaveValue("acme/app");
    expect(addButton()).toBeEnabled();
    expect(toastError).toHaveBeenCalledWith("Couldn't add acme/app", expect.any(ApiError));
  });

  it("moves focus off Add when an arriving list selects nothing and disables Add", async () => {
    const lookup = pending(vi.mocked(remoteBranches));
    mount();
    await fillRepo("acme/app");
    act(() => addButton().focus());
    expect(addButton()).toHaveFocus();
    await lookup.answer({
      ...REMOTE,
      indexed: [{ branch: "master", namespace: "code-app-master" }],
      cap: 5,
    });
    expect(addButton()).toBeDisabled();
    expect(screen.getByRole("button", { name: /^26\.8/ })).toHaveFocus();
  });

  it("moves focus to Repository when a cap-0 list disables Add and no branch is selectable", async () => {
    const lookup = pending(vi.mocked(remoteBranches));
    mount();
    await fillRepo("acme/app");
    act(() => addButton().focus());
    expect(addButton()).toHaveFocus();
    await lookup.answer({
      ...REMOTE,
      indexed: [{ branch: "master", namespace: "code-app-master" }],
      cap: 0,
    });
    expect(addButton()).toBeDisabled();
    expect(repoField()).toHaveFocus();
  });

  it("clears branch search text when the Repository value changes", async () => {
    vi.mocked(remoteBranches)
      .mockResolvedValueOnce(LONG)
      .mockResolvedValueOnce({
        ...REMOTE,
        repo: "acme/short",
        branches: [{ name: "main", sha: "x" }],
        default_branch: "main",
        total: 1,
        matched: 1,
        truncated: false,
        query: "",
      });
    mount();
    await fillRepo("acme/long");
    fireEvent.click(findBranches());
    fireEvent.change(await screen.findByLabelText("Search branches"), { target: { value: "release-99" } });
    await fillRepo("acme/short");
    fireEvent.click(findBranches());
    expect(await screen.findByRole("button", { name: /^main/ })).toBeTruthy();
  });

  it("does not steal focus from an enabled Add when a stale anonymous lookup is refused", async () => {
    const lookup = pending(vi.mocked(remoteBranches));
    const user = userEvent.setup();
    mount();
    await user.type(repoField(), "acme/private");
    await user.tab();
    await waitFor(() => expect(remoteBranches).toHaveBeenCalledTimes(1));
    await user.click(screen.getByRole("button", { name: "It is private — add a token now" }));
    await user.type(screen.getByLabelText("Access token"), "github_pat_123");
    act(() => addButton().focus());
    await lookup.refuse(refused("REMOTE_REFUSED", "no"));
    expect(addButton()).toBeEnabled();
    expect(addButton()).toHaveFocus();
  });

  it("moves focus from the dialog to the token field when a lookup refusal arrives during Add", async () => {
    const lookup = pending(vi.mocked(remoteBranches));
    pending(vi.mocked(addCodeRepo));
    mount();
    await fillRepo("acme/private");
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    const dialog = screen.getByRole("dialog");
    act(() => dialog.focus());
    await lookup.refuse(refused("REMOTE_REFUSED", "no"));
    expect(tokenField()).toHaveFocus();
  });

  it("does not re-query a refused repository with no token when leaving Repository", async () => {
    vi.mocked(remoteBranches).mockRejectedValue(refused("REMOTE_REFUSED", "no"));
    mount();
    await fillRepo("acme/private");
    fireEvent.keyDown(repoField(), { key: "Enter" });
    await screen.findByLabelText("Access token");
    expect(remoteBranches).toHaveBeenCalledTimes(1);
    fireEvent.blur(repoField());
    expect(remoteBranches).toHaveBeenCalledTimes(1);
  });
});

describe("Add branch — what the branch takes from its entry", () => {
  const entry = (over: Partial<CodeRepoSummary> = {}): CodeRepoSummary => ({
    org: "dev",
    namespace: "code-app",
    repo: "acme/app",
    branch: "master",
    git_head: "abc",
    clone_head: "abc",
    fast_tier_lag: 0,
    scip_lag: 0,
    scip_py_lag: 0,
    indexed_at: "",
    last_refresh_at: "",
    counts: {},
    provider: "github",
    source: "registry",
    join_policy: "open",
    classification: "standard",
    my_status: "member",
    my_role: "admin",
    ...over,
  });
  const described = (rows: CodeRepoSummary[]) => {
    render(<AddBranchDialog group={buildCodeFacet(rows[0].repo, rows)} onOpenChange={vi.fn()} onAdded={vi.fn()} />);
    return screen.getByRole("dialog");
  };
  const START = "Same repository, another branch, its own index.";
  const TOKEN = "its path rules and its access token, if it stores one; you maintain it.";
  afterEach(cleanup);

  it("an open entry added by its remote: the open rule, the path rules and a token it may store", () => {
    expect(described([entry()])).toHaveAccessibleDescription(
      `${START} It takes this entry's join rule (open), ${TOKEN}`,
    );
  });

  it("a restricted entry: the restriction and approval, whatever rule its row shows short of closed", () => {
    const words = `${START} It is restricted, as this entry is, and takes its join rule (approval), ${TOKEN}`;
    expect(described([entry({ classification: "restricted", join_policy: "approval" })])).toHaveAccessibleDescription(
      words,
    );
    cleanup();
    // The server registers no restricted branch open.
    expect(described([entry({ classification: "restricted", join_policy: "open" })])).toHaveAccessibleDescription(
      words,
    );
  });

  it("an entry added by path: approval, and no token", () => {
    expect(
      described([
        entry({
          repo: "local/0123456789/widgets",
          namespace: "code-widgets",
          provider: "git",
          join_policy: "approval",
        }),
      ]),
    ).toHaveAccessibleDescription(
      `${START} It takes this entry's join rule (approval) and its path rules, and is read from the same checkout with no token; you maintain it.`,
    );
  });

  it("an operator's entry that is named as a path entry is not one: its token clause stays", () => {
    expect(
      described([entry({ repo: "local/0123456789/widgets", source: "config", join_policy: "approval" })]),
    ).toHaveAccessibleDescription(`${START} It takes this entry's join rule (approval), ${TOKEN}`);
  });

  it("a closed entry gives a closed branch, restricted or not", () => {
    expect(described([entry({ join_policy: "closed" })])).toHaveAccessibleDescription(
      `${START} It takes this entry's join rule (closed), ${TOKEN}`,
    );
    cleanup();
    expect(described([entry({ join_policy: "closed", classification: "restricted" })])).toHaveAccessibleDescription(
      `${START} It is restricted, as this entry is, and takes its join rule (closed), ${TOKEN}`,
    );
  });

  it("reads the entry the branch is added from, not the repository's other branches", () => {
    // The caller maintains the restricted branch alone: the add is made from it.
    const open = entry({ my_role: "viewer" });
    const restricted = entry({
      namespace: "code-app-26-8",
      branch: "26.8",
      classification: "restricted",
      join_policy: "approval",
    });
    expect(described([open, restricted])).toHaveAccessibleDescription(
      `${START} It is restricted, as this entry is, and takes its join rule (approval), ${TOKEN}`,
    );
  });
});

describe("Add branch — a card that holds more than one remote", () => {
  const row = (over: Partial<CodeRepoSummary>): CodeRepoSummary => ({
    org: "dev",
    namespace: "code-widgets",
    repo: "acme/widgets",
    repo_key: "github.com/acme/widgets",
    branch: "release",
    git_head: "abc",
    clone_head: "abc",
    fast_tier_lag: 0,
    scip_lag: 0,
    scip_py_lag: 0,
    indexed_at: "",
    last_refresh_at: "",
    counts: {},
    source: "registry",
    join_policy: "open",
    classification: "standard",
    my_status: "member",
    my_role: "admin",
    ...over,
  });
  const release = row({ namespace: "code-widgets-release" });
  const fork = row({
    namespace: "code-fork",
    branch: "main",
    repo_key: "github.com/fork/widgets",
    join_policy: "closed",
  });
  // The rows as the page reads them: a key its own read does not name never reaches the dialog.
  const show = async (listed: CodeRepoSummary[]) => {
    stubCodeFetch(() => listed);
    const { repos } = await codeRepos("dev");
    render(<AddBranchDialog group={buildCodeFacet("acme/widgets", repos)} onOpenChange={vi.fn()} onAdded={vi.fn()} />);
  };
  const type = (branch: string) => fireEvent.change(screen.getByLabelText("Branch"), { target: { value: branch } });
  const button = () => screen.getByRole("button", { name: "Add branch" });
  const choose = async (remote: string) => {
    await userEvent.click(screen.getByLabelText("Remote"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText(remote));
  };
  beforeEach(() => {
    vi.mocked(addCodeBranch).mockReset().mockResolvedValue(added());
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("adds from the remote the maintainer chose, and from none before", async () => {
    // The fork's `main` is first on the card, so it was the source of every added branch.
    await show([release, fork]);
    type("dev");
    expect(button()).toBeDisabled();
    await choose("github.com/acme/widgets");
    expect(screen.getByRole("dialog")).toHaveAccessibleDescription(/join rule \(open\)/);
    fireEvent.click(button());
    await waitFor(() => expect(addCodeBranch).toHaveBeenCalledWith("dev", "code-widgets-release", "dev"));
  });

  it("looks for a duplicate among the chosen remote's branches alone", async () => {
    await show([release, fork]);
    await choose("github.com/acme/widgets");
    expect(screen.getByText("Already indexed: release")).toBeInTheDocument();
    type("main"); // the fork's, not this remote's
    expect(button()).toBeEnabled();
    type("release");
    expect(button()).toBeDisabled();
    await choose("github.com/fork/widgets");
    expect(screen.getByText("Already indexed: main")).toBeInTheDocument();
    expect(button()).toBeEnabled();
  });

  it("names the one remote the caller maintains when the card holds another too", async () => {
    await show([row({ namespace: "code-widgets-release", my_role: "viewer" }), fork]);
    expect(screen.getByLabelText("Remote")).toHaveTextContent("github.com/fork/widgets");
    type("dev");
    fireEvent.click(button());
    await waitFor(() => expect(addCodeBranch).toHaveBeenCalledWith("dev", "code-fork", "dev"));
  });

  it("asks nothing on a card of one remote, and blocks no branch for a row the caller may not read", async () => {
    // That row's remote is unknown here and may be a fork's: the server compares it.
    await show([release, row({ namespace: "code-fork-dev", branch: "dev", repo_key: "", my_role: "" })]);
    expect(screen.queryByLabelText("Remote")).toBeNull();
    expect(screen.getByText("Already indexed: release")).toBeInTheDocument();
    type("release");
    expect(button()).toBeDisabled();
    type("dev");
    fireEvent.click(button());
    await waitFor(() => expect(addCodeBranch).toHaveBeenCalledWith("dev", "code-widgets-release", "dev"));
  });
});

describe("Add repository — the compiler tier", () => {
  beforeEach(() => {
    vi.mocked(addCodeRepo).mockReset();
    // Leaving the Repository field asks the remote for its branches.
    vi.mocked(remoteBranches).mockReset().mockResolvedValue(REMOTE);
  });
  afterEach(cleanup);

  it("offers the JVM tier in the compiler tier select and sends jvm", async () => {
    vi.mocked(addCodeRepo).mockResolvedValueOnce(added());
    const { onAdded } = mount();
    await fillRepo();
    fireEvent.click(screen.getByRole("button", { name: "Advanced" }));
    // Click UI's Select opens its options in a popover dialog, the last one open.
    await userEvent.click(screen.getByLabelText("Compiler tier"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText("Java / Kotlin / Scala (scip-java)"));
    await screen.findByRole("list", { name: "Branches" });
    fireEvent.click(screen.getByRole("button", { name: /Add and start indexing/ }));
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({
      repo: "acme/app",
      branch: "master",
      scip_producer: "jvm",
    });
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
  });
});

describe("sandboxProblem", () => {
  it("is the severity of health's repo_jobs_unsandboxed, null without it", () => {
    const problem = (code: string, severity = "warn") => ({ code, severity, message: "", fix: "" });
    expect(sandboxProblem({ problems: [problem("repo_jobs_unsandboxed")] })).toBe("warn");
    expect(sandboxProblem({ problems: [problem("repo_jobs_unsandboxed", "error")] })).toBe("error");
    expect(sandboxProblem({ problems: [problem("fake_llm")] })).toBeNull();
    expect(sandboxProblem({ problems: "not a list" })).toBeNull();
    expect(sandboxProblem(null)).toBeNull();
  });
});
