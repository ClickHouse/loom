import { act } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeRepoSummary, DocumentRulesOut } from "../../api";
import { sharedCodeRepos } from "../../lib/sharedReads";
import { axeViolations, unlabeledControls } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { NamespaceAnchorSettings } from "./NamespaceAnchorSettings";

vi.mock("../../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(),
}));

const RULES: DocumentRulesOut = {
  namespace: "team",
  document_repo: "r-1",
  document_repo_name: "acme/api",
  document_repo_ref: "github.com/acme/api",
  document_auto_anchors: true,
  protected_prefixes: [],
  document_review: "off",
};

const repo = (over: Partial<CodeRepoSummary>) =>
  ({
    org: "acme",
    namespace: "code-acme-api",
    repo: "acme/api",
    repo_key: "github.com/acme/api",
    readable: true,
    ...over,
  }) as CodeRepoSummary;

// Click UI's Select items carry no option role; they are addressed by value.
const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);

describe("NamespaceAnchorSettings", () => {
  beforeEach(() => {
    vi.mocked(sharedCodeRepos).mockResolvedValue([
      repo({ documents: { enabled: true, paths: ["docs/**"], auto_anchor_exclude: ["docs/archive/**"] } as never }),
      repo({ namespace: "code-acme-api-dev" }),
      repo({ namespace: "code-acme-web", repo: "acme/web", repo_key: "github.com/acme/web" }),
    ]);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("shows the rules and the chosen repository's exclusions, every control named, with no axe violation", async () => {
    const save = vi.fn();
    const { container } = render(
      <NamespaceAnchorSettings org="acme" rules={RULES} locked={false} lockedReason={null} save={save} />,
    );
    expect(screen.getByRole("switch", { name: "Automatic anchors" })).toBeChecked();
    expect(await screen.findByText("docs/archive/**")).toBeInTheDocument();
    expect(unlabeledControls(container)).toEqual([]);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a rule that names the shared name shows the other remote's exclusions.
  it.each(["original first", "fork first"])("chooses the named id of a shared name, %s", async (order) => {
    const row = (namespace: string, repoId: string, repoKey: string, glob: string) =>
      repo({ namespace, repo_key: repoKey, documents: { repo_id: repoId, auto_anchor_exclude: [glob] } as never });
    const rows = [
      row("code-acme-api", "r-1", "github.com/acme/api", "original/**"),
      row("code-fork", "r-2", "github.com/me/api", "fork/**"),
    ];
    vi.mocked(sharedCodeRepos).mockResolvedValue(order === "fork first" ? [...rows].reverse() : rows);
    const rules = { ...RULES, document_repo_ref: "acme/api" };
    render(<NamespaceAnchorSettings org="acme" rules={rules} locked={false} lockedReason={null} save={vi.fn()} />);
    expect(await screen.findByText("original/**")).toBeInTheDocument();
    expect(screen.queryByText("fork/**")).toBeNull();
  });

  // Fails when another organization's index of the same repository lends its exclusions.
  it.each([
    ["own first", (own: CodeRepoSummary, other: CodeRepoSummary) => [own, other], true],
    ["other first", (own: CodeRepoSummary, other: CodeRepoSummary) => [other, own], true],
    ["own index removed", (_: CodeRepoSummary, other: CodeRepoSummary) => [other], false],
  ])("reads the repositories of its own organization, %s", async (_name, rows, listed) => {
    const documents = (glob: string) => ({ repo_id: "r-1", auto_anchor_exclude: [glob] }) as never;
    const own = repo({ documents: documents("own/**") });
    const other = repo({ org: "tools", namespace: "code-mine", documents: documents("other/**") });
    vi.mocked(sharedCodeRepos).mockResolvedValue(rows(own, other));
    const rules = listed ? RULES : { ...RULES, document_repo_name: "" };
    render(<NamespaceAnchorSettings org="acme" rules={rules} locked={false} lockedReason={null} save={vi.fn()} />);
    if (listed) expect(await screen.findByText("own/**")).toBeInTheDocument();
    else await act(async () => {}); // the list is read and shown
    expect(screen.queryByText("other/**")).toBeNull();
  });

  // Fails when a repository listed under another id than the rules' loses what the name found.
  it("finds one remote by name where no row has the named id", async () => {
    const documents = { repo_id: "mirror", auto_anchor_exclude: ["vendor/**"] } as never;
    vi.mocked(sharedCodeRepos).mockResolvedValue([repo({ documents })]);
    const rules = { ...RULES, document_repo_ref: "acme/api" };
    render(<NamespaceAnchorSettings org="acme" rules={rules} locked={false} lockedReason={null} save={vi.fn()} />);
    expect(await screen.findByText("vendor/**")).toBeInTheDocument();
  });

  it("saves the one field changed", async () => {
    const save = vi.fn(async () => ({}) as never);
    render(<NamespaceAnchorSettings org="acme" rules={RULES} locked={false} lockedReason={null} save={save} />);
    await screen.findByText("docs/archive/**");
    await userEvent.click(screen.getByRole("switch", { name: "Automatic anchors" }));
    expect(save).toHaveBeenLastCalledWith({ document_auto_anchors: false });
    await userEvent.click(screen.getByRole("button", { name: /Documents here describe repository/ }));
    await vi.waitFor(() => expect(item("github.com/acme/web")).not.toBeNull());
    // One entry per repository, not per branch.
    expect(document.querySelectorAll('[cui-select-item][data-value="github.com/acme/api"]')).toHaveLength(1);
    await userEvent.click(item("none") as HTMLElement);
    expect(save).toHaveBeenLastCalledWith({ document_repo: "" });
  });

  it("says a server that ignores the field did not apply it", async () => {
    const save = vi.fn(async () => ({ ignored_args: ["document_auto_anchors"] }) as never);
    render(<NamespaceAnchorSettings org="acme" rules={RULES} locked={false} lockedReason={null} save={save} />);
    await userEvent.click(screen.getByRole("switch", { name: "Automatic anchors" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Not applied by this server: Automatic anchors. Try again after the upgrade.",
    );
  });

  it("locks the fields with why for a caller who cannot manage the namespace, and shows nothing from a server without rules", () => {
    const reason = "Needs admin on team. An admin of it can grant that.";
    render(<NamespaceAnchorSettings org="acme" rules={RULES} locked lockedReason={reason} save={vi.fn()} />);
    expect(screen.getByRole("switch", { name: "Automatic anchors" })).toBeDisabled();
    expect(screen.getByText(reason)).toBeInTheDocument();
    cleanup();
    vi.mocked(sharedCodeRepos).mockClear();
    const { container } = render(
      <NamespaceAnchorSettings org="acme" rules={undefined} locked={false} lockedReason={null} save={vi.fn()} />,
    );
    expect(container).toBeEmptyDOMElement();
    expect(sharedCodeRepos).not.toHaveBeenCalled();
  });
});
