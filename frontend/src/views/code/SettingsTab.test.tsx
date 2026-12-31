import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { codeIndexStatus, type CodeRepoSettings, updateCodeRepo } from "../../api/code";
import { ApiError, MAY_HAVE_SAVED } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { SettingsTab } from "./SettingsTab";

// A branch's Settings tab: the repository's and the branch's settings, each with what it does
// and how a change takes effect, and the controls a maintainer can use.

vi.mock("../../api/code", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/code")>()),
  codeIndexStatus: vi.fn(),
  updateCodeRepo: vi.fn(),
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
  scip_excluded_producers: [],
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
    org_readable: "at_once",
    forge: "next_pass",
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
    vi.mocked(updateCodeRepo).mockResolvedValue({ refresh_pending: false, effective_within_s: 30 });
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

  it("names a compiler indexer the entry leaves out", async () => {
    answer({ ...SETTINGS, scip_producer: "go", scip_excluded_producers: ["python"] });
    show();
    await screen.findByRole("table", { name: "This branch settings" });
    expect(row("This branch settings", "Compiler indexers left out")).toHaveTextContent(/python/);
    expect(row("This branch settings", "Further compiler indexers")).toHaveTextContent(/None/);
  });

  it.each([
    [[], "Set only in an operator's entry"],
    [["python"], "Inherited from the index it was added from"],
  ])("never says to add the entry again for the indexers it leaves out: %j", async (excluded, said) => {
    answer({
      ...SETTINGS,
      scip_excluded_producers: excluded,
      applies: { ...SETTINGS.applies, scip_excluded_producers: "never" },
      at_default: excluded.length ? [] : ["scip_excluded_producers"],
    });
    show();
    await screen.findByRole("table", { name: "This branch settings" });
    const left = row("This branch settings", "Compiler indexers left out");
    expect(left).toHaveTextContent(said);
    expect(left).not.toHaveTextContent("adding it again");
    expect(left).not.toHaveTextContent("(default)");
  });

  it("leaves the excluded indexers out while a replica answers without them", async () => {
    const { scip_excluded_producers: _, ...before } = SETTINGS;
    answer(before);
    show();
    const branch = await screen.findByRole("table", { name: "This branch settings" });
    expect(within(branch).queryByText("Compiler indexers left out")).toBeNull();
    expect(row("This branch settings", "Further compiler indexers")).toHaveTextContent(/None/);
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

  const id = { org: "dev", namespace: "code-app" };
  const change = async (label: string) => {
    fireEvent.click(await screen.findByRole("button", { name: `Change ${label}` }));
    return within(await screen.findByRole("dialog"));
  };

  it("keeps operator configuration read-only and marks a restart", async () => {
    answer({ ...SETTINGS, source: "config", applies: { ...SETTINGS.applies, remote: "configuration" } });
    render(<SettingsTab id={id} canEdit orgAdmin />);
    expect(await screen.findByText(/Restart required/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("offers only applicable changes and reserves org-wide access for an org admin", async () => {
    answer({ ...SETTINGS, applies: { ...SETTINGS.applies, access_token_stored: "never", forge: "never" } });
    render(<SettingsTab id={id} canEdit />);
    expect(await screen.findByRole("button", { name: "Change Depends on" })).toBeInTheDocument();
    expect(screen.getAllByRole("button")).toHaveLength(1);
  });

  it("requires confirmation of the whole list, sends only dependencies and reads back the entry", async () => {
    const changed = vi.fn();
    render(<SettingsTab id={id} canEdit onChanged={changed} />);
    const editor = await change("Depends on");
    expect(editor.getByText(/Live · At once/)).toBeInTheDocument();
    fireEvent.change(editor.getByRole("textbox"), { target: { value: "code-new, code-new, code-lib" } });
    const save = editor.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    fireEvent.click(editor.getByRole("checkbox", { name: /Replace the entire list/ }));
    answer({ ...SETTINGS, depends_on: ["code-new", "code-lib"] });
    fireEvent.click(save);
    expect(await screen.findByText("code-new, code-lib")).toBeInTheDocument();
    expect(updateCodeRepo).toHaveBeenCalledWith(id, { depends_on: ["code-new", "code-lib"] });
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("can clear a list even when none of its dependencies are visible", async () => {
    answer({ ...SETTINGS, depends_on: [] });
    render(<SettingsTab id={id} canEdit />);
    const editor = await change("Depends on");
    const save = editor.getByRole("button", { name: "Save" });
    expect(editor.getByRole("textbox")).toHaveValue("");
    expect(editor.getByRole("textbox")).toHaveAccessibleDescription(/Leave the field empty to clear all dependencies/);
    expect(save).toBeDisabled();
    fireEvent.click(editor.getByRole("checkbox", { name: /Replace the entire list/ }));
    fireEvent.click(save);
    expect(updateCodeRepo).toHaveBeenCalledWith(id, { depends_on: [] });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("lets an org admin with a maintainer grant turn off org-wide reading", async () => {
    answer({ ...SETTINGS, org_readable: true, trunk: true });
    render(<SettingsTab id={id} canEdit orgAdmin />);
    const editor = await change("Readable by the whole org");
    expect(editor.getByRole("checkbox")).toHaveAccessibleDescription(
      /branches that inherit access.*Turning this off keeps.*grants and inherited access/,
    );
    fireEvent.click(editor.getByRole("checkbox"));
    fireEvent.click(editor.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(updateCodeRepo).toHaveBeenCalledWith(id, { org_readable: false });
  });

  it("can return an external index to its host default without offering local history", async () => {
    answer({ ...SETTINGS, indexer: "external", applies: { ...SETTINGS.applies, access_token_stored: "never" } });
    render(<SettingsTab id={id} canEdit />);
    const editor = await change("Pull requests read from");
    expect(editor.queryByRole("radio", { name: "Git history" })).toBeNull();
    fireEvent.click(editor.getByRole("radio", { name: "Chosen by the host" }));
    fireEvent.click(editor.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(updateCodeRepo).toHaveBeenCalledWith(id, { forge: "" });
  });

  it("offers Git history alone as an override for a nested remote", async () => {
    answer({ ...SETTINGS, remote: "https://git.example/group/subgroup/app.git", forge: "" });
    render(<SettingsTab id={id} canEdit />);
    const editor = await change("Pull requests read from");
    expect(editor.queryByRole("radio", { name: "Forgejo" })).toBeNull();
    fireEvent.click(editor.getByRole("radio", { name: "Git history" }));
    fireEvent.click(editor.getByRole("button", { name: "Cancel" }));
    expect(updateCodeRepo).not.toHaveBeenCalled();
  });

  it("reads again after the registry refresh when the first read still shows the old value", async () => {
    render(<SettingsTab id={id} canEdit orgAdmin />);
    const editor = await change("Readable by the whole org");
    vi.mocked(updateCodeRepo).mockResolvedValueOnce({ refresh_pending: true, effective_within_s: 0.2 });
    type Status = Awaited<ReturnType<typeof codeIndexStatus>>;
    let finish!: (status: Status) => void;
    const refreshed = new Promise<Status>((resolve) => {
      finish = resolve;
    });
    vi.mocked(codeIndexStatus)
      .mockResolvedValueOnce({ settings: SETTINGS } as Status)
      .mockReturnValueOnce(refreshed);
    fireEvent.click(editor.getByRole("checkbox"));
    fireEvent.click(editor.getByRole("button", { name: "Save" }));
    await screen.findByText(/Values may still show the previous entry/);
    const control = screen.getByRole("button", { name: "Change Readable by the whole org" });
    control.focus();
    await waitFor(() => expect(codeIndexStatus).toHaveBeenCalledTimes(3));
    expect(control).toHaveFocus();
    expect(control).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(control);
    expect(screen.queryByRole("dialog")).toBeNull();
    finish({ settings: { ...SETTINGS, org_readable: true } } as Status);
    await waitFor(() => expect(control).not.toHaveAttribute("aria-disabled"));
    expect(control).toHaveFocus();
    expect(row("This branch settings", "Readable by the whole org")).toHaveTextContent("Yes");
  });

  it("keeps old settings out of the editor while retrying a failed refresh", async () => {
    render(<SettingsTab id={id} canEdit orgAdmin />);
    const editor = await change("Readable by the whole org");
    type Status = Awaited<ReturnType<typeof codeIndexStatus>>;
    let finish!: (status: Status) => void;
    const retried = new Promise<Status>((resolve) => {
      finish = resolve;
    });
    vi.mocked(updateCodeRepo).mockResolvedValueOnce({ refresh_pending: true, effective_within_s: 0.1 });
    vi.mocked(codeIndexStatus)
      .mockResolvedValueOnce({ settings: SETTINGS } as Status)
      .mockRejectedValueOnce(new Error("read failed"))
      .mockReturnValueOnce(retried);
    fireEvent.click(editor.getByRole("checkbox"));
    fireEvent.click(editor.getByRole("button", { name: "Save" }));
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(codeIndexStatus).toHaveBeenCalledTimes(4));
    expect(screen.queryByRole("button", { name: "Change Depends on" })).toBeNull();
    finish({ settings: { ...SETTINGS, depends_on: ["code-other"] } } as Status);
    expect((await change("Depends on")).getByRole("textbox")).toHaveValue("code-other");
  });

  it("does not suggest repeating a token rotation after an unreadable success", async () => {
    vi.mocked(updateCodeRepo).mockRejectedValueOnce(
      new ApiError({ status: 200, code: "ANSWER_UNREADABLE", message: "sensitive detail" }),
    );
    render(<SettingsTab id={id} canEdit />);
    const editor = await change("Access token");
    fireEvent.change(editor.getByLabelText("New access token"), { target: { value: "replacement" } });
    fireEvent.click(editor.getByRole("button", { name: "Save" }));
    expect((await editor.findByRole("alert")).textContent).toBe(MAY_HAVE_SAVED);
  });

  it("clears a refused token, never shows the remote error and lets the maintainer retry", async () => {
    vi.mocked(updateCodeRepo).mockRejectedValueOnce(new Error("rejected entered-value"));
    render(<SettingsTab id={id} canEdit />);
    const editor = await change("Access token");
    const input = editor.getByLabelText("New access token");
    expect(input).toHaveValue("");
    expect(input).toHaveAccessibleDescription(/git\.example\/acme\/app\.git/);
    const save = editor.getByRole("button", { name: "Save" });
    fireEvent.change(input, { target: { value: "entered-value" } });
    fireEvent.click(save);
    expect(await editor.findByRole("alert")).not.toHaveTextContent("entered-value");
    expect(input).toHaveValue("");
    expect(save).toBeDisabled();
    fireEvent.change(input, { target: { value: "replacement" } });
    fireEvent.click(save);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(updateCodeRepo).toHaveBeenLastCalledWith(id, { access_token: "replacement" });
  });

  it("has no control that changes a setting for readers", async () => {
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
