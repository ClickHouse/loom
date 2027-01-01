// The Contract section: its words, link pattern, terms, each data set's mode with the
// admin's choice, the deletion action, Qualify with its wait, and the Revision panel.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ContractView, RevisionView } from "../../api/catalog";
import type { KnowledgeSourceDetail } from "../../lib/knowledgeSources";
import { ApiError } from "../../lib/errors";
import { listTimeTitle } from "../../lib/format";
import { revisionRefusalLine, wordLine } from "../../lib/sourceContract";
import { axeViolations } from "../../test/axe";
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { CONTRACT_ABSENT, Contract, NATIVE_PROVEN } from "./Contract";
import { SLOW } from "./ContractParts";
import { APPROVABLE, NO_REVISION, NOT_HELD } from "./ContractRevision";

const api = vi.hoisted(() => ({
  inspectKnowledgeSource: vi.fn(),
  requestQualification: vi.fn(),
  updateKnowledgeSource: vi.fn(),
  assignSource: vi.fn(),
}));
vi.mock("../../api/knowledgeSources", () => api);
vi.mock("../../api/catalog", () => ({ readSourceCard: vi.fn(async () => null) }));
// The Worker profiles dialog, opened for the source: a stub that records a request to
// qualify another digest, as the dialog does once the server took it.
const OTHER = "c".repeat(64);
vi.mock("../WorkerProfilesDialog", () => ({
  WorkerProfilesDialog: ({ forSource }: { forSource: { onRequested: (digest: string) => void } }) => (
    <button type="button" onClick={() => forSource.onRequested(OTHER)}>
      Record a revision request
    </button>
  ),
}));

const SCOPE = { org: "acme", namespace: "docs" };
const ASSIGNED = "a".repeat(64);
const REVISION = "b".repeat(64);
const AT = "2026-12-01T09:30:00Z";
const LATER = "2026-12-02T09:30:00Z";
const FIXTURE_FAILED = "link_pattern:no_match (fixture issue-7.json)";

const rung = (name: string, days: number | null = null, ttl_s: number | null = null) => ({ name, days, ttl_s });

function contract(over: Partial<ContractView> = {}): ContractView {
  return {
    version: 2,
    engine: "worker",
    spec_digest: ASSIGNED,
    words: {
      listing: { declared: true, proven: true, proven_at: AT, reason: "" },
      list_changes: { declared: true, proven: false, proven_at: null, reason: "cursor_gap" },
      facets: { declared: true, proven: false, proven_at: null, reason: "" },
      search: { declared: false, proven: false, proven_at: null, reason: "" },
      revisions: { declared: false, proven: false, proven_at: null, reason: "" },
    },
    lag_bounds: { content_s: 900, permissions_s: 3600, discoverability_s: 3600, deletion_s: 86400 },
    terms: { storage: "bounded", bounded_days: 30, note: "The upstream keeps copies for a month." },
    credential_mode: "service",
    data_sets: [
      {
        name: "documents",
        mode: {
          computed: rung("cache", null, 900),
          capability_ceiling: rung("cache", null, 900),
          terms_ceiling: rung("index"),
          admin_choice: null,
          missing: [],
        },
      },
    ],
    deletion_lag_action: "flag",
    qualification: { stage: "live", api_version: "2024-06", ran_at: AT, requalify: false },
    qualify_requested_at: null,
    link_pattern: {
      pattern: "https://tracker.example.com/i/{id}",
      proven: false,
      proven_at: null,
      reason: FIXTURE_FAILED,
    },
    revision: null,
    ...over,
  };
}

function revision(over: Partial<RevisionView> = {}): RevisionView {
  return {
    spec_digest: REVISION,
    requested_at: AT,
    words: {},
    link_pattern: null,
    qualification: null,
    approvable: false,
    refusal: "revision_unqualified",
    ...over,
  };
}

const ASSIGNMENT = {
  ref: "notes-1",
  generation: 3,
  profile_digest: ASSIGNED,
  selection: "selected",
  changed_since: true,
};

function detail(c: ContractView | null | undefined, over: Partial<KnowledgeSourceDetail> = {}): KnowledgeSourceDetail {
  return {
    name: "tracker",
    kind: "worker",
    credential_mode: "service",
    access: "namespace",
    config: {},
    created_by: "ada",
    created_at: "",
    sync: {
      requested_at: "",
      last_synced_at: "",
      status: "ok",
      documents_seen: 0,
      changed: 0,
      removed: 0,
      unconverted: 0,
      unconverted_reasons: {},
      skipped: 0,
      error: "",
    },
    documents: [],
    ...(c === undefined ? {} : { contract: c }),
    ...over,
  };
}

/** An approvable revision of a source whose assignment the server answers this caller. */
function approvable(): KnowledgeSourceDetail {
  return detail(contract({ revision: revision({ approvable: true, refusal: "" }) }), {
    assignment: ASSIGNMENT,
    worker_subject: "ada",
    reader: "pages",
    paused: false,
    max_documents: 500,
    items: [{ id: "page-1" }, { id: "page-2" }],
  } as Partial<KnowledgeSourceDetail>);
}

function show(d: KnowledgeSourceDetail, rolling = false) {
  const onChanged = vi.fn();
  const onReread = vi.fn();
  const section = (read: KnowledgeSourceDetail) => (
    <main>
      <Contract
        org="acme"
        namespace="docs"
        name="tracker"
        detail={read}
        rolling={rolling}
        headingId="contract-heading"
        onChanged={onChanged}
        onReread={onReread}
      />
    </main>
  );
  const view = render(section(d));
  /** The dialog's next read of the source. */
  const reread = (next: KnowledgeSourceDetail) => view.rerender(section(next));
  return { ...view, reread, onChanged, onReread, user: userEvent.setup() };
}

const button = (name: string | RegExp) => screen.getByRole("button", { name });
const revisionPanel = () => screen.getByRole("region", { name: "Revision" });
const tick = (ms = 10_000) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
const refused = (reason: string, message: string) =>
  new ApiError({ status: 422, code: "BAD_CONFIG", message, detail: { reason } });

beforeEach(() => {
  api.requestQualification.mockResolvedValue({ name: "tracker", enabled: true });
  api.updateKnowledgeSource.mockResolvedValue({ name: "tracker" });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.resetAllMocks();
});

describe("Contract: what the source claims", () => {
  // Fails when a word's state reads otherwise than on its card, an unclaimed word is shown
  // as claimed, or the link pattern's failed check hides its fixture.
  it("shows each claimed word, the link pattern's check, the terms and the credential", async () => {
    const { baseElement } = show(detail(contract()));
    const words = screen.getByRole("table", { name: "Capability words" });
    const rows = within(words)
      .getAllByRole("row")
      .slice(1)
      .map((row) => row.textContent);
    expect(rows).toEqual([
      `Listing${wordLine("listing", contract().words.listing)}`,
      "List changesdeclared, not proven (cursor_gap)",
      "Facetsdeclared, not proven",
    ]);
    expect(screen.getByText("Not claimed (2)")).toBeInTheDocument();
    const pattern = screen.getByText("Link pattern").nextElementSibling;
    expect(pattern).toHaveTextContent(`https://tracker.example.com/i/{id} Failed: ${FIXTURE_FAILED}`);
    expect(screen.getByText("Terms").nextElementSibling).toHaveTextContent(
      "bounded (30 days): The upstream keeps copies for a month.",
    );
    expect(screen.getByText("Credential").nextElementSibling).toHaveTextContent("service");
    expect(screen.getByText(`Last qualified ${listTimeTitle(AT)} (live, API version 2024-06)`)).toBeInTheDocument();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when a contract without a link pattern or a deletion action draws their rows.
  it("draws no link pattern or deletion action the server does not send", () => {
    show(detail(contract({ link_pattern: null, deletion_lag_action: "" })));
    expect(screen.queryByText("Link pattern")).toBeNull();
    expect(screen.queryByRole("radiogroup", { name: "Deletion action" })).toBeNull();
  });

  // Fails when a server that sends no contract shows anything but the one line.
  it("says a server sends no contract, and shows nothing else", () => {
    show(detail(undefined));
    expect(screen.getByText(CONTRACT_ABSENT)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails when a native kind offers Qualify, which its release proves.
  it("a native kind has no Qualify", () => {
    show(detail(contract({ engine: "native", spec_digest: "" })));
    expect(screen.getByText(NATIVE_PROVEN)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Qualify" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Revision" })).toBeNull();
  });

  // Fails when a recorded request no turn reported on yet, or a lost word, is not said.
  it("says a pending request and a lost word", () => {
    show(
      detail(
        contract({
          qualify_requested_at: LATER,
          qualification: { stage: "live", api_version: "", ran_at: AT, requalify: true },
        }),
      ),
    );
    expect(screen.getByText(`Requested ${listTimeTitle(LATER)}; runs at the worker's next turn.`)).toBeInTheDocument();
    expect(screen.getByText("A later run lost a word an earlier run proved; qualify again.")).toBeInTheDocument();
  });
});

describe("Contract: Qualify", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"], now: Date.parse(LATER) });
  });

  // Fails when Qualify sends more than `qualify`, does not wait for a new report, polls
  // on after it, or does not tell the dialog so the list reads the new words.
  it("asks once, reads the source every 10 s and stops at a new report", async () => {
    const before = detail(contract());
    const after = detail(
      contract({ qualification: { stage: "live", api_version: "2024-06", ran_at: LATER, requalify: false } }),
    );
    api.inspectKnowledgeSource.mockResolvedValueOnce(before).mockResolvedValueOnce(after);
    const { user, onChanged } = show(before);
    await user.click(button("Qualify"));
    expect(api.requestQualification).toHaveBeenCalledExactlyOnceWith(SCOPE, "tracker", "");
    expect(await screen.findByText("Checking this source against its spec…")).toHaveAttribute("role", "status");
    // Busy, and still focused: a disabled button would drop the focus to the page.
    expect(button("Qualify")).toHaveAttribute("aria-busy", "true");
    expect(button("Qualify")).toHaveFocus();
    await tick();
    expect(api.inspectKnowledgeSource).toHaveBeenCalledTimes(1);
    expect(onChanged).not.toHaveBeenCalled();
    await tick();
    expect(await screen.findByText("Qualification finished: 1 proven, 2 not proven.")).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(screen.getByText(`Last qualified ${listTimeTitle(LATER)} (live, API version 2024-06)`)).toBeInTheDocument();
    expect(button("Qualify")).not.toHaveAttribute("aria-busy");
    expect(button("Qualify")).toHaveFocus();
    await tick();
    expect(api.inspectKnowledgeSource).toHaveBeenCalledTimes(2);
  });

  // Fails when a source not assigned to a worker hides the server's refusal, words it
  // otherwise than the server, leaves it unannounced, or waits.
  it("shows the refusal under the button and waits for nothing", async () => {
    api.requestQualification.mockRejectedValue(
      refused("qualify_not_applicable", "Only a source assigned to a worker subject is qualified."),
    );
    const { user } = show(detail(contract()));
    await user.click(button("Qualify"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /^Only a source assigned to a worker subject is qualified\.$/,
    );
    await tick();
    expect(api.inspectKnowledgeSource).not.toHaveBeenCalled();
    expect(button("Qualify")).toBeEnabled();
  });

  // Fails when a server a release behind, which recorded a plain sync, is waited on.
  it("says a server that ignored qualify did not apply it, and waits for nothing", async () => {
    api.requestQualification.mockResolvedValue({ name: "tracker", enabled: true, ignored_args: ["qualify"] });
    const { user } = show(detail(contract()));
    await user.click(button("Qualify"));
    expect(await screen.findByText(/^Not applied by this server: qualify\./)).toBeInTheDocument();
    await tick();
    expect(api.inspectKnowledgeSource).not.toHaveBeenCalled();
  });

  // Fails when a wait never ends, or Read the report again posts a request.
  it("turns slow after 10 min, and Read the report again reads once", async () => {
    const d = detail(contract());
    api.inspectKnowledgeSource.mockResolvedValue(d);
    const { user } = show(d);
    await user.click(button("Qualify"));
    for (let i = 0; i < 61; i += 1) await tick();
    expect(await screen.findByText(SLOW)).toBeInTheDocument();
    expect(button("Qualify")).toBeEnabled();
    const reads = api.inspectKnowledgeSource.mock.calls.length;
    await tick();
    expect(api.inspectKnowledgeSource).toHaveBeenCalledTimes(reads);
    await user.click(button("Read the report again"));
    await waitFor(() => expect(api.inspectKnowledgeSource).toHaveBeenCalledTimes(reads + 1));
    expect(api.requestQualification).toHaveBeenCalledTimes(1);
  });
});

describe("Contract: the admin's choices", () => {
  // Fails when the choice offers a rung above the capability ceiling, takes a cache longer
  // than the permission lag bound, or sends a rung in another shape than the server takes;
  // or the focus is dropped to the page once Save turns off with the stored choice.
  it("offers rungs up to the ceiling and sends the choice with its amount", async () => {
    const { user, onChanged, reread } = show(detail(contract()));
    const table = screen.getByRole("table", { name: "Mode per data set" });
    expect(within(table).getAllByRole("row")[1]).toHaveTextContent(
      "documentscache (15 min)cache (15 min)indexUse computed",
    );
    const group = screen.getByRole("radiogroup", { name: "Admin choice for documents" });
    expect(
      within(group)
        .getAllByRole("radio")
        .map((radio) => radio.getAttribute("aria-label")),
    ).toEqual(["Use computed", "none", "live", "cache"]);
    const save = button("Save the mode of documents");
    expect(save).toBeDisabled();
    await user.click(within(group).getByRole("radio", { name: "cache" }));
    // Prefilled from the ceiling of the same name.
    const ttl = screen.getByRole("spinbutton", { name: "TTL (seconds)" });
    expect(ttl).toHaveValue(900);
    // A cache keeps a result no longer than the permission lag bound, which the server
    // refuses past.
    expect(screen.getByText("60 to 3600 seconds")).toBeInTheDocument();
    await user.clear(ttl);
    await user.type(ttl, "7200");
    expect(save).toBeDisabled();
    await user.clear(ttl);
    await user.type(ttl, "900");
    await user.click(save);
    expect(api.updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(SCOPE, "tracker", {
      modes: { documents: { name: "cache", days: null, ttl_s: 900 } },
    });
    expect(onChanged).toHaveBeenCalledTimes(1);
    const chosen = within(group).getByRole("radio", { name: "cache" });
    await waitFor(() => expect(chosen).toHaveFocus());
    const [documents] = contract().data_sets;
    reread(
      detail(
        contract({
          data_sets: [{ ...documents, mode: { ...documents.mode, admin_choice: rung("cache", null, 900) } }],
        }),
      ),
    );
    // Read back in place: the focused radio stays, and Save has nothing to send.
    expect(chosen).toHaveFocus();
    expect(chosen).toBeChecked();
    expect(save).toBeDisabled();
  });

  // Fails when Days takes a value the server refuses, or a rolling choice round-trips
  // otherwise than it was sent.
  it("holds Save until the days are a whole number in range, and reads a stored choice back", async () => {
    const index = (admin: ReturnType<typeof rung> | null) =>
      contract({
        data_sets: [
          {
            name: "documents",
            mode: {
              computed: rung("index"),
              capability_ceiling: rung("index"),
              terms_ceiling: rung("index"),
              admin_choice: admin,
              missing: [],
            },
          },
        ],
      });
    const { user, onChanged } = show(detail(index(null)));
    await user.click(screen.getByRole("radio", { name: "rolling" }));
    const days = screen.getByRole("spinbutton", { name: "Days" });
    expect(days).toHaveValue(null);
    expect(screen.getByText("1 to 3650 days")).toBeInTheDocument();
    const save = button("Save the mode of documents");
    for (const value of ["0", "3651", "2.5"]) {
      await user.clear(days);
      await user.type(days, value);
      expect(save).toBeDisabled();
    }
    await user.clear(days);
    await user.type(days, "28");
    await user.click(save);
    expect(api.updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(SCOPE, "tracker", {
      modes: { documents: { name: "rolling", days: 28, ttl_s: null } },
    });
    expect(onChanged).toHaveBeenCalledTimes(1);
    cleanup();

    const again = show(detail(index(rung("rolling", 28))));
    expect(screen.getByRole("table", { name: "Mode per data set" })).toHaveTextContent("rolling (28 days)");
    expect(screen.getByRole("radio", { name: "rolling" })).toBeChecked();
    expect(screen.getByRole("spinbutton", { name: "Days" })).toHaveValue(28);
    await again.user.click(screen.getByRole("radio", { name: "Use computed" }));
    await again.user.click(button("Save the mode of documents"));
    expect(api.updateKnowledgeSource).toHaveBeenLastCalledWith(SCOPE, "tracker", { modes: { documents: null } });
  });

  // Fails when a refused rung stays chosen, or a server that did not apply the field
  // drops the person's choice.
  it("returns a refused choice to the stored one, and keeps one a server did not apply", async () => {
    api.updateKnowledgeSource.mockRejectedValueOnce(refused("rung_unproven", "cache needs list_changes proven."));
    const { user } = show(detail(contract()));
    await user.click(screen.getByRole("radio", { name: "live" }));
    await user.click(button("Save the mode of documents"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^cache needs list_changes proven\.$/);
    expect(screen.getByRole("radio", { name: "Use computed" })).toBeChecked();
    await waitFor(() => expect(screen.getByRole("radio", { name: "Use computed" })).toHaveFocus());

    api.updateKnowledgeSource.mockResolvedValueOnce({ name: "tracker", ignored_args: ["modes"] });
    await user.click(screen.getByRole("radio", { name: "live" }));
    await user.click(button("Save the mode of documents"));
    expect(await screen.findByText(/^Not applied by this server: modes\./)).toBeInTheDocument();
    expect(screen.getByText("Not saved.")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "live" })).toBeChecked();
  });

  // Fails when a rolling source, whose window sets its mode, is offered a rung.
  it("offers a rolling source no rung", () => {
    show(detail(contract()), true);
    expect(screen.queryByRole("radiogroup", { name: "Admin choice for documents" })).toBeNull();
    expect(screen.getByText("Its rolling window sets its mode.")).toBeInTheDocument();
  });

  // Fails when the deletion action's help is hidden, Withhold sends another field, a
  // refusal leaves the refused value chosen or goes unannounced, or the focus is dropped to
  // the page once Save turns off.
  it("sets the deletion action beside its help", async () => {
    const { user, onChanged, reread } = show(detail(contract()));
    const group = screen.getByRole("radiogroup", { name: "Deletion action" });
    expect(group).toHaveAccessibleDescription(/costs more CPU for each search/);
    await user.click(screen.getByRole("radio", { name: "Withhold" }));
    await user.click(button("Save the deletion action"));
    expect(api.updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(SCOPE, "tracker", {
      deletion_lag_action: "withhold",
    });
    expect(onChanged).toHaveBeenCalledTimes(1);
    const withhold = screen.getByRole("radio", { name: "Withhold" });
    await waitFor(() => expect(withhold).toHaveFocus());
    reread(detail(contract({ deletion_lag_action: "withhold" })));
    expect(withhold).toHaveFocus();
    expect(button("Save the deletion action")).toBeDisabled();
    cleanup();

    api.updateKnowledgeSource.mockRejectedValueOnce(
      refused("deletion_always_withheld", "A worker copy always withholds."),
    );
    const again = show(detail(contract({ deletion_lag_action: "withhold" })));
    await again.user.click(screen.getByRole("radio", { name: "Flag" }));
    await again.user.click(button("Save the deletion action"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^A worker copy always withholds\.$/);
    expect(screen.getByRole("radio", { name: "Withhold" })).toBeChecked();
    await waitFor(() => expect(screen.getByRole("radio", { name: "Withhold" })).toHaveFocus());

    api.updateKnowledgeSource.mockResolvedValueOnce({ name: "tracker", ignored_args: ["deletion_lag_action"] });
    await again.user.click(screen.getByRole("radio", { name: "Flag" }));
    await again.user.click(button("Save the deletion action"));
    expect(await screen.findByText(/^Not applied by this server: deletion lag action\./)).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Flag" })).toBeChecked();
  });
});

describe("Contract: the Revision panel", () => {
  // Fails when a revision with no report reads as proven or approvable, or its digest is
  // shown otherwise than by its first 12 hex digits.
  it("shows a pending revision and why it cannot be approved yet", async () => {
    const { baseElement } = show(detail(contract({ revision: revision() }), { assignment: ASSIGNMENT }));
    const panel = revisionPanel();
    expect(panel).toHaveTextContent(`Revision ${REVISION.slice(0, 12)}, requested ${listTimeTitle(AT)}`);
    expect(panel).not.toHaveTextContent(REVISION);
    expect(within(panel).getByText("Not qualified yet")).toBeInTheDocument();
    expect(within(panel).getByText("No capability word is claimed.")).toBeInTheDocument();
    expect(within(panel).getAllByText(revisionRefusalLine("revision_unqualified")).length).toBeGreaterThan(0);
    expect(within(panel).getByRole("button", { name: "Approve…" })).toHaveAttribute("aria-disabled", "true");
    expect(
      within(panel).getByText("This source keeps syncing with the spec approved before until you approve this one."),
    ).toBeInTheDocument();
    expect(await axeViolations(baseElement)).toEqual([]);
    cleanup();

    show(
      detail(
        contract({
          revision: revision({
            link_pattern: {
              pattern: "https://tracker.example.com/i/{id}",
              proven: false,
              proven_at: null,
              reason: FIXTURE_FAILED,
            },
            refusal: "link_pattern_failed",
          }),
        }),
        { assignment: ASSIGNMENT },
      ),
    );
    expect(revisionPanel()).toHaveTextContent(`Failed: ${FIXTURE_FAILED}`);
    expect(within(revisionPanel()).getAllByText(revisionRefusalLine("link_pattern_failed")).length).toBeGreaterThan(0);
  });

  // Fails when the revision's Qualify omits its digest, or its wait ends on a report of
  // the assigned spec or of the report it started with.
  it("qualifies the revision and waits for that digest's report", async () => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"], now: Date.parse(LATER) });
    const pending = detail(contract({ revision: revision() }));
    const ownReport = detail(
      contract({
        qualification: { stage: "live", api_version: "", ran_at: LATER, requalify: false },
        revision: revision(),
      }),
    );
    const proven = detail(
      contract({
        revision: revision({
          words: { listing: { declared: true, proven: true, proven_at: LATER, reason: "" } },
          qualification: { stage: "live", api_version: "", ran_at: LATER, requalify: false },
          approvable: true,
          refusal: "",
        }),
      }),
    );
    api.inspectKnowledgeSource.mockResolvedValueOnce(ownReport).mockResolvedValueOnce(proven);
    const { user, onChanged } = show(pending);
    await user.click(button("Qualify the revision"));
    expect(api.requestQualification).toHaveBeenCalledExactlyOnceWith(SCOPE, "tracker", REVISION);
    expect(await screen.findByText("Checking the new spec against this source…")).toHaveAttribute("role", "status");
    expect(button("Qualify the revision")).toHaveFocus();
    expect(button("Qualify")).toBeDisabled();
    await tick();
    expect(onChanged).not.toHaveBeenCalled();
    await tick();
    expect(await screen.findByText("Qualification finished: 1 proven, 0 not proven.")).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(within(revisionPanel()).getByText(APPROVABLE)).toBeInTheDocument();
  });

  // Fails when a server before revisions, which qualified the assigned spec, is waited on
  // for the revision.
  it("says a server that ignored the digest did not apply it", async () => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"], now: Date.parse(LATER) });
    api.requestQualification.mockResolvedValue({ name: "tracker", enabled: true, ignored_args: ["profile_digest"] });
    const { user } = show(detail(contract({ revision: revision() })));
    await user.click(button("Qualify the revision"));
    expect(
      await within(revisionPanel()).findByText(/^Not applied by this server: profile digest\./),
    ).toBeInTheDocument();
    await tick();
    expect(api.inspectKnowledgeSource).not.toHaveBeenCalled();
  });

  // Fails when Approve sends a field of the assignment other than the digest changed, the
  // digest cut short, or skips its confirm step; or the focus is left on the page when the
  // step opens or Approve… leaves with the approved revision.
  it("approves an approvable revision with the held assignment and its whole digest", async () => {
    api.assignSource.mockResolvedValue({ name: "tracker", source_id: "s-1", created: false, changed: true });
    const { user, onChanged } = show(approvable());
    await user.click(button("Approve…"));
    const step = screen.getByRole("group", { name: "Approve this revision?" });
    expect(step).toHaveFocus();
    expect(step).toHaveTextContent(REVISION);
    expect(api.assignSource).not.toHaveBeenCalled();
    await user.click(within(step).getByRole("button", { name: "Approve revision" }));
    expect(api.assignSource).toHaveBeenCalledExactlyOnceWith(SCOPE, {
      name: "tracker",
      worker_subject: "ada",
      reader: "pages",
      ref: "notes-1",
      generation: 3,
      profile_digest: REVISION,
      selection: "selected",
      changed_since: true,
      items: [{ id: "page-1" }, { id: "page-2" }],
      max_documents: 500,
      paused: false,
    });
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(
      await screen.findByText(
        `Approved revision ${REVISION.slice(0, 12)}; the source syncs under it from its next claim.`,
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Revision" })).toHaveFocus();
  });

  // Fails when Cancel sends anything, or leaves the focus on the page instead of Approve….
  it("cancels the confirm step back to Approve…", async () => {
    const { user } = show(approvable());
    await user.click(button("Approve…"));
    await user.click(button("Cancel"));
    expect(screen.queryByRole("group", { name: "Approve this revision?" })).toBeNull();
    expect(button("Approve…")).toHaveFocus();
    expect(api.assignSource).not.toHaveBeenCalled();
  });

  // Fails when an approval that assigned again a source removed since the read is
  // announced as an approval of the source the panel shows.
  it("says when the source had been removed and was assigned again", async () => {
    api.assignSource.mockResolvedValue({ name: "tracker", source_id: "s-2", created: true, changed: true });
    const { user, onChanged } = show(approvable());
    await user.click(button("Approve…"));
    await user.click(button("Approve revision"));
    expect(
      await screen.findByText(
        `tracker had been removed since it was read: it is assigned again under revision ${REVISION.slice(0, 12)}, as a new source.`,
      ),
    ).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  // Fails when a refused approval hides the server's words or does not read the source
  // again, so the panel's line matches what the server holds.
  it("shows a refused approval and reads the source again", async () => {
    api.assignSource.mockRejectedValue(refused("rung_unproven", "The revision does not prove list_changes."));
    const { user, onReread, onChanged } = show(approvable());
    await user.click(button("Approve…"));
    await user.click(button("Approve revision"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^The revision does not prove list_changes\.$/);
    expect(button("Approve…")).toHaveFocus();
    expect(onReread).toHaveBeenCalledTimes(1);
    expect(onChanged).not.toHaveBeenCalled();
  });

  // Fails when a caller the server does not answer the assignment to may press Approve,
  // or is not told who can and the command that approves this digest.
  it("holds Approve for a caller who did not assign the source", async () => {
    const { user } = show(
      detail(contract({ revision: revision({ approvable: true, refusal: "" }) }), { assignment: null }),
    );
    const approve = button("Approve…");
    expect(approve).toHaveAttribute("aria-disabled", "true");
    expect(approve).toHaveAccessibleDescription(NOT_HELD);
    await user.hover(approve);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      `${NOT_HELD}loom knowledge source assign --namespace docs --name tracker --profile-digest ${REVISION}, with the source's other assignment flags as assigned`,
    );
    await user.click(approve);
    expect(screen.queryByRole("group", { name: "Approve this revision?" })).toBeNull();
  });

  // Fails when an assigned source with no revision shows a panel without the way to add
  // one, or a revision recorded from Worker profiles is not waited on.
  it("without a revision, offers Worker profiles and waits for a revision requested there", async () => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"], now: Date.parse(LATER) });
    api.inspectKnowledgeSource.mockResolvedValue(detail(contract()));
    const { user, onReread } = show(detail(contract()));
    expect(within(revisionPanel()).getByText(NO_REVISION)).toBeInTheDocument();
    await user.click(button("Worker profiles…"));
    await user.click(await screen.findByRole("button", { name: "Record a revision request" }));
    expect(await screen.findByText("Qualification requested.")).toBeInTheDocument();
    expect(onReread).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Checking the new spec against this source…")).toBeInTheDocument();
    // Focusable while the wait runs: its dialog hands the focus back to it.
    expect(button("Worker profiles…")).toHaveAttribute("aria-disabled", "true");
    expect(button("Worker profiles…")).toBeEnabled();
    await tick();
    expect(api.inspectKnowledgeSource).toHaveBeenCalledTimes(1);
    expect(api.requestQualification).not.toHaveBeenCalled();
  });
});
