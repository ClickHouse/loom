import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { axeViolations, unlabeledControls } from "../test/axe";
import {
  inspectKnowledgeSource,
  listKnowledgeSources,
  parseKnowledgeSourceLinks,
  updateKnowledgeSource,
} from "../api/knowledgeSources";
import type { KnowledgeSource, KnowledgeSourceDetail } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { ApiError } from "../lib/errors";

vi.mock("../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../api/knowledgeSources")>()),
  inspectKnowledgeSource: vi.fn(),
  listKnowledgeSources: vi.fn(),
  parseKnowledgeSourceLinks: vi.fn(),
  updateKnowledgeSource: vi.fn(),
}));

const NS = { org: "acme", namespace: "col-team" };
const LINK = "https://drive.google.com/file/d/new-file/view";
const ITEM = { type: "folder", id: "existing-folder", recursive: true };
const SOURCE: KnowledgeSource = {
  name: "notes",
  kind: "gdrive",
  credential_mode: "connected",
  owned_by_caller: true,
  owner_subject: "canonical-reader",
  access: "mirrored",
  items: [ITEM, { type: "file", id: "keep-file" }],
  include: ["docs", "pdf"],
  config: {},
  created_by: "",
  created_at: "",
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
};
const PARSED = { links: [{ link: LINK, kind: "gdrive", item: { type: "file", id: "new-file" }, unreadable: "" }] };
const UPDATED = {
  name: "notes",
  items: [{ type: "file", id: "new-file" }],
  include: ["docs", "pdf"],
  config: {},
  added: [{ type: "file", id: "new-file" }],
  removed: [ITEM],
  probe: { documents: 0, more: false, sample: [] },
};

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "reader-alias", org: "acme", roles: ["writer"] },
  });
  vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue(PARSED);
  vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
  vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [SOURCE] });
  vi.mocked(inspectKnowledgeSource).mockResolvedValue(boardsDetail());
});

/** An inspect answer that carries only a github source's boards. */
function boardsDetail(fields: Partial<KnowledgeSourceDetail> = {}): KnowledgeSourceDetail {
  return { boards: [], proposed_boards: [], proposals_capped: 0, ...fields } as KnowledgeSourceDetail;
}
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

function open(source = SOURCE, canManage = true) {
  const onClose = vi.fn(),
    onUpdated = vi.fn();
  render(
    <EditSourceItemsDialog {...NS} source={source} canManage={canManage} onClose={onClose} onUpdated={onUpdated} />,
  );
  return { onClose, onUpdated };
}
function addLink(value = LINK) {
  fireEvent.input(screen.getByLabelText(/^Content links to add/), { target: { value } });
}
async function review() {
  await userEvent.click(screen.getByRole("button", { name: "Review changes" }));
}

describe("EditSourceItemsDialog", () => {
  it("lets an org-wide admin edit a shared source", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "operator", org: "*", roles: ["admin"] } });
    open({ ...SOURCE, credential_mode: "shared", owned_by_caller: false, access: "namespace" });
    expect(screen.queryByText(/no longer have access/)).toBeNull();
    expect(screen.getByLabelText(/^Content links to add/)).toBeEnabled();
  });

  it("refuses removing every item and points to retiring the source", async () => {
    open();
    await userEvent.click(screen.getByRole("checkbox", { name: /existing-folder/ }));
    await userEvent.click(screen.getByRole("checkbox", { name: "File keep-file" }));
    expect(screen.getByText(/retire the source to remove them all/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
  });

  it("summarises a removal-only edit without a link count", async () => {
    open();
    await userEvent.click(screen.getByRole("checkbox", { name: "File keep-file" }));
    await review();
    const summary = await screen.findByText(/1 item to remove/);
    expect(summary.textContent).not.toMatch(/link/);
    expect(screen.queryByText(/links previewed/)).toBeNull();
  });

  it("saves only the reviewed incremental selection with labels and no credential or access override", async () => {
    const callbacks = open();
    await userEvent.click(screen.getByRole("checkbox", { name: "Folder existing-folder (with subfolders)" }));
    addLink();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    await review();
    expect(await screen.findByText(/1 link to add · 1 item to remove/)).toBeInTheDocument();
    expect(parseKnowledgeSourceLinks).toHaveBeenCalledWith(NS, [LINK], { signal: expect.any(AbortSignal) });
    expect(await axeViolations(document.body)).toEqual([]);
    expect(unlabeledControls(document.body)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "notes", {
      add_links: [LINK],
      remove_items: [ITEM],
    });
    expect(callbacks.onUpdated).toHaveBeenCalledOnce();
    expect(callbacks.onClose).toHaveBeenCalledOnce();
  });

  it("reviews removal-only edits without calling a parser with an empty selection", async () => {
    open();
    await userEvent.click(screen.getByRole("checkbox", { name: "File keep-file" }));
    await review();
    expect(parseKnowledgeSourceLinks).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "notes", {
      remove_items: [{ type: "file", id: "keep-file" }],
    });
  });

  it.each([
    { kind: "notion", item: { type: "page", id: "other-page" }, unreadable: "" },
    { kind: "", item: {}, unreadable: "Unsupported content" },
  ])("keeps failed link previews visible and refuses $kind content: $unreadable", async (row) => {
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({
      links: [{ link: LINK, ...row }],
    });
    open();
    addLink();
    await review();
    await screen.findByRole("alert");
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    expect(within(screen.getByRole("region", { name: "Content link preview" })).getByText(LINK)).toBeInTheDocument();
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
  });

  it("rejects a reordered or incomplete preview instead of silently changing the saved selection", async () => {
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({ links: [] });
    open();
    addLink();
    await review();
    expect(await screen.findByRole("alert")).toHaveTextContent(/did not match/);
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
  });

  it("invalidates review when a link or removal selection changes", async () => {
    open();
    addLink();
    await review();
    await waitFor(() => expect(screen.getByRole("button", { name: "Save changes" })).toBeEnabled());
    await userEvent.click(screen.getByRole("checkbox", { name: "File keep-file" }));
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    await review();
    await waitFor(() => expect(screen.getByRole("button", { name: "Save changes" })).toBeEnabled());
    addLink("https://drive.google.com/file/d/different/view");
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
  });

  it("keeps the review after a definite refusal and needs no reload", async () => {
    vi.mocked(updateKnowledgeSource).mockRejectedValue(
      new ApiError({ status: 400, code: "SOURCE_UNREACHABLE", message: "Provider refused the selected file" }),
    );
    open();
    addLink();
    await review();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByText(/Provider refused the selected file/)).toBeInTheDocument();
    expect(screen.queryByText(/Save could not be confirmed/)).toBeNull();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeEnabled();
  });

  it("preserves input and selected removals when a save's outcome is unknown, without retrying it", async () => {
    vi.mocked(updateKnowledgeSource).mockRejectedValue(new Error("Provider refused the selected file"));
    const callbacks = open();
    addLink();
    await userEvent.click(screen.getByRole("checkbox", { name: "File keep-file" }));
    await review();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByText(/Save could not be confirmed/)).toBeInTheDocument();
    expect(screen.getByLabelText(/^Content links to add/)).toHaveValue(LINK);
    expect(screen.getByRole("checkbox", { name: "File keep-file" })).toBeChecked();
    expect(updateKnowledgeSource).toHaveBeenCalledTimes(1);
    expect(callbacks.onUpdated).not.toHaveBeenCalled();
    expect(callbacks.onClose).not.toHaveBeenCalled();
  });

  it("requires a fresh source read and a new review after a lost save response", async () => {
    vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      enabled: true,
      sources: [
        {
          ...SOURCE,
          items: [
            { type: "file", id: "keep-file" },
            { type: "file", id: "new-file" },
          ],
        },
      ],
    });
    open();
    addLink();
    await userEvent.click(screen.getByRole("checkbox", { name: "Folder existing-folder (with subfolders)" }));
    await review();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await screen.findByText(/Save could not be confirmed/);
    expect(screen.queryByText(/These changes have not been saved/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    expect(updateKnowledgeSource).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Reload current items" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Review changes" })).toBeEnabled());
    // The reload button unmounts with its note; focus moves to the links field.
    await waitFor(() => expect(screen.getByLabelText(/^Content links to add/)).toHaveFocus());
    expect(listKnowledgeSources).toHaveBeenCalledWith(NS, { signal: expect.any(AbortSignal) });
    expect(
      screen.queryByRole("checkbox", { name: "Folder existing-folder (with subfolders)" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "File keep-file" })).not.toBeChecked();
    expect(screen.getByLabelText(/^Content links to add/)).toHaveValue(LINK);
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    await userEvent.click(screen.getByRole("checkbox", { name: "File keep-file" }));
    await review();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenLastCalledWith(NS, "notes", {
      add_links: [LINK],
      remove_items: [{ type: "file", id: "keep-file" }],
    });
    expect(updateKnowledgeSource).toHaveBeenCalledTimes(2);
  });

  it("drops a late review after the signed-in identity changes", async () => {
    let finish!: (value: typeof PARSED) => void;
    vi.mocked(parseKnowledgeSourceLinks).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    open();
    addLink();
    await review();
    await act(async () => {
      useStore.setState({ whoami: { authenticated: true, subject: "other-reader", org: "acme", roles: ["writer"] } });
    });
    await act(async () => {
      finish(PARSED);
    });
    expect(screen.queryByRole("region", { name: "Content link preview" })).toBeNull();
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
  });

  it("waits for sign-in when the session ends, keeping the links typed", async () => {
    open();
    addLink();
    act(() => useStore.setState({ sessionExpired: true }));
    expect(screen.getByText(/Your session ended: sign in again/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    expect(screen.getByLabelText(/^Content links to add/)).toHaveValue(LINK);
    act(() => useStore.setState({ sessionExpired: false }));
    expect(screen.getByRole("button", { name: "Review changes" })).toBeEnabled();
  });

  it("offers no edit when ownership or current manage permission is missing", () => {
    open({ ...SOURCE, owned_by_caller: false }, true);
    expect(screen.getByRole("alert")).toHaveTextContent(/no longer have access/);
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });

  // A box that saved nothing would leave copies without the comments asked for; one that
  // sent the stored value back, or both options when one changed, would rewrite a choice
  // the person did not touch.
  it("sends the comments choice of a shared Drive source only when it changes", async () => {
    const shared = {
      ...SOURCE,
      credential_mode: "shared" as const,
      owned_by_caller: false,
      access: "namespace" as const,
      kind_options: { author_tags: true, include_comments: false },
    };
    open(shared);
    const box = screen.getByRole("checkbox", { name: "Comments" });
    expect(box).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    await userEvent.click(box);
    await review();
    expect(await screen.findByText(/comments turned on\./)).toBeInTheDocument();
    expect(parseKnowledgeSourceLinks).not.toHaveBeenCalled();
    expect(unlabeledControls(document.body)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "notes", {
      kind_options: { include_comments: true },
    });
    cleanup();

    vi.mocked(updateKnowledgeSource).mockClear();
    open({ ...shared, kind_options: { author_tags: null, include_comments: true } });
    await userEvent.click(screen.getByRole("checkbox", { name: "Comments" }));
    await review();
    expect(await screen.findByText(/comments turned off\./)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "notes", {
      kind_options: { include_comments: false },
    });
    cleanup();

    // A connected account's source, another kind and an older server's answer have no box.
    open();
    expect(screen.queryByRole("checkbox", { name: "Comments" })).toBeNull();
    cleanup();
    open({ ...shared, kind: "slack", kind_options: { author_tags: null, include_comments: null } });
    expect(screen.queryByRole("checkbox", { name: "Comments" })).toBeNull();
    cleanup();
    open({ ...shared, kind_options: { author_tags: null } });
    expect(screen.queryByRole("checkbox", { name: "Comments" })).toBeNull();
  });

  it("edits a shared Drive source's rolling window within its bound, and only there", async () => {
    const shared = {
      ...SOURCE,
      credential_mode: "shared" as const,
      owned_by_caller: false,
      access: "namespace" as const,
      mine_decisions: false,
      kind_options: { author_tags: null, include_comments: false, rolling_days: 28, rolling_rederive: true },
    };
    open(shared);
    const days = screen.getByRole("spinbutton", { name: "Rolling window (days)" });
    expect(days).toHaveAttribute("max", "30");
    expect(screen.getByText(/^2 to 30 days\./)).toBeInTheDocument();
    fireEvent.input(days, { target: { value: "31" } });
    expect(screen.getByText(/Rolling window: 2 to 30 days\./)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    fireEvent.input(days, { target: { value: "14" } });
    await userEvent.click(screen.getByRole("switch", { name: "Re-derive copies within the window" }));
    await review();
    expect(await screen.findByText(/rolling window set to 14 days/)).toBeInTheDocument();
    expect(unlabeledControls(document.body)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "notes", {
      kind_options: { rolling_days: 14, rolling_rederive: false },
    });
    cleanup();

    // A connected or crawl source keeps the defaults: neither control.
    for (const mode of ["connected", "crawl"] as const) {
      open({ ...SOURCE, credential_mode: mode, kind_options: null });
      expect(screen.queryByRole("spinbutton", { name: "Rolling window (days)" })).toBeNull();
      expect(screen.queryByRole("switch", { name: "Re-derive copies within the window" })).toBeNull();
      cleanup();
    }
  });

  it("lets an attested Drive source keep its copies up to 365 days, and says so", async () => {
    open({
      ...SOURCE,
      credential_mode: "shared" as const,
      owned_by_caller: false,
      access: "namespace" as const,
      mine_decisions: false,
      terms_attested_at: "2026-12-01T00:00:00+00:00",
      kind_options: {
        author_tags: null,
        include_comments: false,
        rolling_days: 60,
        rolling_rederive: true,
      },
    });
    const days = screen.getByRole("spinbutton", { name: "Rolling window (days)" });
    expect(days).toHaveAttribute("max", "365");
    expect(screen.getByText(/a terms attestation lifts the 30-day limit/)).toBeInTheDocument();
    fireEvent.input(days, { target: { value: "366" } });
    expect(screen.getByText(/Rolling window: 2 to 365 days\./)).toBeInTheDocument();
    fireEvent.input(days, { target: { value: "90" } });
    await review();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "notes", {
      kind_options: { rolling_days: 90 },
    });
  });

  // Fails when an attested source that keeps no window is shown the default window, which
  // a save would send as one it never chose, or cannot start a window of its own.
  it("shows an attested Drive source with no window an empty days field that starts one", async () => {
    open({
      ...SOURCE,
      credential_mode: "shared" as const,
      owned_by_caller: false,
      access: "namespace" as const,
      mine_decisions: false,
      terms_attested_at: "2026-12-01T00:00:00+00:00",
      kind_options: { author_tags: null, include_comments: false, rolling_days: null, rolling_rederive: null },
    });
    const days = screen.getByRole("spinbutton", { name: "Rolling window (days)" });
    expect(days).toHaveValue(null);
    expect(days).toHaveAttribute("max", "365");
    expect(screen.getByText(/^No window: copies are kept with no age limit\./)).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: "Re-derive copies within the window" })).toBeNull();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    fireEvent.input(days, { target: { value: "45" } });
    expect(screen.getByRole("switch", { name: "Re-derive copies within the window" })).toBeChecked();
    await review();
    expect(await screen.findByText(/rolling window set to 45 days/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "notes", {
      kind_options: { rolling_days: 45 },
    });
  });

  it("sets a page store source's unshare bound in hours and minutes, and says what a refusal names", async () => {
    const pages = {
      ...SOURCE,
      kind: "notion",
      credential_mode: "shared" as const,
      owned_by_caller: false,
      access: "namespace" as const,
      items: [{ type: "page", id: "0123456789abcdef0123456789abcdef" }],
      kind_options: { author_tags: null, unshare_bound_s: 21_600 },
    };
    vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message:
          "unshare_bound_s: two id passes a bound must list the 100,000 pages its integration shares within a quarter of its rate budget; set at least 5,340 s",
        detail: { reason: "cadence_unmeetable", smallest_s: 5340, binds: "rate" },
      }),
    );
    open(pages);
    const hours = screen.getByRole("spinbutton", { name: "Unshare bound (hours)" });
    const minutes = screen.getByRole("spinbutton", { name: "Unshare bound (minutes)" });
    expect(hours).toHaveValue(6);
    expect(minutes).toHaveValue(0);
    fireEvent.input(hours, { target: { value: "0" } });
    fireEvent.input(minutes, { target: { value: "10" } });
    expect(screen.getByText(/Unshare bound: 15 min to 7 days/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    fireEvent.input(hours, { target: { value: "2" } });
    fireEvent.input(minutes, { target: { value: "30" } });
    await review();
    expect(await screen.findByText(/unshare bound set to 2 h 30 min/)).toBeInTheDocument();
    expect(unlabeledControls(document.body)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "notes", {
      kind_options: { unshare_bound_s: 9000 },
    });
    // The refusal wrote nothing: the form names the smallest bound in hours and minutes.
    expect(
      await screen.findByText(/rate budget holds an unshare bound of 1 h 29 min at the least/),
    ).toBeInTheDocument();
    cleanup();

    // Another kind, and a server that does not answer the bound, have no field.
    open({ ...pages, kind_options: { author_tags: null } });
    expect(screen.queryByRole("spinbutton", { name: "Unshare bound (hours)" })).toBeNull();
  });

  // Fails when the dialog offers a second mining switch beside the card's Decision mining
  // block, which is the one switch for every source kind that mines.
  it("offers no mining switch, for any source that mines", () => {
    const shared = {
      ...SOURCE,
      credential_mode: "shared" as const,
      access: "namespace" as const,
      owned_by_caller: false,
    };
    for (const source of [
      { ...shared, kind: "notion", mine_decisions: true },
      { ...shared, kind: "linear", mine_decisions: false },
      { ...shared, mine_decisions: false },
    ]) {
      open(source);
      expect(screen.queryByRole("switch", { name: /decisions/i })).toBeNull();
      expect(screen.queryByText(/decision mining/i)).toBeNull();
      cleanup();
    }
  });

  it("keeps the dialog open while an incremental save is pending", async () => {
    let reject!: (error: Error) => void;
    vi.mocked(updateKnowledgeSource).mockImplementationOnce(
      () =>
        new Promise((_, fail) => {
          reject = fail;
        }),
    );
    const callbacks = open();
    await userEvent.click(screen.getByRole("checkbox", { name: "File keep-file" }));
    await review();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.keyboard("{Escape}");
    const closesWhilePending = callbacks.onClose.mock.calls.length;
    await act(async () => {
      reject(new TypeError("Failed to fetch"));
    });
    await screen.findByText(/Save could not be confirmed/);
    expect(closesWhilePending).toBe(0);
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(updateKnowledgeSource).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(callbacks.onClose).toHaveBeenCalledOnce();
  });
});

describe("a GitHub source's edit", () => {
  const GITHUB: KnowledgeSource = {
    ...SOURCE,
    name: "issues",
    kind: "github",
    credential_mode: "shared",
    owned_by_caller: false,
    access: "namespace",
    items: [{ type: "repository", id: "acme/api", owner: "acme", name: "api" }],
    include: [],
  };
  const unattested = () =>
    new ApiError({
      status: 422,
      code: "BAD_CONFIG",
      message:
        "private repositories need a person's attestation that this namespace's readers are their intended audience: acme/secret",
      detail: { reason: "private_not_attested", repositories: ["acme/secret"] },
    });
  const statement =
    "I confirm this namespace's readers are the intended audience of these private repositories: acme/secret";

  it("adds a repository by name, and resends a refused one with the statement once ticked", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] } });
    vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(unattested()).mockResolvedValueOnce(UPDATED);
    const { onClose } = open(GITHUB);
    const field = screen.getByLabelText(/^Repositories to add/);
    fireEvent.input(field, { target: { value: "acme/api" } });
    expect(screen.getByText(/Already a repository of this source: acme\/api/)).toBeVisible();
    fireEvent.input(field, { target: { value: "https://github.com/acme/secret" } });
    await review();
    expect(parseKnowledgeSourceLinks).not.toHaveBeenCalled();
    expect(await screen.findByText(/1 repository to add/)).toBeVisible();
    const save = screen.getByRole("button", { name: "Save changes" });
    await userEvent.click(save);
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
      add_items: [{ type: "repository", owner: "acme", name: "secret" }],
    });
    const box = await screen.findByRole("checkbox", { name: statement });
    expect(save).toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
    await userEvent.click(box);
    expect(save).toBeEnabled();
    await userEvent.click(save);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[1]?.[2]).toEqual({
      add_items: [{ type: "repository", owner: "acme", name: "secret" }],
      kind_options: { private_repositories_attested: true },
    });
  });

  // Fails when a statement that opens private repositories to every reader of the
  // collection is not sent with the acknowledgement its dry run answers, or a declined
  // acknowledgement stores anything.
  it("sends the acknowledgement the statement takes once the person confirms who reads", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] } });
    const required = new ApiError({
      status: 422,
      code: "VALIDATION_ERROR",
      message: "this source needs a person's acknowledgement",
      detail: { reason: "acknowledgement_required" },
    });
    const preview = { ...UPDATED, reader_count: 12, exposure: null, ack_hash: "a".repeat(64) };
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(unattested())
      .mockRejectedValueOnce(required)
      .mockResolvedValueOnce(preview)
      .mockRejectedValueOnce(required)
      .mockResolvedValueOnce(preview)
      .mockResolvedValueOnce(UPDATED);
    const onClose = vi.fn();
    render(
      <>
        <EditSourceItemsDialog {...NS} source={GITHUB} canManage onClose={onClose} onUpdated={vi.fn()} />
        <ConfirmViewport />
      </>,
    );
    fireEvent.input(screen.getByLabelText(/^Repositories to add/), { target: { value: "acme/secret" } });
    await review();
    const save = screen.getByRole("button", { name: "Save changes" });
    await userEvent.click(save);
    await userEvent.click(await screen.findByRole("checkbox", { name: statement }));
    const stated = {
      add_items: [{ type: "repository", owner: "acme", name: "secret" }],
      kind_options: { private_repositories_attested: true },
    };
    // Declined: the dialog stays open and nothing more is sent.
    await userEvent.click(save);
    const asked = await screen.findByRole("dialog", { name: "Acknowledge who reads the private repositories?" });
    expect(asked).toHaveTextContent("12 readers now");
    await userEvent.click(within(asked).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(vi.mocked(updateKnowledgeSource)).toHaveBeenCalledTimes(3));
    expect(onClose).not.toHaveBeenCalled();
    await userEvent.click(save);
    const again = await screen.findByRole("dialog", { name: "Acknowledge who reads the private repositories?" });
    await userEvent.click(within(again).getByRole("button", { name: "Acknowledge and save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const bodies = vi.mocked(updateKnowledgeSource).mock.calls.map((call) => call[2]);
    expect(bodies.slice(1)).toEqual([
      stated,
      { ...stated, dry_run: true },
      stated,
      { ...stated, dry_run: true },
      { ...stated, collection_wide_ack: "a".repeat(64) },
    ]);
  });

  it("names the kind's default author tags", () => {
    open({ ...GITHUB, kind_options: { author_tags: null } });
    expect(screen.getByLabelText("Author tags")).toHaveTextContent("Kind default (on for issues)");
    expect(screen.getByText(/Kind default: on for issues\.$/)).toBeInTheDocument();
  });

  it("asks again once the repositories change", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] } });
    vi.mocked(updateKnowledgeSource).mockRejectedValue(unattested());
    open(GITHUB);
    const field = screen.getByLabelText(/^Repositories to add/);
    fireEvent.input(field, { target: { value: "acme/secret" } });
    await review();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await userEvent.click(await screen.findByRole("checkbox", { name: statement }));
    fireEvent.input(field, { target: { value: "acme/secret acme/web" } });
    expect(screen.queryByRole("checkbox", { name: statement })).toBeNull();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });

  it("turns a repository's pull requests on by sending its whole held item with pulls", async () => {
    const held = { type: "repository", id: "acme/api", owner: "acme", name: "api", ignore_labels: ["wontfix"] };
    const { onClose } = open({ ...GITHUB, items: [held] });
    const pulls = screen.getByRole("switch", { name: "Pull requests of acme/api" });
    expect(pulls).not.toBeChecked();
    await userEvent.click(pulls);
    await review();
    expect(await screen.findByText(/pull requests turned on for acme\/api/)).toBeVisible();
    expect(screen.queryByText(/Turning pull requests off/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(parseKnowledgeSourceLinks).not.toHaveBeenCalled();
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({ add_items: [{ ...held, pulls: true }] });
  });

  // Fails when a repository Edit items adds leaves out the pull requests or ignore lists
  // the form gives it, as Add a source gives a new source's repositories.
  it("adds a repository with the pull requests and filters the form gives the added ones", async () => {
    const { onClose } = open(GITHUB);
    fireEvent.input(screen.getByLabelText(/^Repositories to add/), { target: { value: "acme/web" } });
    await userEvent.click(screen.getByRole("switch", { name: "Pull requests" }));
    const filters = screen.getByRole("group", { name: "Leave out, in every repository added (comma-separated)" });
    const labels = within(filters).getByRole("textbox", { name: "Issues with these labels" });
    fireEvent.change(labels, { target: { value: Array.from({ length: 51 }, (_, i) => `l${i}`).join(", ") } });
    expect(screen.getByText(/An ignore list holds at most 50 entries\./)).toBeVisible();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    fireEvent.change(labels, { target: { value: "wontfix, duplicate" } });
    await review();
    expect(await screen.findByText(/1 repository to add/)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
      add_items: [
        { type: "repository", owner: "acme", name: "web", pulls: true, ignore_labels: ["wontfix", "duplicate"] },
      ],
    });
  });

  // Fails when a held repository's changed filters are not sent, or its other fields are
  // dropped from the item that replaces it.
  it("changes a held repository's filters by sending its whole item with the new lists", async () => {
    const held = {
      type: "repository",
      id: "acme/api",
      owner: "acme",
      name: "api",
      pulls: true,
      ignore_labels: ["wontfix"],
      ignore_issue_authors: ["release-bot"],
    };
    const { onClose } = open({ ...GITHUB, items: [held] });
    const filters = screen.getByRole("group", { name: "Leave out, in acme/api (comma-separated)" });
    expect(within(filters).getByRole("textbox", { name: "Issues with these labels" })).toHaveValue("wontfix");
    fireEvent.change(within(filters).getByRole("textbox", { name: "Issues with these labels" }), {
      target: { value: "wontfix, duplicate" },
    });
    fireEvent.change(within(filters).getByRole("textbox", { name: "Issues opened by these logins" }), {
      target: { value: "" },
    });
    await review();
    expect(await screen.findByText(/filters changed for acme\/api/)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const { ignore_issue_authors: _, ...kept } = held;
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
      add_items: [{ ...kept, ignore_labels: ["wontfix", "duplicate"] }],
    });
  });

  it("names the stored pull requests that turning them off removes", async () => {
    const held = { type: "repository", id: "acme/api", owner: "acme", name: "api", pulls: true };
    const off =
      "Turning pull requests off removes 3 stored pull requests of acme/api and their links. Turning them back on reads them again.";
    const { onClose } = open({
      ...GITHUB,
      items: [held],
      sync: {
        ...GITHUB.sync!,
        repositories: [
          {
            repository: "acme/api",
            status: "ok",
            reason: "",
            reset_at: "",
            documents: 10,
            pull_documents: 3,
            pulls_status: "ok",
          },
        ],
      },
    });
    const pulls = screen.getByRole("switch", { name: "Pull requests of acme/api" });
    expect(pulls).toBeChecked();
    await userEvent.click(pulls);
    expect(pulls).toHaveAccessibleDescription(off);
    await review();
    expect(await screen.findByText(/pull requests turned off for acme\/api/)).toHaveTextContent(off);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const { pulls: _, ...kept } = held;
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({ add_items: [kept] });
  });

  describe("boards", () => {
    const held = { type: "repository", id: "acme/api", owner: "acme", name: "api", pulls: true, boards: [3] };
    const board = (n: number, title: string) => ({
      board: `acme/${n}`,
      title,
      status: "ok" as const,
      error: "",
      listed_at: "2026-01-02T00:00:00Z",
      fields: {},
      counts: { member: 4 },
      withheld_by_repository: {},
    });
    const proposal = (owner: string, number: number, title: string) => ({
      owner,
      number,
      title,
      rule: "Roadmap *",
      first_seen: "2026-01-02T00:00:00Z",
    });
    const help =
      "A board stays proposed while it is open and its title matches a rule. To drop a proposal, narrow the rule.";
    const withBoards = (items: Record<string, unknown>[] = [held]) => ({
      ...GITHUB,
      items,
      kind_options: { board_rules: ["Roadmap *"] },
    });

    it("lists the owner's chosen and proposed boards by title, takes another number, and keeps pulls", async () => {
      vi.mocked(inspectKnowledgeSource).mockResolvedValue(
        boardsDetail({
          boards: [board(3, "Roadmap")],
          proposed_boards: [proposal("acme", 7, "Roadmap Q3"), proposal("beta", 2, "Roadmap beta")],
        }),
      );
      const { onClose } = open(withBoards());
      const field = screen.getByRole("group", { name: "Boards of acme/api" });
      expect(await within(field).findByRole("checkbox", { name: "Roadmap #3 · Read" })).toBeChecked();
      const proposed = within(field).getByRole("checkbox", { name: "Roadmap Q3 #7 · proposed by the rule Roadmap *" });
      expect(proposed).not.toBeChecked();
      expect(within(field).queryByRole("checkbox", { name: /Roadmap beta/ })).toBeNull();
      await userEvent.click(proposed);
      fireEvent.input(within(field).getByLabelText("Another board number"), { target: { value: "12" } });
      await userEvent.click(within(field).getByRole("button", { name: "Add board" }));
      expect(within(field).getByRole("checkbox", { name: "Board #12 · added here" })).toBeChecked();
      expect(await axeViolations(document.body)).toEqual([]);
      expect(unlabeledControls(document.body)).toEqual([]);
      await review();
      expect(await screen.findByText(/boards 3, 7, 12 read for acme\/api/)).toBeVisible();
      await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
      await waitFor(() => expect(onClose).toHaveBeenCalled());
      expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
        add_items: [{ ...held, boards: [3, 7, 12] }],
      });
    });

    it("says how many boards a source reads when a save selects more", async () => {
      vi.mocked(updateKnowledgeSource).mockRejectedValue(
        new ApiError({
          status: 422,
          code: "BOARDS_MAX",
          message: "boards: 51 boards selected; knowledge_boards_per_source_max is 50",
          detail: { selected: 51, limit: 50 },
        }),
      );
      open(withBoards());
      const field = screen.getByRole("group", { name: "Boards of acme/api" });
      fireEvent.input(within(field).getByLabelText("Another board number"), { target: { value: "51" } });
      await userEvent.click(within(field).getByRole("button", { name: "Add board" }));
      await review();
      await userEvent.click(await screen.findByRole("button", { name: "Save changes" }));
      expect(
        await screen.findByText(
          "These changes select 51 boards, and a source reads at most 50. Remove some boards before saving.",
        ),
      ).toBeVisible();
    });

    it("approves a proposed board on the first repository of its owner, sending its held item whole", async () => {
      const other = { type: "repository", id: "acme/web", owner: "acme", name: "web", boards: [9] };
      vi.mocked(inspectKnowledgeSource).mockResolvedValue(
        boardsDetail({ proposed_boards: [proposal("acme", 7, "Roadmap Q3")] }),
      );
      vi.mocked(updateKnowledgeSource).mockResolvedValue({
        ...UPDATED,
        items: [{ ...held, boards: [3, 7] }, other],
        boards_added: ["acme/7"],
      });
      const { onUpdated } = open(withBoards([held, other]));
      expect(await screen.findByText(help)).toBeVisible();
      await userEvent.click(await screen.findByRole("button", { name: "Approve Roadmap Q3 (acme/7)" }));
      expect(await screen.findByText("Approved acme/7: the next sync reads it.")).toBeVisible();
      expect(updateKnowledgeSource).toHaveBeenCalledTimes(1);
      expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
        add_items: [{ type: "repository", id: "acme/api", owner: "acme", name: "api", pulls: true, boards: [3, 7] }],
      });
      expect(onUpdated).toHaveBeenCalled();
    });

    it("disables Approve for a board whose owner has no repository in the source, and sends nothing", async () => {
      vi.mocked(inspectKnowledgeSource).mockResolvedValue(
        boardsDetail({ proposed_boards: [proposal("beta", 2, "Roadmap beta")] }),
      );
      open(withBoards());
      const approve = await screen.findByRole("button", { name: "Approve Roadmap beta (beta/2)" });
      expect(approve).toBeDisabled();
      expect(approve).toHaveAccessibleDescription("Add a repository of beta first");
      await userEvent.click(approve);
      expect(updateKnowledgeSource).not.toHaveBeenCalled();
    });

    it("reads the boards only of a source that selects one or has board rules", async () => {
      open(GITHUB);
      expect(screen.getByRole("group", { name: "Boards of acme/api" })).toBeVisible();
      expect(inspectKnowledgeSource).not.toHaveBeenCalled();
      cleanup();
      open({ ...GITHUB, kind_options: { board_rules: ["Roadmap *"] } });
      await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledTimes(1));
    });

    it("keeps an item's boards when its pull requests switch moves", async () => {
      const item = { type: "repository", id: "acme/api", owner: "acme", name: "api", boards: [7] };
      const { onClose } = open({ ...GITHUB, items: [item] });
      await userEvent.click(screen.getByRole("switch", { name: "Pull requests of acme/api" }));
      await review();
      await userEvent.click(await screen.findByRole("button", { name: "Save changes" }));
      await waitFor(() => expect(onClose).toHaveBeenCalled());
      expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({ add_items: [{ ...item, pulls: true }] });
    });

    it("ticks the history fields the entry answers and sends them once changed", async () => {
      const { onClose } = open({ ...GITHUB, kind_options: { issue_event_fields: ["status", "assignee"] } });
      expect(screen.getByRole("checkbox", { name: "Status" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "Resolution" })).not.toBeChecked();
      await userEvent.click(screen.getByRole("checkbox", { name: "Title" }));
      await userEvent.click(screen.getByRole("checkbox", { name: "Status" }));
      await review();
      expect(await screen.findByText(/history fields set to assignee, title/)).toBeVisible();
      await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
      await waitFor(() => expect(onClose).toHaveBeenCalled());
      expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
        kind_options: { issue_event_fields: ["assignee", "title"] },
      });
    });

    it("shows no history fields where the entry answers none", () => {
      open(GITHUB);
      expect(screen.queryByRole("group", { name: "History fields" })).toBeNull();
    });

    it("sends changed board rules in the kind options", async () => {
      const { onClose } = open(withBoards());
      const rules = screen.getByLabelText(/^Board rules/);
      expect(rules).toHaveValue("Roadmap *");
      fireEvent.input(rules, { target: { value: "Roadmap *\nPlan *\nPlan *" } });
      await review();
      expect(await screen.findByText(/board rules changed/)).toBeVisible();
      await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
      await waitFor(() => expect(onClose).toHaveBeenCalled());
      expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
        kind_options: { board_rules: ["Roadmap *", "Plan *"] },
      });
    });

    // Fails when an answer that ignored the options closes the dialog as saved, or leaves
    // the form without the change for Save to send again.
    it("keeps board rules an older server ignored, says so, and sends them again", async () => {
      vi.mocked(updateKnowledgeSource).mockResolvedValueOnce({ ...UPDATED, ignored_args: ["kind_options"] });
      const { onClose, onUpdated } = open(withBoards());
      fireEvent.input(screen.getByLabelText(/^Board rules/), { target: { value: "Plan *" } });
      await review();
      const save = await screen.findByRole("button", { name: "Save changes" });
      await userEvent.click(save);
      expect(await screen.findByText(/the source's options/)).toBeVisible();
      expect(onClose).not.toHaveBeenCalled();
      expect(onUpdated).not.toHaveBeenCalled();
      expect(screen.getByLabelText(/^Board rules/)).toHaveValue("Plan *");
      expect(save).toBeEnabled();
      await userEvent.click(save);
      await waitFor(() => expect(onClose).toHaveBeenCalled());
      expect(vi.mocked(updateKnowledgeSource).mock.calls.map((call) => call[2])).toEqual([
        { kind_options: { board_rules: ["Plan *"] } },
        { kind_options: { board_rules: ["Plan *"] } },
      ]);
    });
  });

  // Fails when a refused save drops the checklist its refusal carries, which Add a source
  // shows for a refused check.
  it("shows the checklist a refused save carries", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] } });
    const refusal = unattested();
    refusal.detail.checks = [
      { name: "credential", outcome: "passed", detail: "The installation reads acme." },
      { name: "private_repositories", outcome: "refused", detail: "acme/secret is private." },
    ];
    vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(refusal);
    open(GITHUB);
    fireEvent.input(screen.getByLabelText(/^Repositories to add/), { target: { value: "acme/secret" } });
    await review();
    await userEvent.click(await screen.findByRole("button", { name: "Save changes" }));
    const checks = await screen.findByRole("list", { name: "Checks" });
    expect(
      within(checks)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([
      "Credential: Passed. The installation reads acme.",
      "Private repositories: Refused. acme/secret is private.",
    ]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("tells a repository whose installation cannot read pull requests, and sends nothing for it", () => {
    open({
      ...GITHUB,
      items: [{ type: "repository", id: "acme/api", owner: "acme", name: "api", pulls: true }],
      sync: {
        ...GITHUB.sync!,
        repositories: [
          {
            repository: "acme/api",
            status: "ok",
            reason: "",
            reset_at: "",
            documents: 4,
            pull_documents: 0,
            pulls_status: "missing_permission",
          },
        ],
      },
    });
    expect(screen.getByRole("switch", { name: "Pull requests of acme/api" })).toHaveAccessibleDescription(
      "Pull requests not read: the GitHub App installation needs the Pull requests: read permission.",
    );
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
  });
});
