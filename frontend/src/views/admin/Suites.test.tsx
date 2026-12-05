import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { getSuite, listSuites, retireSuite, type SuiteDetail, type SuiteHead } from "../../api/suites";
import { ConfirmViewport } from "../../components/ConfirmDialog";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { readPlace, restorePlace } from "../../lib/place";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { Suites } from "./Suites";

// The Regression suites page: the list of a namespace's suites, one suite's cases at its
// address, Retire, and what the page says to a role below admin and on a server that does
// not serve suites.

vi.mock("../../api/suites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/suites")>()),
  listSuites: vi.fn(),
  getSuite: vi.fn(),
  retireSuite: vi.fn(),
}));

const HOME = "/admin/suites";
const NOT_SERVED = "Regression suites are not available on this deployment yet.";
// For FINANCE, whose row shows revision 3.
const RETIRE_WARNING =
  "This suite will cover no key. Its cases stay stored until the namespace is erased. Results recorded for revision 3 stop counting.";

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};

const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const FINANCE: SuiteHead = {
  suite: "finance",
  revision: 3,
  memory_keys: ["billing/refund-window"],
  memory_key_prefixes: ["billing/plans/"],
  case_counts: { expect: 2, must_not_state: 1 },
  written_by: "human:olga",
  written_at: "2026-03-04T10:00:00.000Z",
};

const LEGACY: SuiteHead = {
  suite: "legacy-pricing",
  revision: 5,
  memory_keys: [],
  memory_key_prefixes: [],
  case_counts: { decline: 1 },
  written_by: "process:eval-job",
  written_at: "2026-02-01T08:00:00.000Z",
};

const DETAIL: SuiteDetail = {
  found: true,
  revision: 3,
  memory_keys: ["billing/refund-window"],
  memory_key_prefixes: ["billing/plans/"],
  cases: [
    {
      case_id: "old-refund-window",
      kind: "must_not_state",
      prompt: "Is the refund window fourteen days?",
      expectation: "",
      withdrawn: "The refund window is fourteen days.",
      origin: [],
    },
    {
      case_id: "plan-secrets",
      kind: "decline",
      prompt: "What is the unreleased plan's price?",
      expectation: "",
      withdrawn: "",
      origin: [],
    },
    {
      case_id: "refund-window",
      kind: "expect",
      prompt: "How long does a customer have to ask for a refund?",
      expectation: "Thirty days from delivery.",
      withdrawn: "",
      origin: [{ namespace: "team", run_id: "run-41" }],
    },
  ],
  written_by: "human:olga",
  written_at: "2026-03-04T10:00:00.000Z",
};

const MISSING: SuiteDetail = {
  found: false,
  revision: 0,
  memory_keys: [],
  memory_key_prefixes: [],
  cases: [],
  written_by: "",
  written_at: null,
};

const absent = () => new ApiError({ status: 404, code: "NOT_FOUND", message: "no such operation" });

function at(address: string) {
  window.history.replaceState(null, "", address);
}

/** The signed-in person's role on the namespace the page reads. */
function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      authed: true,
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
      deniedNamespace: null,
      view: "admin:suites",
    });
  });
}

const table = () => screen.findByRole("table", { name: "Regression suites" });
const rowOf = async (name: string) => {
  const row = within(await table())
    .getByRole("button", { name })
    .closest("tr");
  if (!row) throw new Error(`no row for ${name}`);
  return row;
};

/** The page with the confirm dialog App mounts beside it. */
const page = () =>
  render(
    <>
      <Suites />
      <ConfirmViewport />
    </>,
  );

async function chooseRetire(user: ReturnType<typeof userEvent.setup>, suite: string) {
  await user.click(await screen.findByRole("button", { name: `Actions for ${suite}` }));
  await user.click(await screen.findByRole("menuitem", { name: "Retire…" }));
}

describe("Suites", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    seed("admin");
    vi.mocked(listSuites).mockResolvedValue({ suites: [FINANCE, LEGACY] });
    vi.mocked(getSuite).mockResolvedValue(DETAIL);
    vi.mocked(retireSuite).mockResolvedValue({ written: true, conflict: false, revision: 4 });
    at(HOME);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null });
  });

  // Fails if a suite with both selections empty draws as covering something, loses its
  // "Covers nothing" mark, or a covering suite is drawn without its keys, its prefixes,
  // its cases by kind or its revision.
  it("lists a retired suite as covering nothing", async () => {
    const { container } = page();
    const retired = await rowOf("legacy-pricing");
    expect(vi.mocked(listSuites)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listSuites).mock.calls[0][0]).toMatchObject({ org: "acme", namespace: "team" });
    expect(within(retired).getAllByText("Covers nothing")).toHaveLength(1);
    expect(within(retired).getByText("1 Should decline")).toBeInTheDocument();
    expect(within(retired).getByText("5")).toBeInTheDocument();

    const covering = await rowOf("finance");
    expect(within(covering).queryByText("Covers nothing")).toBeNull();
    expect(within(covering).getByText("billing/refund-window")).toBeInTheDocument();
    expect(within(covering).getByText("billing/plans/")).toBeInTheDocument();
    expect(within(covering).getByText("2 Expected answer · 1 Must not state")).toBeInTheDocument();
    expect(within(covering).getByText("3")).toBeInTheDocument();
    // The author is the server's value whole, in the badge that caps a long name.
    expect(within(covering).getByText("human:olga").closest(".agent-badge")).not.toBeNull();
    // The list holds no case: nothing reads one before a suite is opened.
    expect(vi.mocked(getSuite)).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the open suite is page state instead of the address (a reload would land on
  // the list and Back would leave the page), if a case's kind is drawn as its wire name,
  // or if a closed row shows the expected answer.
  it("a case row opens its expectation and the origin it was served", async () => {
    const user = userEvent.setup();
    const { container } = page();
    await user.click(within(await rowOf("finance")).getByRole("button", { name: "finance" }));
    expect(new URLSearchParams(window.location.search).get("suite")).toBe("finance");
    expect(await screen.findByRole("heading", { level: 1, name: "finance" })).toBeInTheDocument();
    expect(vi.mocked(getSuite).mock.calls[0][0]).toMatchObject({ org: "acme", namespace: "team" });
    expect(vi.mocked(getSuite).mock.calls[0][1]).toBe("finance");

    // The selection, then the cases by id with each kind in words.
    expect(within(screen.getByRole("list", { name: "Memory keys" })).getByText("billing/refund-window")).toBeVisible();
    expect(within(screen.getByRole("list", { name: "Key prefixes" })).getByText("billing/plans/")).toBeVisible();
    const cases = screen.getByRole("table", { name: "Cases" });
    const rows = within(cases).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(3);
    for (const [i, kind] of ["Must not state", "Should decline", "Expected answer"].entries())
      expect(within(rows[i]).getByText(kind)).toBeInTheDocument();
    expect(within(cases).queryByText(/expect|must_not_state/)).toBeNull();
    expect(screen.queryByText("Thirty days from delivery.")).toBeNull();
    expect(screen.queryByText("team / run-41")).toBeNull();

    const toggle = within(cases).getByRole("button", { name: "refund-window" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Thirty days from delivery.")).toBeVisible();
    // The origin is text: the run may be one this caller's page cannot open.
    const origin = screen.getByText("team / run-41");
    expect(origin.closest("a, button")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    await user.click(within(cases).getByRole("button", { name: "old-refund-window" }));
    expect(screen.getByText("The refund window is fourteen days.")).toBeVisible();

    // Back restores the list.
    expect(screen.getByRole("button", { name: "Back to Regression suites" })).toBeInTheDocument();
    window.history.back();
    expect(await table()).toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get("suite")).toBeNull();
  });

  // Fails if the entry a row is opened from remembers no focus for it: Back would put the
  // focus on the page heading, and a keyboard user would start again from the first row.
  it("Back puts the focus on the row that was opened", async () => {
    const user = userEvent.setup();
    page();
    await user.click(within(await rowOf("legacy-pricing")).getByRole("button", { name: "legacy-pricing" }));
    expect(await screen.findByRole("button", { name: "Back to Regression suites" })).toBeInTheDocument();
    window.history.back();
    const row = await rowOf("legacy-pricing");
    // What the shell does on Back: it restores the place the entry remembers.
    act(() => restorePlace(readPlace(window.history.state), false));
    await waitFor(() => expect(within(row).getByRole("button", { name: "legacy-pricing" })).toHaveFocus());
  });

  // Fails if an address that names no suite of the namespace draws an empty suite, an
  // error, or prints the address's text.
  it("shows one not-found state for a suite that is not there", async () => {
    vi.mocked(getSuite).mockResolvedValue(MISSING);
    at(`${HOME}?suite=no-such-suite`);
    const { container } = page();
    expect(await screen.findByText("No regression suite with this name in this namespace.")).toBeInTheDocument();
    expect(screen.queryByText(/no-such-suite/)).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    // A name the server refuses is the same state, not an error with a Retry.
    vi.mocked(getSuite).mockRejectedValue(
      new ApiError({ status: 422, code: "VALIDATION_FAILED", message: "suite: string does not match the pattern" }),
    );
    at(`${HOME}?suite=Not%20A%20Name`);
    page();
    expect(await screen.findByText("No regression suite with this name in this namespace.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText(/Not A Name/)).toBeNull();
  });

  // Fails if Retire publishes before the warning is confirmed, publishes on Cancel, sends
  // a key or a prefix, drops the suite's cases, or publishes on a revision other than the
  // one the row showed, or if the warning leaves out that the results recorded for that
  // revision stop counting.
  it("Retire asks first and publishes an empty selection", async () => {
    const user = userEvent.setup();
    page();
    await chooseRetire(user, "finance");
    const dialog = await screen.findByRole("dialog", { name: "Retire finance?" });
    expect(within(dialog).getByText(RETIRE_WARNING)).toBeInTheDocument();
    expect(vi.mocked(getSuite)).not.toHaveBeenCalled();
    expect(vi.mocked(retireSuite)).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(vi.mocked(retireSuite)).not.toHaveBeenCalled();

    vi.mocked(listSuites).mockResolvedValue({
      suites: [{ ...FINANCE, revision: 4, memory_keys: [], memory_key_prefixes: [] }, LEGACY],
    });
    await chooseRetire(user, "finance");
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Retire" }));
    await waitFor(() => expect(vi.mocked(retireSuite)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(getSuite).mock.calls[0][1]).toBe("finance");
    expect(vi.mocked(retireSuite).mock.calls[0]).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      "finance",
      3,
      DETAIL.cases,
    ]);
    // The list is read again, and the suite now covers nothing.
    await waitFor(() => expect(vi.mocked(listSuites)).toHaveBeenCalledTimes(2));
    await waitFor(async () => expect(within(await rowOf("finance")).getByText("Covers nothing")).toBeInTheDocument());
    expect(screen.queryByText(/changed since/)).toBeNull();
  });

  // Fails if a suite that covers nothing still offers Retire as a working action.
  it("says why a retired suite cannot be retired again", async () => {
    const user = userEvent.setup();
    page();
    await chooseRetire(user, "legacy-pricing");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("menuitem", { name: "Retire…" })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByText("This suite already covers nothing.")).toBeInTheDocument();
    expect(vi.mocked(retireSuite)).not.toHaveBeenCalled();
  });

  // Fails if a publish the server refused as stale is reported as a retirement, or the
  // list keeps the revision it showed before.
  it("a conflict retires nothing and reads the suite again", async () => {
    vi.mocked(retireSuite).mockResolvedValue({ written: false, conflict: true, revision: 4 });
    const user = userEvent.setup();
    const { container } = page();
    await chooseRetire(user, "finance");
    vi.mocked(listSuites).mockResolvedValue({ suites: [{ ...FINANCE, revision: 4 }, LEGACY] });
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Retire" }));

    expect(
      await screen.findByText("finance changed since this list was read, so it was not retired."),
    ).toBeInTheDocument();
    await waitFor(() => expect(vi.mocked(listSuites)).toHaveBeenCalledTimes(2));
    const row = await rowOf("finance");
    await waitFor(() => expect(within(row).getByText("4")).toBeInTheDocument());
    expect(within(row).queryByText("Covers nothing")).toBeNull();
    expect(within(row).getByText("billing/refund-window")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a writer or a viewer who opens the address triggers a refused request, sees
  // rows, or sees an error in place of the role the page needs.
  it("a role below admin sees the reason and sends nothing", async () => {
    for (const role of ["writer", "viewer"] as const) {
      seed(role);
      const { container } = page();
      expect(await screen.findByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
      expect(screen.getByRole("heading", { level: 1, name: "Regression suites" })).toBeInTheDocument();
      expect(screen.queryByRole("table")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(await axeViolations(container)).toEqual([]);
      cleanup();

      at(`${HOME}?suite=finance`);
      page();
      expect(await screen.findByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
      cleanup();
      at(HOME);
    }
    expect(vi.mocked(listSuites)).not.toHaveBeenCalled();
    expect(vi.mocked(getSuite)).not.toHaveBeenCalled();
    expect(vi.mocked(retireSuite)).not.toHaveBeenCalled();
  });

  // Fails if a server of the build before this one, which serves no suite operation, draws
  // the error state, a Retry, or the empty state with its link.
  it("says suites are not available when the server lacks the op", async () => {
    vi.mocked(listSuites).mockRejectedValue(absent());
    const { container } = page();
    expect(await screen.findByText(NOT_SERVED)).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Regression suites" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByText("No regression suites")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    vi.mocked(getSuite).mockRejectedValue(absent());
    at(`${HOME}?suite=finance`);
    page();
    expect(await screen.findByText(NOT_SERVED)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText("No regression suite with this name in this namespace.")).toBeNull();
  });

  // Fails if a replica that does not serve the publish draws an error toast for Retire in
  // place of the one line.
  it("says suites are not available when the publish is not served", async () => {
    vi.mocked(retireSuite).mockRejectedValue(absent());
    const user = userEvent.setup();
    page();
    await chooseRetire(user, "finance");
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Retire" }));
    expect(await screen.findByText(NOT_SERVED)).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  // Fails if a list that could not be read draws as an empty one, or an empty namespace
  // names an operation or a setting in place of the guide.
  it("tells a failed read from a namespace with no suite", async () => {
    vi.mocked(listSuites).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    const { container } = page();
    expect(await screen.findByText("Couldn't load regression suites")).toBeInTheDocument();
    expect(screen.queryByText("No regression suites")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    vi.mocked(listSuites).mockResolvedValue({ suites: [] });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No regression suites")).toBeInTheDocument();
    expect(screen.getByText(/A suite is published from a file\./)).toBeInTheDocument();
    const guide = screen.getByRole("link", { name: /Publish a suite from a file/ });
    expect(guide).toHaveAttribute(
      "href",
      expect.stringContaining("/features/regression-suites#maintain-a-suite-from-a-file"),
    );
    expect(container.textContent).not.toMatch(/knowledge\.suites|LOOM_/);
    expect(await axeViolations(container)).toEqual([]);
  });
});
