import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// jsdom's input has no folder picking: the button works only where the browser has it.
vi.hoisted(() => {
  Object.defineProperty(HTMLInputElement.prototype, "webkitdirectory", {
    value: false,
    writable: true,
    configurable: true,
  });
});
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  checkSkill: vi.fn(),
}));
import { ApiError, checkSkill, type SkillCheckResponse } from "../../api";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { CheckFolder } from "./CheckFolder";

// Check a folder: what the browser sends of a picked folder, what stops it before anything
// is sent, and how the server's answer is drawn.

const ACCEPTED: SkillCheckResponse = {
  ok: true,
  refusals: [],
  findings: [],
  name: "deploy-notes",
  description: "How this team deploys.",
  content_sha256: "f".repeat(64),
  bytes: 120,
  file_count: 2,
  operations: [],
};

/** A file as the folder picker gives it: its bytes and its path from the picked folder. */
function picked(path: string, body: BlobPart = "text"): File {
  const file = new File([body], path.split("/").pop() as string);
  Object.defineProperty(file, "webkitRelativePath", { value: path });
  return file;
}

function pick(files: File[]) {
  fireEvent.change(screen.getByLabelText("Choose a folder to check"), { target: { files } });
}

describe("Check a folder", () => {
  beforeEach(() => {
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] },
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      deniedNamespace: null,
      myNamespaces: null,
      view: "skills",
    });
    vi.mocked(checkSkill).mockResolvedValue(ACCEPTED);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if a hidden file or folder is sent to the server, if the picked folder's own name
  // stays in the paths (the package's SKILL.md would not be at its root), or if what was
  // left out is not listed.
  it("leaves hidden paths out and says so", async () => {
    const { container } = render(<CheckFolder />);
    // The button opens the browser's folder picker.
    const opened = vi.spyOn(HTMLInputElement.prototype, "click").mockImplementation(() => {});
    const button = screen.getByRole("button", { name: "Check a folder" });
    expect(button).not.toHaveAttribute("aria-disabled");
    await userEvent.click(button);
    expect(opened).toHaveBeenCalledTimes(1);
    opened.mockRestore();
    pick([
      picked("deploy-notes/SKILL.md", "---\nname: deploy-notes\n---\n"),
      picked("deploy-notes/references/steps.md", "one"),
      picked("deploy-notes/.git/config"),
      picked("deploy-notes/.git/objects/ab/cd"),
      picked("deploy-notes/.DS_Store"),
      picked("deploy-notes/references/.cache/x.md"),
      picked("deploy-notes/__MACOSX/._SKILL.md"),
    ]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    expect(
      await within(dialog).findByRole("heading", { name: "This folder is a package Loom accepts" }),
    ).toBeInTheDocument();
    expect(vi.mocked(checkSkill)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(checkSkill).mock.calls[0][0]).toMatchObject({ org: "dev", namespace: "ns" });
    expect(vi.mocked(checkSkill).mock.calls[0][1]).toEqual([
      { path: "SKILL.md", text: "---\nname: deploy-notes\n---\n" },
      { path: "references/steps.md", text: "one" },
    ]);
    const leftOut = within(dialog).getByRole("list", { name: "Not sent" });
    expect(
      within(leftOut)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([".DS_Store", ".git/", "__MACOSX/", "references/.cache/"]);
    // What the folder declares, under the lists.
    expect(within(dialog).getByText("deploy-notes")).toBeInTheDocument();
    expect(within(dialog).getByText("How this team deploys.")).toBeInTheDocument();
    expect(within(dialog).getByText("f".repeat(64))).toBeInTheDocument();
    // The verdict is about the package rules: the page never calls a folder safe.
    expect(dialog.textContent).not.toMatch(/\bsafe\b/i);
    expect(await axeViolations(container)).toEqual([]);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a file that is not UTF-8 text is sent as mangled text or dropped silently: the
  // server would check a package that is not the folder.
  it("a file that is not text stops the check", async () => {
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md"), picked("deploy-notes/assets/logo.png", new Uint8Array([0xff, 0xfe, 0x00]))]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "assets/logo.png is not UTF-8 text. Nothing was sent.",
    );
    expect(vi.mocked(checkSkill)).not.toHaveBeenCalled();
    expect(within(dialog).queryByRole("heading", { name: /package Loom accepts/ })).toBeNull();
  });

  // Fails if a refusal is drawn among the findings (a refused folder would read as
  // accepted), if a name this build does not hold goes unmarked, or if the heading says
  // "accepts" while the server refuses.
  it("draws refusals, findings and operations apart", async () => {
    vi.mocked(checkSkill).mockResolvedValue({
      ...ACCEPTED,
      ok: false,
      refusals: [
        { code: "file_type", path: "run.sh", line: 0, message: "run.sh: a skill holds text files of known types." },
      ],
      findings: [
        { code: "names_secret", path: "SKILL.md", line: 12, message: "SKILL.md line 12 asks for a credential." },
      ],
      operations: [
        { name: "memory.search", kind: "op", known: true, path: "SKILL.md", line: 4 },
        { name: "memory.teleport", kind: "op", known: false, path: "SKILL.md", line: 9 },
      ],
    });
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md"), picked("deploy-notes/run.sh")]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    expect(
      await within(dialog).findByRole("heading", { name: "This folder is not a package Loom accepts" }),
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole("heading", { name: "This folder is a package Loom accepts" })).toBeNull();
    expect(within(dialog).getByRole("heading", { name: "Checks" })).toBeInTheDocument();

    const refused = within(dialog).getByRole("list", { name: "Refused" });
    expect(within(refused).getAllByRole("listitem")).toHaveLength(1);
    expect(refused).toHaveTextContent("run.sh: a skill holds text files of known types.");
    expect(refused).toHaveTextContent("file_type");
    const look = within(dialog).getByRole("list", { name: "Worth a look" });
    expect(within(look).getAllByRole("listitem")).toHaveLength(1);
    expect(look).toHaveTextContent("SKILL.md line 12 asks for a credential.");
    expect(look).not.toHaveTextContent("run.sh");

    const named = within(within(dialog).getByRole("list", { name: "Operations it names" })).getAllByRole("listitem");
    expect(named).toHaveLength(2);
    expect(named[0]).toHaveTextContent("memory.search");
    expect(named[0]).toHaveTextContent("SKILL.md:4");
    expect(named[0]).not.toHaveTextContent("not held by this server's build");
    expect(named[1]).toHaveTextContent("memory.teleport");
    expect(named[1]).toHaveTextContent("not held by this server's build");
    expect(dialog.textContent).not.toMatch(/\bsafe\b/i);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a check the server could not run draws as a report with nothing refused.
  it("a failed check shows the error, never an accepted folder", async () => {
    vi.mocked(checkSkill).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md")]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("The folder was not checked");
    expect(within(dialog).queryByRole("heading", { name: /package Loom accepts/ })).toBeNull();
    expect(within(dialog).queryByRole("list", { name: "Refused" })).toBeNull();
  });

  // Fails if an account with no role on the namespace can start a check the server refuses,
  // or if the button disappears instead of saying why.
  it("stays in view with its reason for an account without a role", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "bob", org: "dev", roles: [], namespaces: [] },
      myNamespaces: [],
    });
    render(<CheckFolder />);
    const button = screen.getByRole("button", { name: "Check a folder" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(/.+/);
    const opened = vi.spyOn(HTMLInputElement.prototype, "click");
    await userEvent.click(button);
    expect(opened).not.toHaveBeenCalled();
    opened.mockRestore();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });
});
