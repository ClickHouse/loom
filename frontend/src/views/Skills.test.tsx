import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, getSkill, listSkills, type SkillDetail, type SkillRow } from "../api";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { Skills } from "./Skills";

// The Skills page: the list of the skills the server holds, a skill's own page at its
// address, and what the page says on a server that does not serve skills.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listSkills: vi.fn(),
  getSkill: vi.fn(),
  checkSkill: vi.fn(),
}));

const BUILTINS: SkillRow[] = [
  { namespace: "", name: "loom", kind: "builtin", description: "What Loom can do for a task." },
  { namespace: "", name: "loom-code", kind: "builtin", description: "How indexed code works and who calls it." },
  { namespace: "", name: "loom-memory", kind: "builtin", description: "Saving and recalling facts." },
];

const DETAIL: SkillDetail = {
  found: true,
  namespace: "",
  name: "loom-code",
  kind: "builtin",
  description: "How indexed code works and who calls it.",
  notice: "Built into this Loom server, version 1.2.3. This is what the server serves.",
  content: [
    "---",
    "name: loom-code",
    "---",
    "# Code",
    "",
    "Read [the guide](https://example.test/guide) first.",
    "",
    "![diagram](https://example.test/d.png)",
    "",
    "- **Search** before you open a file.",
  ].join("\n"),
  files: [
    { path: "references/impact.md", bytes: 2048, sha256: "a".repeat(64), text: "" },
    { path: "references/search.md", bytes: 512, sha256: "b".repeat(64), text: "" },
  ],
};

const MISSING: SkillDetail = {
  found: false,
  namespace: "",
  name: "",
  kind: "",
  description: "",
  notice: "",
  content: "",
  files: [],
};

const absent = () => new ApiError({ status: 404, code: "NOT_FOUND", message: "no such operation" });

function at(address: string) {
  window.history.replaceState(null, "", address);
}

describe("Skills", () => {
  beforeEach(() => {
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] },
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      deniedNamespace: null,
      view: "skills",
    });
    vi.mocked(listSkills).mockImplementation(async (_id, opts = {}) => {
      const skills = BUILTINS.filter((r) => r.name.includes(opts.query ?? ""));
      return { skills, total: skills.length, next_cursor: "" };
    });
    vi.mocked(getSkill).mockImplementation(async (_id, _skill, opts = {}) =>
      opts.path
        ? { ...DETAIL, files: [{ path: opts.path, bytes: 9, sha256: "c".repeat(64), text: `text of ${opts.path}` }] }
        : DETAIL,
    );
    at("/skills");
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if the list asks for less than every kind, draws a row without its description or
  // its holder, sends the search or the filter anywhere but the read, or counts its rows
  // instead of printing the server's total.
  it("lists the built-in skills and filters them", async () => {
    vi.mocked(listSkills).mockResolvedValueOnce({ skills: BUILTINS, total: 7, next_cursor: "more" });
    const user = userEvent.setup();
    const { container } = render(<Skills />);

    const list = await screen.findByRole("list", { name: "Built into this server" });
    expect(vi.mocked(listSkills)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listSkills).mock.calls[0][0]).toMatchObject({ org: "dev", namespace: "ns" });
    expect(vi.mocked(listSkills).mock.calls[0][1]).toMatchObject({ kind: "all", query: "" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows.map((r) => within(r).getByRole("button").textContent)).toEqual(["loom", "loom-code", "loom-memory"]);
    expect(within(rows[1]).getByText("How indexed code works and who calls it.")).toBeInTheDocument();
    expect(within(rows[1]).getByText("Built into this server")).toBeInTheDocument();
    // The heading says what these are and links to the page on installing them.
    expect(screen.getByRole("heading", { name: "Built into this server" })).toBeInTheDocument();
    expect(screen.getByText(/the skills this server holds/)).toBeInTheDocument();
    const install = screen.getByRole("link", { name: /Install them without the plugin/ });
    expect(install).toHaveAttribute("href", expect.stringContaining("/features/integrations/standalone-skills"));
    // The link is a line of its own: inside the muted sentence, only its colour would tell
    // it from the text around it.
    expect(install.parentElement).toHaveTextContent(/^Install them without the plugin \(opens in a new tab\)$/);
    // The count is the server's total, not the number of rows drawn.
    const toolbar = screen.getByLabelText("Search and filters");
    expect(within(toolbar).getByText("first 3 of 7 skills")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);

    await user.click(screen.getByRole("checkbox", { name: "Built into this server" }));
    await waitFor(() => expect(vi.mocked(listSkills).mock.lastCall?.[1]).toMatchObject({ kind: "builtin", query: "" }));
    await waitFor(() => expect(within(toolbar).getByText("3 skills")).toBeInTheDocument());

    await user.type(screen.getByLabelText("Search skills"), "code");
    await waitFor(() =>
      expect(vi.mocked(listSkills).mock.lastCall?.[1]).toMatchObject({ kind: "builtin", query: "code" }),
    );
    await waitFor(() => expect(within(toolbar).getByText("1 skill")).toBeInTheDocument());
    expect(screen.getAllByRole("listitem")).toHaveLength(1);

    // Nothing matches: the row says so, with a way out, and no count is printed.
    await user.type(screen.getByLabelText("Search skills"), "x");
    expect(await screen.findByText(/No skills match/)).toBeInTheDocument();
    expect(within(toolbar).queryByText(/skills?$/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(vi.mocked(listSkills).mock.lastCall?.[1]).toMatchObject({ kind: "all", query: "" }));
    expect(await screen.findByRole("list", { name: "Built into this server" })).toBeInTheDocument();
  });

  // Fails if a namespace's skill, which has no page, draws with a control: it would open
  // the not-found state for a skill the list has just named.
  it("lists a namespace's skill with nothing to open", async () => {
    const team: SkillRow = {
      namespace: "ns",
      name: "deploy-notes",
      kind: "team",
      description: "How this team deploys.",
    };
    vi.mocked(listSkills).mockResolvedValueOnce({ skills: [team, ...BUILTINS], total: 4, next_cursor: "" });
    const { container } = render(<Skills />);

    const held = await screen.findByRole("list", { name: "Skills" });
    const row = within(held).getByRole("listitem");
    expect(within(row).getByText("ns")).toBeInTheDocument();
    expect(within(row).getByText("How this team deploys.")).toBeInTheDocument();
    expect(within(row).queryByRole("button")).toBeNull();
    await userEvent.click(within(row).getByText("deploy-notes"));
    expect(new URLSearchParams(window.location.search).get("skill")).toBeNull();
    expect(vi.mocked(getSkill)).not.toHaveBeenCalled();
    // A built-in still opens.
    const builtin = screen.getByRole("list", { name: "Built into this server" });
    expect(within(builtin).getAllByRole("button")).toHaveLength(BUILTINS.length);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a list that could not be read draws as an empty one, or prints a count.
  it("shows the error and no count when the list cannot be read", async () => {
    vi.mocked(listSkills).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    const { container } = render(<Skills />);
    expect(await screen.findByText("Couldn't load skills")).toBeInTheDocument();
    expect(screen.queryByText(/\d+ skills?/)).toBeNull();
    expect(screen.queryByText("No skills yet")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("list", { name: "Built into this server" })).toBeInTheDocument();
  });

  // Fails if the area under the toolbar is blank while a read is in flight after an answer
  // with no rows: nothing on the page would say a read is running.
  it("shows the loading state for a read in flight after an answer with no rows", async () => {
    const user = userEvent.setup();
    const { container } = render(<Skills />);
    await screen.findByRole("list", { name: "Built into this server" });
    await user.type(screen.getByLabelText("Search skills"), "zzz");
    expect(await screen.findByText(/No skills match/)).toBeInTheDocument();

    let answer: (rows: { skills: SkillRow[]; total: number; next_cursor: string }) => void = () => {};
    vi.mocked(listSkills).mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(await screen.findByRole("status", { name: "Loading skills" })).toBeInTheDocument();
    expect(screen.queryByText(/No skills match/)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    answer({ skills: BUILTINS, total: 3, next_cursor: "" });
    expect(await screen.findByRole("list", { name: "Built into this server" })).toBeInTheDocument();
    expect(screen.queryByRole("status", { name: "Loading skills" })).toBeNull();
  });

  // Fails if the open skill is page state instead of the address: a reload or a copied link
  // would land on the list, and Back would leave the page.
  it("opens a skill from its address", async () => {
    at("/skills?skill=builtin/loom-code");
    const { container } = render(<Skills />);
    expect(await screen.findByRole("heading", { level: 1, name: "loom-code" })).toBeInTheDocument();
    expect(vi.mocked(listSkills)).not.toHaveBeenCalled();
    expect(vi.mocked(getSkill).mock.calls[0][0]).toMatchObject({ org: "dev", namespace: "ns" });
    expect(vi.mocked(getSkill).mock.calls[0][1]).toEqual({ name: "loom-code", kind: "builtin" });
    expect(screen.getByText(/Built into this Loom server, version 1.2.3/)).toBeInTheDocument();
    expect(screen.getByText("How indexed code works and who calls it.")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    // From the list: a row opens the skill's page as a new entry, and Back returns to the list.
    at("/skills");
    render(<Skills />);
    await userEvent.click(await screen.findByRole("button", { name: "loom-memory" }));
    expect(new URLSearchParams(window.location.search).get("skill")).toBe("builtin/loom-memory");
    await waitFor(() =>
      expect(vi.mocked(getSkill).mock.lastCall?.[1]).toEqual({ name: "loom-memory", kind: "builtin" }),
    );
    expect(screen.getByRole("button", { name: "Back to Skills" })).toBeInTheDocument();
    window.history.back();
    expect(await screen.findByRole("list", { name: "Built into this server" })).toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get("skill")).toBeNull();
  });

  // Fails if a skill the server does not hold draws as an empty page, reads an address that
  // names no built-in, or prints the address's text.
  it("shows one not-found state for a skill that is not there", async () => {
    vi.mocked(getSkill).mockResolvedValue(MISSING);
    at("/skills?skill=builtin/no-such-skill");
    const { container } = render(<Skills />);
    expect(await screen.findByText("No skill with this name on this server.")).toBeInTheDocument();
    expect(screen.queryByText(/no-such-skill/)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    vi.mocked(getSkill).mockClear();
    at("/skills?skill=team-ns/deploy-notes");
    render(<Skills />);
    expect(await screen.findByText("No skill with this name on this server.")).toBeInTheDocument();
    expect(vi.mocked(getSkill)).not.toHaveBeenCalled();
    expect(screen.queryByText(/deploy-notes/)).toBeNull();
  });

  // Fails if the stored text is drawn rendered by default, or if the rendered view makes a
  // link or an image of what the skill's text names.
  it("shows the raw text first and renders without a link or an image", async () => {
    at("/skills?skill=builtin/loom-code");
    const { container } = render(<Skills />);
    const raw = await screen.findByTestId("skill-raw");
    expect(raw.textContent).toBe(DETAIL.content);
    expect(screen.queryByTestId("skill-rendered")).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Rendered" }));
    const rendered = screen.getByTestId("skill-rendered");
    expect(screen.queryByTestId("skill-raw")).toBeNull();
    expect(rendered.querySelector("a")).toBeNull();
    expect(rendered.querySelector("img")).toBeNull();
    // A link and an image show as they are written; emphasis is drawn.
    expect(within(rendered).getByText(/\[the guide\]\(https:\/\/example\.test\/guide\)/)).toBeInTheDocument();
    expect(within(rendered).getByText(/!\[diagram\]\(https:\/\/example\.test\/d\.png\)/)).toBeInTheDocument();
    expect(rendered.querySelector("strong")?.textContent).toBe("Search");
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the page reads every file's text with the skill, keeps two files open, or
  // shows one file's text under another's name.
  it("reads one file at a time", async () => {
    at("/skills?skill=builtin/loom-code");
    const user = userEvent.setup();
    const { container } = render(<Skills />);
    const files = await screen.findByRole("list", { name: "Files" });
    expect(screen.getByRole("tab", { name: "Files" })).toHaveAttribute("aria-selected", "true");
    const rows = within(files).getAllByRole("listitem");
    expect(rows.map((r) => r.textContent)).toEqual(["references/impact.md2.0 KB", "references/search.md512 B"]);
    expect(vi.mocked(getSkill)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getSkill).mock.calls[0][2]).not.toHaveProperty("path");

    await user.click(screen.getByRole("button", { name: "references/impact.md" }));
    expect(await screen.findByText("text of references/impact.md")).toBeInTheDocument();
    expect(vi.mocked(getSkill)).toHaveBeenCalledTimes(2);
    expect(vi.mocked(getSkill).mock.lastCall?.[2]).toMatchObject({ path: "references/impact.md" });

    await user.click(screen.getByRole("button", { name: "references/search.md" }));
    expect(await screen.findByText("text of references/search.md")).toBeInTheDocument();
    expect(screen.queryByText("text of references/impact.md")).toBeNull();
    expect(vi.mocked(getSkill)).toHaveBeenCalledTimes(3);
    expect(vi.mocked(getSkill).mock.lastCall?.[2]).toMatchObject({ path: "references/search.md" });
    const closed = screen.getByRole("button", { name: "references/impact.md" });
    expect(closed).toHaveAttribute("aria-expanded", "false");
    // Each file's toggle shows which way it is with a chevron, and is a full-height target
    // under a touch pointer.
    expect(closed.querySelector("svg")).not.toBeNull();
    expect(closed.className).toContain("pointer-coarse:min-h-11");
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if Retry on a file that could not be read leaves the old error on screen while
  // the new read runs: nothing would show that Retry did anything.
  it("shows a file's read in flight after Retry", async () => {
    at("/skills?skill=builtin/loom-code");
    const user = userEvent.setup();
    const { container } = render(<Skills />);
    await screen.findByRole("list", { name: "Files" });
    vi.mocked(getSkill).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    await user.click(screen.getByRole("button", { name: "references/impact.md" }));
    expect(await screen.findByText("Couldn't load this file")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);

    let answer: (detail: SkillDetail) => void = () => {};
    vi.mocked(getSkill).mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByText("Couldn't load this file")).toBeNull());
    expect(await screen.findByText("Loading file")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);

    answer({
      ...DETAIL,
      files: [{ path: "references/impact.md", bytes: 9, sha256: "c".repeat(64), text: "text of the retried read" }],
    });
    expect(await screen.findByText("text of the retried read")).toBeInTheDocument();
    expect(screen.queryByText("Loading file")).toBeNull();
  });

  // Fails if a server of the build before this one, which serves no skill operation, draws
  // an error with a Retry, an empty list, or a button that cannot work.
  it("says skills are not available when the server lacks the ops", async () => {
    vi.mocked(listSkills).mockRejectedValue(absent());
    const { container } = render(<Skills />);
    expect(await screen.findByText("Skills are not available on this deployment yet.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Skills" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Check a folder" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText("No skills yet")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    vi.mocked(getSkill).mockRejectedValue(absent());
    at("/skills?skill=builtin/loom-code");
    render(<Skills />);
    expect(await screen.findByText("Skills are not available on this deployment yet.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText("No skill with this name on this server.")).toBeNull();
  });
});
