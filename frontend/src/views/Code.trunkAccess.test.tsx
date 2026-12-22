/**
 * A repository's access from its Settings: one call on the trunk reaches every branch that
 * takes its readers, a branch that keeps its own readers has its own controls and its own
 * typed confirmation, and a restricted branch takes its trunk's readers only through a
 * previewed confirm.
 */
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { CodeRepoSummary } from "../api";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { INHERIT_NEEDS_GRANT, WIDENING_CUT_SHORT } from "../lib/repositoryCard";
import { codeRepoFixture, stubCodeFetch } from "../test/codeRepos";
import { CodeView } from "./Code";

const confirmAction = vi.fn(async (_opts: { title: string; message: string }) => true);
vi.mock("../components/ConfirmDialog", () => ({
  confirmAction: (opts: { title: string; message: string }) => confirmAction(opts),
}));
const toast = vi.fn();
const toastError = vi.fn();
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: (...a: unknown[]) => toast(...a),
  toastError: (...a: unknown[]) => toastError(...a),
}));

const row = (branch: string, over: Partial<CodeRepoSummary> = {}): CodeRepoSummary => ({
  ...codeRepoFixture,
  branch,
  namespace: branch === "main" ? "code-app" : `code-app-${branch.replace(".", "-")}`,
  primary_namespace: "code-app",
  trunk_namespace: "code-app",
  my_role: "admin",
  classification: "standard",
  join_policy: "open",
  inheritance: branch === "main" ? "" : "inherits",
  inherits_trunk_access: branch === "main" ? null : true,
  ...over,
});

/** The trunk, one branch that takes its readers and one that keeps its own. */
const ROWS = [
  row("main"),
  row("2.1"),
  row("2.0", { inheritance: "off", inherits_trunk_access: false, inheritance_blocked_by: "field" }),
];

type Answer = (body: Record<string, unknown>) => { status: number; body: unknown };
let sent: Record<string, unknown>[] = [];

/** `code.repos` answers `rows`; `code.repo.set_access` answers `answer` for each body. */
function serve(rows: CodeRepoSummary[], answer: Answer) {
  stubCodeFetch(() => rows);
  const base = vi.mocked(fetch).getMockImplementation();
  vi.mocked(fetch).mockImplementation(async (input, init) => {
    if (String(input).endsWith("/v1/code.repo.set_access")) {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
      // Every request of the page names it; the assertions are about the change.
      delete body.consumer;
      sent.push(body);
      const out = answer(body);
      return new Response(JSON.stringify(out.body), {
        status: out.status,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (!base) throw new Error("no fetch stub");
    return base(input, init);
  });
}

const accessAnswer = (body: Record<string, unknown>, over: Record<string, unknown> = {}) => ({
  status: 200,
  body: {
    org: "dev",
    namespace: body.namespace,
    classification: body.classification ?? "standard",
    join_policy: body.join_policy ?? "open",
    previous_classification: "standard",
    previous_join_policy: "open",
    directory_updated: true,
    effective_within_s: 60,
    ...over,
  },
});

async function openAccess() {
  const user = userEvent.setup();
  render(<CodeView />);
  await user.click(await screen.findByRole("button", { name: /^acme\/app/, expanded: false }));
  await user.click(await screen.findByRole("button", { name: "Settings" }));
  return { user, panel: screen.getByRole("region", { name: "Access to acme/app" }) };
}

async function choose(user: ReturnType<typeof userEvent.setup>, scope: HTMLElement, label: string, item: string) {
  await user.click(within(scope).getAllByRole("button", { name: label })[0]);
  await user.click(await screen.findByText(item));
}

beforeEach(() => {
  invalidateShared();
  sent = [];
  useStore.setState({ authed: true, identity: { org: "dev", namespace: "default", agent: "loom-ui" }, view: "code" });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  confirmAction.mockClear();
  toast.mockClear();
  toastError.mockClear();
});

it("changes the trunk in one call, which reaches every branch that takes its readers", async () => {
  serve(ROWS, (body) => accessAnswer(body, { applied_to: ["code-app-2-1"], left_unchanged: ["code-app-2-0"] }));
  const { user, panel } = await openAccess();
  expect(panel).toHaveTextContent("Applies to the trunk and every branch that takes its readers.");
  await choose(user, panel, "Join policy", "approval — a maintainer approves");
  await user.click(within(panel).getAllByRole("button", { name: "Save access" })[0]);
  await waitFor(() => expect(toast).toHaveBeenCalled());
  expect(sent).toEqual([
    { org: "dev", namespace: "code-app", classification: "standard", join_policy: "approval", confirm: "" },
  ]);
  expect(toast.mock.calls[0][0]).toBe(
    "acme/app: standard, approval — the trunk and the 1 branch that takes its readers; every process follows within a minute",
  );
});

it("a branch whose trunk is not listed changes on its own namespace, and its toast names the branch", async () => {
  // A restricted trunk with a closed rule is hidden from a caller who holds no grant there.
  serve([row("2.1"), row("2.0", { inheritance: "off", inherits_trunk_access: false })], (body) => accessAnswer(body));
  const { user, panel } = await openAccess();
  expect(panel).not.toHaveTextContent("Applies to the trunk and every branch that takes its readers.");
  const own = screen.getByRole("group", { name: "Access to 2.1" });
  await choose(user, own, "Join policy", "approval — a maintainer approves");
  await user.click(within(own).getByRole("button", { name: "Save access" }));
  await waitFor(() => expect(toast).toHaveBeenCalled());
  expect(sent).toEqual([
    { org: "dev", namespace: "code-app-2-1", classification: "standard", join_policy: "approval", confirm: "" },
  ]);
  expect(toast.mock.calls[0][0]).toBe("acme/app @ 2.1: standard, approval; every process follows within a minute");
});

it("opening a restricted trunk names the branches that keep their own readers and asks for the trunk's namespace", async () => {
  const restricted = ROWS.map((r) => ({
    ...r,
    classification: "restricted" as const,
    join_policy: "approval" as const,
  }));
  serve(restricted, (body) => accessAnswer(body, { applied_to: ["code-app-2-1"], left_unchanged: ["code-app-2-0"] }));
  const prompt = vi.spyOn(window, "prompt").mockReturnValue("code-app");
  const { user, panel } = await openAccess();
  await choose(user, panel, "Access", "standard — org readers may join");
  await user.click(within(panel).getByRole("button", { name: "Open acme/app" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(prompt.mock.calls[0][0]).toContain("These branches keep their own readers and stay as they are: 2.0.");
  expect(prompt.mock.calls[0][0]).toContain("Type the namespace (code-app) to confirm.");
  expect(sent[0]).toMatchObject({ namespace: "code-app", classification: "standard", confirm: "code-app" });
});

it("opening a trunk that the server cuts short says a branch it had not reached is listed apart", async () => {
  const restricted = ROWS.map((r) => ({
    ...r,
    classification: "restricted" as const,
    join_policy: "approval" as const,
  }));
  serve(restricted, () => ({
    status: 503,
    body: { detail: { code: "GRANT_BUSY", message: "the access of 'code-app' changed while this call ran" } },
  }));
  vi.spyOn(window, "prompt").mockReturnValue("code-app");
  const { user, panel } = await openAccess();
  await choose(user, panel, "Access", "standard — org readers may join");
  await user.click(within(panel).getByRole("button", { name: "Open acme/app" }));
  await waitFor(() => expect(toastError).toHaveBeenCalled());
  expect(toastError.mock.calls[0][0]).toBe("Couldn't change access on code-app");
  expect(toast).toHaveBeenCalledWith(WIDENING_CUT_SHORT, "info");
  expect(sent).toHaveLength(1);
});

it("a narrowing the server cuts short adds nothing: sent again, it finishes", async () => {
  serve(ROWS, () => ({ status: 503, body: { detail: { code: "GRANT_BUSY", message: "busy" } } }));
  const { user, panel } = await openAccess();
  await choose(user, panel, "Join policy", "approval — a maintainer approves");
  await user.click(within(panel).getAllByRole("button", { name: "Save access" })[0]);
  await waitFor(() => expect(toastError).toHaveBeenCalled());
  expect(sent).toHaveLength(1);
  expect(toast).not.toHaveBeenCalledWith(WIDENING_CUT_SHORT, "info");
});

it("a branch that keeps its own readers opens on its own namespace, typed, and the trunk's does not match", async () => {
  const rows = [
    row("main", { classification: "restricted", join_policy: "approval" as const }),
    row("2.1", { classification: "restricted", join_policy: "approval" as const }),
    row("2.0", {
      classification: "restricted",
      join_policy: "approval" as const,
      inheritance: "off",
      inherits_trunk_access: false,
      inheritance_blocked_by: "field",
    }),
  ];
  serve(rows, (body) => accessAnswer(body));
  const prompt = vi.spyOn(window, "prompt").mockReturnValue("code-app");
  const { user } = await openAccess();
  const own = screen.getByRole("group", { name: "Access to 2.0" });
  await choose(user, own, "Access", "standard — org readers may join");
  await user.click(within(own).getByRole("button", { name: "Open 2.0" }));
  await waitFor(() => expect(toast).toHaveBeenCalledWith("Not opened — the namespace did not match", "error"));
  expect(prompt.mock.calls[0][0]).toContain("Type the namespace (code-app-2-0) to confirm.");
  expect(sent).toEqual([]);

  prompt.mockReturnValue("code-app-2-0");
  await user.click(within(own).getByRole("button", { name: "Open 2.0" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toMatchObject({ namespace: "code-app-2-0", classification: "standard", confirm: "code-app-2-0" });
});

it("a restricted branch takes its trunk's readers after a previewed confirm, previewed again when they changed", async () => {
  const rows = [
    row("main", { classification: "restricted", join_policy: "approval" as const }),
    row("2.0", {
      classification: "restricted",
      join_policy: "approval" as const,
      inheritance: "off",
      inherits_trunk_access: false,
      inheritance_blocked_by: "field",
      may_turn_on_inheritance: true,
    }),
  ];
  let previews = 0;
  serve(rows, (body) => {
    if (body.dry_run) {
      previews += 1;
      return accessAnswer(body, {
        preview: { trunk: "code-app", direct_grant_holders: previews + 1, preview_sha256: `h${previews}` },
      });
    }
    if (body.preview_sha256 === "h1")
      return {
        status: 409,
        body: { detail: { code: "PRECONDITION_FAILED", message: "changed", reason: "preview_changed" } },
      };
    return accessAnswer(body, { inherits_trunk_access: true });
  });
  const { user } = await openAccess();
  await user.click(screen.getByRole("switch", { name: "Inherit trunk access: 2.0" }));
  await waitFor(() => expect(sent).toHaveLength(4));
  expect(sent.map(({ dry_run, preview_sha256 }) => [dry_run ?? false, preview_sha256 ?? ""])).toEqual([
    [true, ""],
    [false, "h1"],
    [true, ""],
    [false, "h2"],
  ]);
  for (const body of sent) expect(body).toMatchObject({ namespace: "code-app-2-0", inherits_trunk_access: true });
  expect(confirmAction.mock.calls.map(([o]) => o.message)).toEqual([
    "2 people and accounts with a direct grant on the trunk code-app would read 2.0.",
    "The trunk's readers changed since the last preview. 3 people and accounts with a direct grant on the trunk code-app would read 2.0.",
  ]);
  await waitFor(() =>
    expect(toast).toHaveBeenCalledWith("2.0 takes its trunk's readers; every process follows within a minute", "ok"),
  );
});

it("turning the switch off on a standard repository is one call with no preview", async () => {
  serve(ROWS, (body) => accessAnswer(body, { inherits_trunk_access: false }));
  const { user } = await openAccess();
  await user.click(screen.getByRole("switch", { name: "Inherit trunk access: 2.1" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toEqual({ org: "dev", namespace: "code-app-2-1", inherits_trunk_access: false });
  expect(confirmAction).not.toHaveBeenCalled();
});

it("a switch a grant would lift says so; one blocked by the branch's own access has only its reason line", async () => {
  const restricted = { classification: "restricted" as const, join_policy: "approval" as const };
  const off = { ...restricted, inheritance: "off" as const, inherits_trunk_access: false };
  serve(
    [
      row("main", restricted),
      row("2.2", { ...off, inheritance_blocked_by: "field", may_turn_on_inheritance: false }),
      row("2.1", { ...off, classification: "standard", inheritance_blocked_by: "classification" }),
      row("2.0", { ...off, join_policy: "closed" as const, inheritance_blocked_by: "join_policy" }),
    ],
    (body) => accessAnswer(body),
  );
  const { panel } = await openAccess();
  for (const branch of ["2.2", "2.1", "2.0"])
    expect(screen.getByRole("switch", { name: `Inherit trunk access: ${branch}` })).toBeDisabled();
  expect(within(panel).getAllByText(INHERIT_NEEDS_GRANT)).toHaveLength(1);
  expect(screen.getByRole("switch", { name: "Inherit trunk access: 2.2" })).toHaveAccessibleDescription(
    INHERIT_NEEDS_GRANT,
  );
  expect(panel).toHaveTextContent("2.1 · Keeps its own readers: classified differently");
  expect(panel).toHaveTextContent("2.0 · Keeps its own readers: stricter join rule");
});
