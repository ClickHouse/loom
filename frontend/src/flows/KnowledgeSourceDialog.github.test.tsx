/**
 * A GitHub add: the App's id, the installation's id and its private key, the repositories
 * and their ignore lists, and a dry run that answers a checklist. A refused line keeps Add
 * off, a private repository needs the person's statement before Add, the History fields
 * start at the kind's default, and the key is never shown.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { addKnowledgeSource } from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { DEFAULT_EVENT_FIELDS, EVENT_FIELDS } from "../lib/discussion";
import {
  sourceAddBody,
  type AccessRule,
  type KnowledgeSourceCheckLine,
  type KnowledgeSourceProbe,
  type SourceForm,
} from "../lib/knowledgeSources";
import { axeViolations, unlabeledControls } from "../test/axe";
import { AddSourceDialog } from "./KnowledgeSourceDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const NS = { org: "acme", namespace: "research" };
const SECRET = "c2VjcmV0LWtleS1ib2R5...ZXN0cw";
const KEY = "-----BEGIN PRIVATE KEY-----c2VjcmV0LWtleS1ib2R5...ZXN0cw-----END PRIVATE KEY-----";
const RULE: AccessRule = {
  reader_policy: "collection_wide",
  reason: "",
  stores_copy: true,
  later_matches: true,
  limits: [],
};
const PASSED: KnowledgeSourceCheckLine[] = [
  { name: "credential", outcome: "passed", detail: "The App key signs and installation 42 answers" },
  { name: "permissions", outcome: "passed", detail: "issues: read, metadata: read" },
  { name: "repositories", outcome: "passed", detail: "1 of 1 repository answers" },
  { name: "private_repositories", outcome: "passed", detail: "No repository is private" },
  { name: "issues", outcome: "passed", detail: "3 issues listed on the first page" },
  { name: "mode", outcome: "passed", detail: "Index: every issue is copied and kept current" },
];

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"], namespaces: ["*"], reads_org: true },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

function answer(dryRun: boolean, probe: Partial<KnowledgeSourceProbe> = {}) {
  return {
    name: "issues",
    kind: "github",
    namespace: NS.namespace,
    config: {},
    probe: {
      documents: 3,
      more: false,
      sample: ["#1 Login fails"],
      repositories: [{ repository: "acme/api", id: 1000, private: false, installed: true }],
      checks: PASSED,
      ...probe,
    },
    dry_run: dryRun,
    access_rule: RULE,
  };
}

function open(onAdded = vi.fn(), allowShared = true) {
  const view = render(
    <AddSourceDialog
      open
      onOpenChange={() => {}}
      {...NS}
      label="Research"
      noun="namespace"
      onAdded={onAdded}
      allowShared={allowShared}
    />,
  );
  return { ...view, onAdded };
}

function fill(repositories = "acme/api") {
  fireEvent.click(screen.getByRole("radio", { name: "GitHub issues" }));
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "issues" } });
  fireEvent.change(screen.getByRole("textbox", { name: /^App ID/ }), { target: { value: "12345" } });
  fireEvent.change(screen.getByRole("textbox", { name: "Installation ID" }), { target: { value: "42" } });
  fireEvent.change(screen.getByLabelText(/^App private key/), { target: { value: KEY } });
  fireEvent.change(screen.getByRole("textbox", { name: /^Repositories/ }), { target: { value: repositories } });
}

/** The body the last add sent, built as the dialog's call builds it. */
function lastBody(): Record<string, unknown> {
  const [scope, form, dryRun] = vi.mocked(addKnowledgeSource).mock.lastCall ?? [];
  return sourceAddBody(scope?.org ?? "", scope?.namespace ?? "", form as SourceForm, dryRun ?? true);
}

function checklist() {
  return screen.getByRole("list", { name: "Checks" });
}

describe("a GitHub add", () => {
  it("passes a read-only installation's six lines, then adds it with the kind's author tags", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => answer(dryRun));
    const { container, onAdded } = open();
    fill();
    expect(screen.getByLabelText(/^App private key/)).toHaveAttribute("type", "password");
    expect(screen.getByLabelText("Author tags")).toHaveTextContent("Kind default (on for issues)");
    expect(screen.getByText(/Kind default: on for issues\.$/)).toBeInTheDocument();
    expect(screen.queryByText(/no author tag/)).toBeNull();
    const add = screen.getByRole("button", { name: "Add source" });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const lines = within(await screen.findByRole("list", { name: "Checks" })).getAllByRole("listitem");
    expect(lines.map((l) => l.textContent?.split(".")[0])).toEqual([
      "Credential: Passed",
      "Permissions: Passed",
      "Repositories: Passed",
      "Private repositories: Passed",
      "Issues: Passed",
      "Mode: Passed",
    ]);
    expect(checklist().parentElement).toHaveAttribute("aria-live", "polite");
    // Each line's icon; its own drawing is nested in it.
    for (const line of lines) {
      const icons = line.querySelectorAll("svg:not(svg svg)");
      expect(icons).toHaveLength(1);
      expect(icons[0]).toHaveAttribute("aria-hidden", "true");
    }
    expect(lines[5]).toHaveTextContent("Index: every issue is copied and kept current");
    expect(add).toBeEnabled();
    const body = lastBody();
    expect(body.items).toEqual([{ type: "repository", owner: "acme", name: "api" }]);
    expect(JSON.parse(String(body.credential))).toEqual({
      app_id: "12345",
      installation_id: 42,
      private_key: "-----BEGIN PRIVATE KEY-----\nc2VjcmV0LWtleS1ib2R5...ZXN0cw\n-----END PRIVATE KEY-----\n",
    });
    fireEvent.click(add);
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("issues", undefined, true, true, ""));
    expect(lastBody().dry_run).toBe(false);
    expect(lastBody()).not.toHaveProperty("kind_options");
    expect(document.body.textContent ?? "").not.toContain(SECRET);
    expect(unlabeledControls(container)).toEqual([]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows a write permission's refused line and keeps Add off", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 400,
        code: "CREDENTIAL_REFUSED",
        message: "the installation must hold read-only access to issues and metadata, and nothing more: issues:write",
        detail: {
          reason: "permission_refused",
          permissions: ["issues:write"],
          checks: [
            PASSED[0],
            {
              name: "permissions",
              outcome: "refused",
              detail: "issues: write is refused: Loom reads with a read-only installation",
            },
          ],
        },
      }),
    );
    const { container } = open();
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const refused = await screen.findByText("Permissions: Refused.");
    expect(refused.closest("li")).toHaveTextContent("issues: write is refused");
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows a refused add's checklist in place of the passing check's", async () => {
    // The installation gained a write permission between the check and the add.
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => {
      if (dryRun) return answer(true);
      throw new ApiError({
        status: 400,
        code: "CREDENTIAL_REFUSED",
        message: "the installation must hold read-only access to issues and metadata, and nothing more: issues:write",
        detail: {
          reason: "permission_refused",
          permissions: ["issues:write"],
          checks: [
            PASSED[0],
            {
              name: "permissions",
              outcome: "refused",
              detail: "issues: write is refused: Loom reads with a read-only installation",
            },
          ],
        },
      });
    });
    const { container } = open();
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText("Permissions: Passed.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    expect(await screen.findByText("Permissions: Refused.")).toBeInTheDocument();
    expect(screen.getAllByRole("list", { name: "Checks" })).toHaveLength(1);
    expect(screen.queryByText("Permissions: Passed.")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("sends pulls on every repository once its switch is on, and shows the refused permission", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 400,
        code: "CREDENTIAL_REFUSED",
        message: "the installation does not read pull requests: pull_requests:read",
        detail: {
          reason: "permission_refused",
          permissions: ["pull_requests:read"],
          checks: [
            PASSED[0],
            {
              name: "permissions",
              outcome: "refused",
              detail: "pull_requests: read is missing: an item that sets pulls reads pull requests",
            },
          ],
        },
      }),
    );
    open();
    fill("acme/api\nacme/web");
    const pulls = screen.getByRole("switch", { name: "Pull requests" });
    expect(pulls).not.toBeChecked();
    expect(pulls).toHaveAccessibleDescription(/needs the Pull requests: read permission/);
    fireEvent.click(pulls);
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const refused = await screen.findByText("Permissions: Refused.");
    expect(refused.closest("li")).toHaveTextContent("pull_requests: read is missing");
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expect(lastBody().items).toEqual([
      { type: "repository", owner: "acme", name: "api", pulls: true },
      { type: "repository", owner: "acme", name: "web", pulls: true },
    ]);
  });

  it("asks for the statement a private repository needs before Add", async () => {
    const attention: KnowledgeSourceCheckLine = {
      name: "private_repositories",
      outcome: "attention",
      detail: "acme/secret is private: a person states the namespace's readers are their audience",
    };
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      answer(dryRun, {
        repositories: [
          { repository: "acme/api", id: 1000, private: false, installed: true },
          { repository: "acme/secret", id: 1001, private: true, installed: true },
        ],
        checks: [...PASSED.slice(0, 3), attention, ...PASSED.slice(4)],
      }),
    );
    const { container, onAdded } = open();
    fill("acme/api\nhttps://github.com/acme/secret");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText("Private repositories: Needs attention.")).toBeInTheDocument();
    const statement = screen.getByRole("checkbox", {
      name: "I confirm this namespace's readers are the intended audience of these private repositories: acme/secret",
    });
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    fireEvent.click(statement);
    expect(add).toBeEnabled();
    fireEvent.click(statement);
    expect(add).toBeDisabled();
    fireEvent.click(statement);
    expect(await axeViolations(container)).toEqual([]);
    fireEvent.click(add);
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(lastBody().kind_options).toEqual({ private_repositories_attested: true });
    expect(lastBody().items).toEqual([
      { type: "repository", owner: "acme", name: "api" },
      { type: "repository", owner: "acme", name: "secret" },
    ]);
  });

  it("clears the statement when the repositories change", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      answer(dryRun, {
        repositories: [{ repository: "acme/secret", id: 1001, private: true, installed: true }],
        checks: [
          ...PASSED.slice(0, 3),
          { name: "private_repositories", outcome: "attention", detail: "acme/secret is private" },
        ],
      }),
    );
    open();
    fill("acme/secret");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /private repositories: acme\/secret/ }));
    fireEvent.change(screen.getByRole("textbox", { name: /^Repositories/ }), {
      target: { value: "acme/secret\nacme/web" },
    });
    expect(screen.queryByRole("checkbox", { name: /private repositories/ })).toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: /^Repositories/ }), { target: { value: "acme/secret" } });
    expect(screen.getByRole("checkbox", { name: /private repositories: acme\/secret/ })).not.toBeChecked();
  });

  it("reads the key from a file and keeps the ignore lists in a collapsed Filters part", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => answer(dryRun));
    const user = userEvent.setup();
    const { container } = open();
    fill();
    const pem = "-----BEGIN RSA PRIVATE KEY-----\nAAAA...BBBB\n-----END RSA PRIVATE KEY-----\n";
    await user.upload(screen.getByLabelText("Read the key from a file"), new File([pem], "acme.private-key.pem"));
    // The one-line field shows the key without its line breaks; the form keeps them.
    await waitFor(() => expect(screen.getByLabelText(/^App private key/)).toHaveValue(pem.replaceAll("\n", "")));
    const filters = screen.getByText("Filters").closest("details") as HTMLElement;
    expect(filters).not.toHaveAttribute("open");
    fireEvent.change(within(filters).getByLabelText("Issues with these labels"), { target: { value: "wontfix" } });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByRole("list", { name: "Checks" });
    expect(JSON.parse(String(lastBody().credential)).private_key).toBe(pem);
    expect(lastBody().items).toEqual([{ type: "repository", owner: "acme", name: "api", ignore_labels: ["wontfix"] }]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("is not offered to a caller who cannot add a shared credential", () => {
    open(vi.fn(), false);
    expect(screen.queryByRole("radio", { name: "GitHub issues" })).toBeNull();
    expect(screen.queryByLabelText(/^App private key/)).toBeNull();
  });
});

describe("the history fields of a GitHub add", () => {
  it("ticks the kind's default and sends the fields only once they change", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(new Error("stop"));
    const { container } = open();
    fill();
    const group = screen.getByRole("group", { name: "History fields" });
    const boxes = within(group).getAllByRole("checkbox");
    const defaults: readonly string[] = DEFAULT_EVENT_FIELDS.github;
    expect(boxes.map((b) => b.getAttribute("aria-checked"))).toEqual(
      EVENT_FIELDS.github.map((f) => String(defaults.includes(f))),
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(1));
    expect(lastBody().kind_options).toBeUndefined();
    fireEvent.click(within(group).getByRole("checkbox", { name: "Labels" }));
    fireEvent.click(within(group).getByRole("checkbox", { name: "Resolution" }));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(lastBody().kind_options).toEqual({ issue_event_fields: ["status", "assignee", "labels"] });
    expect(await axeViolations(container)).toEqual([]);
  });
});
