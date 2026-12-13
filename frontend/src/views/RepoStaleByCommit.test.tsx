import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type KnowledgeEntry, listKnowledge, type MyNamespaceEntry } from "../api";
import type { MarkOut } from "../api/knowledge";
import { confirmSections } from "../api/livingDocs";
import { COMMIT, FIRST, mark } from "../components/docs/fixtures";
import { ApiError } from "../lib/errors";
import { needsRole, resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, within } from "../test/rtl";
import { groupByCommit, RepoStaleByCommit } from "./RepoStaleByCommit";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listKnowledge: vi.fn(),
}));
vi.mock("../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/livingDocs")>()),
  confirmSections: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const moved = (over: Partial<MarkOut>) => mark({ trust: "code_moved", ...over });
const back = (over: Partial<MarkOut>) => mark({ trust: "back", demotes: false, ...over });
const OTHER = "aaaaaaaaaaaabbbbbbbbbbbbccccccccccccdddd";

const row = (namespace: string, title: string, marks: MarkOut[]): KnowledgeEntry =>
  ({ namespace, source_uri: `loom://${namespace}/${title}`, title, ingested_at: "", marks }) as KnowledgeEntry;

// Two documents moved by one commit, in a namespace the caller writes and in one they view.
const ROWS = [
  row("team", "Setup", [moved({ mark_id: "m-1", section: "Install" }), moved({ mark_id: "m-2", section: "Run" })]),
  row("ops", "Runbook", [moved({ mark_id: "m-3", section: "Deploy" })]),
  row("team", "Overview", [mark({ mark_id: "m-4", latest_commit: FIRST, latest_commit_author: "li" })]),
  row("team", "Glossary", [mark({ mark_id: "m-5", cause: "source", latest_commit: "" })]),
  // A document that also describes another repository: that one's marks are not this card's.
  row("team", "Platform", [moved({ mark_id: "m-6", section: "Gateway", repos: ["r-2"], latest_commit: OTHER })]),
];

const roles = (rows: [string, MyNamespaceEntry["role"]][]) =>
  useStore.setState({
    whoami: { authenticated: true, subject: "w", org: "acme", roles: ["WRITER"], namespaces: rows.map(([n]) => n) },
    myNamespaces: rows.map(([namespace, role]) => ({ namespace, role, visibility: "private" }) as MyNamespaceEntry),
  });

const ACTION = "Still accurate for every moved section of this commit";

describe("RepoStaleByCommit", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    useStore.setState({ identity: { org: "acme", namespace: "code-acme-api", agent: "loom-ui" } });
    roles([
      ["team", "writer"],
      ["ops", "viewer"],
    ]);
    vi.mocked(listKnowledge).mockResolvedValue({ rows: ROWS, next_cursor: null });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("lists the stale sections by commit, oldest mark first, the built-from marks last, with no axe violation", async () => {
    const { container } = render(<RepoStaleByCommit org="acme" namespace="code-acme-api" repoId="r-1" />);
    expect(await screen.findByText(`Commit ${COMMIT.slice(0, 12)}`)).toBeInTheDocument();
    expect(listKnowledge).toHaveBeenCalledWith(
      { org: "acme", namespace: "code-acme-api" },
      expect.objectContaining({ stale: true, repo: "r-1", order: "stale_since", limit: 50 }),
    );
    const groups = within(screen.getByRole("region", { name: "Possibly stale, by commit" }))
      .getAllByRole("listitem")
      .filter((li) => li.parentElement?.parentElement?.tagName === "SECTION");
    expect(groups.map((g) => g.querySelector("p")?.textContent?.split("by")[0].trim())).toEqual([
      `Commit ${COMMIT.slice(0, 12)}`,
      `Commit ${FIRST.slice(0, 12)}`,
      "Built from a source",
    ]);
    // Only a commit with moved sections offers the group confirm.
    expect(screen.getAllByRole("button", { name: ACTION })).toHaveLength(1);
    expect(screen.queryByText("Gateway")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("sends the group confirm only for the documents the caller writes, and names the others", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    render(<RepoStaleByCommit org="acme" namespace="code-acme-api" repoId="r-1" />);
    await userEvent.click(await screen.findByRole("button", { name: ACTION }));
    const dialog = await screen.findByRole("dialog", { name: ACTION });
    expect(within(dialog).getByText("Left out, needs writer: Runbook")).toBeInTheDocument();
    expect(within(dialog).queryByText("Deploy")).toBeNull();
    await userEvent.type(within(dialog).getByLabelText("Why it still holds (required)"), "Renames only");
    await userEvent.click(within(dialog).getByRole("button", { name: ACTION }));
    expect(confirmSections).toHaveBeenCalledTimes(1);
    expect(confirmSections).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, "loom://team/Setup", {
      confirm: [
        { section: "Install", seen_commit: COMMIT },
        { section: "Run", seen_commit: COMMIT },
      ],
      note: "Renames only",
    });
  });

  it("counts in Confirm all back to anchored text only the sections the caller may confirm", async () => {
    vi.mocked(listKnowledge).mockResolvedValue({
      rows: [
        row("team", "Setup", [back({ mark_id: "b-1", section: "Install" }), back({ mark_id: "b-2", section: "Run" })]),
        row("ops", "Runbook", [back({ mark_id: "b-3", section: "Deploy" })]),
      ],
      next_cursor: null,
    });
    render(<RepoStaleByCommit org="acme" namespace="code-acme-api" repoId="r-1" />);
    await userEvent.click(await screen.findByRole("button", { name: "Confirm all back to anchored text (2)" }));
    const dialog = await screen.findByRole("dialog", { name: "Confirm all back to anchored text (2)" });
    expect(within(dialog).getByText("Left out, needs writer: Runbook")).toBeInTheDocument();
  });

  it("keeps the group action in view with the role it needs when the caller writes none of its documents", async () => {
    roles([
      ["team", "viewer"],
      ["ops", "viewer"],
    ]);
    render(<RepoStaleByCommit org="acme" namespace="code-acme-api" repoId="r-1" />);
    const action = await screen.findByRole("button", { name: ACTION });
    expect(action).toHaveAttribute("aria-disabled", "true");
    expect(action).toHaveAccessibleDescription(needsRole("writer", "team"));
  });

  it("says a server that ignores the stale filter listed nothing", async () => {
    vi.mocked(listKnowledge).mockResolvedValue({ rows: ROWS, next_cursor: null, ignored_args: ["stale", "repo"] });
    render(<RepoStaleByCommit org="acme" namespace="code-acme-api" repoId="r-1" />);
    expect(await screen.findByText("This server does not support stale; nothing was listed.")).toBeInTheDocument();
    expect(screen.queryByText("Install")).toBeNull();
  });

  it("says a server that refuses the order listed nothing", async () => {
    vi.mocked(listKnowledge).mockRejectedValue(
      new ApiError({ status: 422, detail: { code: "VALIDATION_FAILED", errors: [{ loc: ["order"] }] } }),
    );
    render(<RepoStaleByCommit org="acme" namespace="code-acme-api" repoId="r-1" />);
    expect(await screen.findByText("This server does not support order; nothing was listed.")).toBeInTheDocument();
  });
});

describe("groupByCommit", () => {
  it("puts each code mark of the repository under its latest commit and every built-from mark in the last group", () => {
    const groups = groupByCommit("acme", "r-1", ROWS);
    expect(groups.map((g) => [g.commit, g.items.map((it) => it.mark.mark_id)])).toEqual([
      [COMMIT, ["m-1", "m-2", "m-3"]],
      [FIRST, ["m-4"]],
      ["", ["m-5"]],
    ]);
  });

  it("groups another repository's code marks only on that repository's card", () => {
    const groups = groupByCommit("acme", "r-2", ROWS);
    expect(groups.map((g) => [g.commit, g.items.map((it) => it.mark.mark_id)])).toEqual([
      [OTHER, ["m-6"]],
      ["", ["m-5"]],
    ]);
  });
});
