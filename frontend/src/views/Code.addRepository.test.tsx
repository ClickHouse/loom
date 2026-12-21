/**
 * The Add-repository dialog keeps two questions apart: whether GitHub lets Loom FETCH the
 * source (a token only when GitHub refuses, or when the person says the repository is
 * private), and who may READ the index in Loom (open / restricted) — two different axes.
 * Under Advanced, its compiler tier select sends the producer `code.repo.add` takes.
 * The one user of a single-user server may name a checkout on the server's disk instead of
 * a remote: the form sends the path as typed, asks for no token and shows the server's
 * refusal; for anyone else a path stays a value the form does not take.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { AddRepositoryDialog, sandboxProblem } from "./Code";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    addCodeRepo: vi.fn(),
    remoteBranches: vi.fn(),
    isAuthDisabled: () => false,
    isSingleUser: vi.fn(() => false),
  };
});
vi.mock("../components/Toast", () => ({ toast: vi.fn() }));

import { addCodeRepo, isSingleUser, remoteBranches } from "../api";
import { toast } from "../components/Toast";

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

function mount() {
  const onAdded = vi.fn();
  render(<AddRepositoryDialog open org="dev" onOpenChange={() => {}} onAdded={onAdded} />);
  return { onAdded };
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
    expect(screen.getByLabelText("Access token")).toBeTruthy();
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
    const big = { ...REMOTE, total: 15898, matched: 15898, truncated: true };
    vi.mocked(remoteBranches)
      .mockResolvedValueOnce(big)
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
    const big = { ...REMOTE, total: 15898, matched: 15898, truncated: true };
    vi.mocked(remoteBranches)
      .mockResolvedValueOnce(big)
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
    // without a listing the single Branch field remains the way in
    expect(screen.getByLabelText("Branch")).toBeTruthy();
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
const findBranches = () => screen.getByRole("button", { name: /Find branches/ });
const addButton = () => screen.getByRole("button", { name: /Add and start indexing/ });

describe("Add repository — a checkout on a single-user server", () => {
  beforeEach(() => {
    vi.mocked(isSingleUser).mockReturnValue(true);
    vi.mocked(addCodeRepo).mockReset();
    vi.mocked(remoteBranches).mockReset();
  });
  afterEach(() => {
    cleanup();
    vi.mocked(isSingleUser).mockReturnValue(false);
  });

  it.each([[PATH], [`file://${PATH}`], [`FILE://${PATH}`]])(
    "takes %s: Find branches and Add are enabled, and the hint names the setting",
    async (value) => {
      mount();
      expect(screen.getByLabelText("Repository")).toHaveAccessibleDescription(
        "owner/name, an HTTPS/SSH Git URL, or the absolute path of a checkout on this machine under a directory LOOM_CODE_LOCAL_ROOTS lists",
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

  it("sends the path as typed, less the whitespace around it, and no token", async () => {
    vi.mocked(remoteBranches).mockResolvedValueOnce(LOCAL);
    vi.mocked(addCodeRepo).mockResolvedValueOnce({
      ...added(),
      repo: "local/0123456789/my-repo",
      remote: "/home/me/src/My Repo",
      provider: "git",
      branch: "main",
      join_policy: "approval",
    });
    const { onAdded } = mount();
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
  });

  it("offers no path to anyone else: the texts are a remote's and a path keeps both buttons disabled", async () => {
    vi.mocked(isSingleUser).mockReturnValue(false);
    mount();
    const field = screen.getByLabelText("Repository");
    expect(field).toHaveAccessibleDescription("owner/name, or paste an HTTPS/SSH Git URL");
    for (const value of [PATH, `file://${PATH}`]) {
      await fillRepo(value);
      expect(findBranches()).toBeDisabled();
      expect(addButton()).toBeDisabled();
      expect(screen.getByText("Fetching from Git")).toBeTruthy();
      expect(screen.getByText("It is private — add a token now")).toBeTruthy();
      expect(screen.getByText("The remote is asked first; nothing is written if it refuses.")).toBeTruthy();
      expect(screen.getByLabelText("Branch")).toHaveAccessibleDescription(
        "Or use Find branches to choose from what the remote shows.",
      );
      expect(screen.getByRole("radio", { name: "Open" })).toHaveAccessibleDescription(
        "Anyone in the org joins as a reader at once.",
      );
      // Neither leaving the field nor Enter in it asks the server about the value.
      fireEvent.blur(field);
      fireEvent.keyDown(field, { key: "Enter" });
    }
    expect(remoteBranches).not.toHaveBeenCalled();
  });

  it("says what is read, which branch an empty field means and who reads the index", async () => {
    mount();
    await fillRepo(PATH);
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
    // The server registers a path with approval, so Open does not promise an instant join.
    expect(screen.getByRole("radio", { name: "Open" })).toHaveAccessibleDescription(
      "A checkout on this machine is registered with approval: a maintainer approves each reader, and nobody joins at once.",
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
    expect(screen.queryByLabelText("Access token")).toBeNull();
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
    expect(screen.queryByLabelText("Access token")).toBeNull();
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
    expect(screen.queryByLabelText("Access token")).toBeNull();
  });

  it("closes the token step while the value is a path and brings it back for a remote", async () => {
    // By value: the token field takes the focus when it opens, and the Repository field
    // asks for the branches again as it loses it.
    vi.mocked(remoteBranches).mockImplementation(async (_org, repo) => {
      if (repo !== PATH) throw refused("REMOTE_REFUSED", "no");
      return LOCAL;
    });
    vi.mocked(addCodeRepo).mockResolvedValueOnce({ ...added(), repo: "local/0123456789/widgets" });
    mount();
    // A remote refuses: the token step opens, and Add waits for a token.
    await fillRepo("acme/private");
    expect(screen.getByText("Fetching from Git")).toBeTruthy();
    expect(screen.getByText("It is private — add a token now")).toBeTruthy();
    fireEvent.click(findBranches());
    await screen.findByLabelText("Access token");
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeDisabled();
    // A path: no token field, no offer of one, and the plain Add, enabled.
    await fillRepo(PATH);
    expect(screen.queryByLabelText("Access token")).toBeNull();
    expect(screen.queryByText("It is private — add a token now")).toBeNull();
    expect(screen.queryByText(/without a token/)).toBeNull();
    expect(screen.queryByRole("button", { name: /Add with token/ })).toBeNull();
    expect(addButton()).toBeEnabled();
    // The remote again: the step returns, and takes a token.
    await fillRepo("acme/private");
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: "github_pat_x" } });
    expect(screen.getByRole("button", { name: /Add with token/ })).toBeEnabled();
    // The token typed for the remote goes with neither call for the path.
    await fillRepo(PATH);
    fireEvent.click(findBranches());
    await waitFor(() => expect(remoteBranches).toHaveBeenLastCalledWith("dev", PATH, "", ""));
    await screen.findByRole("list", { name: "Branches" });
    fireEvent.click(addButton());
    await waitFor(() => expect(addCodeRepo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(addCodeRepo).mock.calls[0][1]).toMatchObject({ repo: PATH, branch: "main", access_token: "" });
  });

  it("searches a long branch list of a path as its branches, with no remote named", async () => {
    vi.mocked(remoteBranches).mockResolvedValueOnce({ ...LOCAL, total: 300, matched: 300, truncated: true });
    mount();
    await fillRepo(PATH);
    fireEvent.click(findBranches());
    fireEvent.change(await screen.findByLabelText("Search branches"), { target: { value: "release" } });
    expect(screen.getByRole("button", { name: "Search all branches" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Search the remote" })).toBeNull();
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
