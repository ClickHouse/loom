import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { codeIndexStatus, type CodeRepoSettings } from "../../api/code";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import { SettingsTab } from "./SettingsTab";

// A branch's Settings tab: the repository's and the branch's settings, each with what it does
// and how a change takes effect, and no control that changes one.

vi.mock("../../api/code", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/code")>()),
  codeIndexStatus: vi.fn(),
}));

const SETTINGS: CodeRepoSettings = {
  source: "registry",
  remote: "https://git.example/acme/app.git",
  branch: "release",
  forge: "forgejo",
  depends_on: ["code-lib"],
  org_readable: false,
  trunk: false,
  scip_producer: "",
  scip_extra_producers: [],
  scip_ts_projects: [],
  path_prefixes: [""],
  exclude: ["vendor/"],
  exclude_generated: true,
  embed_exclude: [],
  include_contrib: false,
  include_contrib_paths: [],
  ignore_file: ".loomignore",
  embed_reuse_from: "",
  git_extra_branches: "",
  git_fetch_pr_heads: true,
  indexer: "local",
  access_token_stored: true,
  applies: {
    remote: "remove_add",
    exclude: "remove_add",
    depends_on: "at_once",
    forge: "next_pass",
    access_token_stored: "next_pass",
    access_token_stored: "next_pass",
  },
  at_default: ["path_prefixes", "ignore_file"],
};

const answer = (settings: CodeRepoSettings | null) =>
  vi.mocked(codeIndexStatus).mockResolvedValue({ settings } as Awaited<ReturnType<typeof codeIndexStatus>>);

const row = (table: string, name: string) =>
  within(screen.getByRole("table", { name: table }))
    .getByText(name, { selector: "span" })
    .closest("tr") as HTMLElement;

describe("a branch's settings", () => {
  beforeEach(() => {
    answer(SETTINGS);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  const show = () => render(<SettingsTab id={{ org: "dev", namespace: "code-app" }} />);

  it("shows each value, what it does and when a change applies", async () => {
    show();
    await screen.findByRole("table", { name: "Repository settings" });
    const excluded = row("Repository settings", "Excluded files");
    expect(excluded).toHaveTextContent("vendor/");
    expect(excluded).toHaveTextContent("Files matching these patterns are not indexed.");
    expect(excluded).toHaveTextContent("By removing it and adding it again");
    expect(row("Repository settings", "Indexed paths")).toHaveTextContent("Whole repository (default)");
    expect(row("Repository settings", "Access token")).toHaveTextContent(/Stored.*At the next fetch/);
    expect(row("This branch settings", "Depends on")).toHaveTextContent(/code-lib.*At once/);
    expect(row("This branch settings", "Pull requests read from")).toHaveTextContent(
      /Forgejo.*At the next indexing pass/,
    );
  });

  it("shows the entry's fetch preference without claiming a fetch took place", async () => {
    show();
    await screen.findByRole("table", { name: "Repository settings" });
    const heads = row("Repository settings", "Pull request heads");
    expect(heads).toHaveTextContent("Enabled for this entry");
    expect(heads).toHaveTextContent("The deployment must also allow fetching");
  });

  it("offers no local mirror settings for a shipped index", async () => {
    answer({
      ...SETTINGS,
      indexer: "external",
      applies: { ...SETTINGS.applies, git_extra_branches: "never", git_fetch_pr_heads: "never" },
      at_default: ["git_extra_branches", "git_fetch_pr_heads"],
    });
    show();
    await screen.findByRole("table", { name: "Repository settings" });
    for (const label of ["Extra mirrored branches", "Pull request heads"]) {
      const setting = row("Repository settings", label);
      expect(setting).toHaveTextContent(/No local mirror.*Not configurable here/);
      expect(setting).not.toHaveTextContent("(default)");
    }
  });

  it("says None for a list of namespaces and that only readable ones are listed", async () => {
    answer({ ...SETTINGS, depends_on: [] });
    show();
    await screen.findByRole("table", { name: "This branch settings" });
    expect(row("This branch settings", "Depends on")).toHaveTextContent(/Lists only those you can read\..*None/);
    expect(row("This branch settings", "Copies embeddings from")).toHaveTextContent(
      /Named only if you can read it\..*None/,
    );
  });

  it("has no control that changes a setting", async () => {
    const { container } = show();
    await screen.findByRole("table", { name: "Repository settings" });
    for (const role of ["button", "textbox", "checkbox", "switch", "combobox", "link"])
      expect(screen.queryByRole(role)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says so when the server answers no settings", async () => {
    answer(null);
    show();
    expect(await screen.findByText("No settings to show")).toBeInTheDocument();
  });

  it("offers a retry when the read fails", async () => {
    vi.mocked(codeIndexStatus).mockRejectedValue(new Error("boom"));
    show();
    expect(await screen.findByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});
