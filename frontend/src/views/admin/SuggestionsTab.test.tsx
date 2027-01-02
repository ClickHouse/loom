// The Review queue's Suggestions tab. The kinds and links Loom suggested: their groups and
// lines, Accept and Reject with what an accept needs, the role and the running decision, their
// states, and focus after a decision. Then the changes agents ask for above them.
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../../api";
import { type ChangeRequest, decideChangeRequest, listChangeRequests } from "../../api/changeRequests";
import {
  decideSuggestions,
  listSuggestions,
  type Suggestion,
  type SuggestionDecided,
  type SuggestionsPage,
} from "../../api/suggestions";
import { confirmAction } from "../../components/ConfirmDialog";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { HEADING as CHANGES, LOADING as CHANGES_LOADING, MORE_WAIT, THINGS as CHANGES_THINGS } from "./ChangeRequests";
import {
  CODE_WORDS,
  EMPTY,
  HEADING,
  hiddenLine,
  INTRO,
  LOADING,
  MINE,
  NO_WORKSTREAM,
  NONE,
  NOT_READ,
  PAUSED,
  rejectBody,
  rejectTitle,
  resultLine,
  SuggestionsPanel,
  UNKNOWN,
} from "./SuggestionsTab";

vi.mock("../../api/suggestions", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/suggestions")>()),
  listSuggestions: vi.fn(),
  decideSuggestions: vi.fn(),
}));
vi.mock("../../api/changeRequests", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/changeRequests")>()),
  listChangeRequests: vi.fn(),
  decideChangeRequest: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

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

function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
    });
  });
}

const kind = (id: string, key: string, over: Partial<Suggestion> = {}): Suggestion => ({
  id,
  content_sha256: `h-${id}`,
  type: "kind",
  memory_key: key,
  memory_excerpt: `text of ${key}`,
  suggested_kind: "decision",
  suggested_status: "decided",
  reason: "The session settled on it.",
  said_by: "user",
  workstream: "billing",
  ...over,
});
const link = (id: string, key: string, over: Partial<Suggestion> = {}): Suggestion => ({
  id,
  content_sha256: `h-${id}`,
  type: "link",
  memory_key: key,
  memory_excerpt: `text of ${key}`,
  relation: "depends_on",
  direction: "out",
  target_key: "assumption/pg",
  target_excerpt: "Postgres stays the store",
  reason: "",
  said_by: "assistant",
  workstream: "billing",
  ...over,
});
const page = (suggestions: Suggestion[], over: Partial<SuggestionsPage> = {}): SuggestionsPage => ({
  suggestions,
  next_cursor: "",
  hidden: 0,
  paused_reason: "",
  ...over,
});
// A decided id is accepted; one left with a code stays pending unless `state` says otherwise.
const decided = (id: string, code = "", state = code === "" ? "accepted" : "pending"): SuggestionDecided => ({
  id,
  decided: code === "",
  state,
  code,
});
const live = () => document.querySelector<HTMLElement>('[aria-live="polite"]')?.textContent?.trim();

beforeEach(() => {
  resetNamespaceRoleCache();
  vi.mocked(listSuggestions).mockReset();
  vi.mocked(decideSuggestions).mockReset();
  vi.mocked(listChangeRequests).mockReset().mockResolvedValue({ cards: [], total: 0, next_cursor: "" });
  vi.mocked(decideChangeRequest).mockReset().mockResolvedValue({ decided: true });
  vi.mocked(confirmAction).mockReset().mockResolvedValue(true);
  useStore.setState({ reviewDecisions: 0 });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null });
});

describe("the Suggestions tab", () => {
  // Fails if suggestions are not grouped by workstream with those of none last, then by the
  // memory each names in the order read, or if the page has an accessibility violation.
  it("groups by workstream, those of none last, then by memory", async () => {
    vi.mocked(listSuggestions).mockResolvedValue(
      page([
        kind("k0", "notes/loose", { workstream: "" }),
        kind("k1", "decisions/db"),
        link("l1", "decisions/db"),
        kind("k2", "decisions/cache", { workstream: "search" }),
        kind("k3", "decisions/queue", { memory_excerpt: "" }),
      ]),
    );
    seed("writer");
    const { container } = render(<SuggestionsPanel />);
    await screen.findByText(INTRO);
    await screen.findByRole("heading", { level: 3, name: "billing" });
    expect(screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual([
      "billing",
      "search",
      NO_WORKSTREAM,
    ]);
    expect(screen.getAllByRole("heading", { level: 4 }).map((h) => h.textContent)).toEqual([
      "decisions/db text of decisions/db",
      "decisions/queue (text withheld)",
      "decisions/cache text of decisions/cache",
      "notes/loose text of notes/loose",
    ]);
    const db = screen.getByRole("region", { name: "decisions/db text of decisions/db" });
    expect(within(db).getAllByRole("listitem")).toHaveLength(2);
    expect(within(db).getByRole("button", { name: "Accept all 2 for decisions/db" })).toBeVisible();
    // A memory with one suggestion has no row actions.
    const cache = screen.getByRole("region", { name: /^decisions\/cache/ });
    expect(within(cache).queryByRole("button", { name: /all/ })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the other end's state, a withheld text, the relation's words or who said it
  // are lost, or if the page names the reader "you".
  it("words each item with the other end's text and state, and who said it", async () => {
    vi.mocked(listSuggestions).mockResolvedValue(
      page([
        kind("k1", "decisions/db", { suggested_kind: "hypothesis", suggested_status: "" }),
        link("l1", "decisions/db", { target_status: "refuted", reason: "It rests on it." }),
        link("l2", "decisions/db", {
          relation: "supports",
          target_key: "plans/q1",
          target_excerpt: "",
          target_set_aside: "premise",
          said_by: "user",
          said_by_person: "ana",
        }),
        link("l3", "decisions/db", {
          relation: "supersedes",
          direction: "in",
          target_key: "decisions/db-old",
          target_excerpt: "MySQL is the store",
          said_by: "mixed",
          said_by_person: "ana",
        }),
      ]),
    );
    seed("writer");
    render(<SuggestionsPanel />);
    const row = await screen.findByRole("region", { name: /^decisions\/db/ }, { timeout: 5000 });
    const items = within(row).getAllByRole("listitem");
    expect(items[0]).toHaveTextContent(/^hypothesis/);
    expect(items[1]).toHaveTextContent('rests on "Postgres stays the store" (hypothesis, refuted)');
    expect(items[1]).toHaveTextContent("It rests on it. (said by the assistant)");
    expect(items[2]).toHaveTextContent("supports plans/q1 (text withheld) (set aside:");
    expect(items[2]).toHaveTextContent("(said by ana)");
    expect(items[3]).toHaveTextContent('"MySQL is the store" replaces this');
    expect(items[3]).toHaveTextContent("(said by ana and the assistant)");
    expect(row).not.toHaveTextContent(/\byou\b/i);
    // An accessible name holds the row's key, and no memory text.
    expect(
      within(row).getByRole("button", { name: "Accept 2: rests on assumption/pg, for decisions/db" }),
    ).toBeVisible();
    expect(
      within(row).getByRole("button", { name: "Reject 4: decisions/db-old replaces this, for decisions/db" }),
    ).toBeVisible();
  });

  // Fails if an accept is not bound to the hash read, does not say what it did, does not
  // move the review counts, reads the list again from a replica that may not hold it, or
  // focus does not move to the row's next Accept.
  it("accepts one, says so, and moves focus to the row's next Accept", async () => {
    const a = kind("k1", "decisions/db");
    const b = link("l1", "decisions/db");
    vi.mocked(listSuggestions)
      .mockResolvedValueOnce(page([a, b]))
      .mockResolvedValue(page([b]));
    vi.mocked(decideSuggestions).mockResolvedValue([decided("k1")]);
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: /^Accept 1: decision \(decided\)/ }));
    expect(decideSuggestions).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, [a], "accept");
    expect(confirmAction).not.toHaveBeenCalled();
    await waitFor(() => expect(live()).toBe(resultLine("accept", 1, [])));
    expect(useStore.getState().reviewDecisions).toBe(1);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^Accept 1: rests on assumption\/pg/ })).toHaveFocus(),
    );
    expect(vi.mocked(listSuggestions).mock.calls[0][1]).not.toHaveProperty("fresh");
    expect(vi.mocked(listSuggestions).mock.calls[1][1]).toMatchObject({ fresh: true });
  });

  // Fails if a decision that wrote a suggestion stale, which leaves the count, does not read
  // the counts again.
  it("reads the counts again when a decision leaves an id stale", async () => {
    vi.mocked(listSuggestions)
      .mockResolvedValueOnce(page([kind("k1", "decisions/db")]))
      .mockResolvedValue(page([]));
    vi.mocked(decideSuggestions).mockResolvedValue([decided("k1", "row_changed", "stale")]);
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: /^Accept 1/ }));
    expect(await screen.findByText(`decisions/db: decision (decided): ${CODE_WORDS.row_changed}`)).toBeVisible();
    expect(useStore.getState().reviewDecisions).toBe(1);
  });

  // Fails if a link's accept leaves out the kind it needs when that kind is loaded, or does
  // not say so before a press when it is not.
  it("sends the kind a link needs with it, or says the kind must be accepted too", async () => {
    const k = kind("k1", "decisions/db");
    const l = link("l1", "decisions/db", { needs_kind: ["k1"] });
    const far = link("l2", "decisions/cache", { needs_kind: ["k-unread"] });
    vi.mocked(listSuggestions).mockResolvedValue(page([k, l, far]));
    vi.mocked(decideSuggestions).mockResolvedValue([decided("l1"), decided("k1")]);
    seed("writer");
    render(<SuggestionsPanel />);
    const cache = await screen.findByRole("region", { name: /^decisions\/cache/ }, { timeout: 5000 });
    expect(within(cache).getByText(CODE_WORDS.needs_kind)).toBeVisible();
    await userEvent.click(
      screen.getByRole("button", {
        name: "Accept 2 and the kind it needs (decision): rests on assumption/pg, for decisions/db",
      }),
    );
    expect(decideSuggestions).toHaveBeenCalledWith(expect.anything(), [l, k], "accept");
  });

  // Fails if a rejection, which holds with no time limit, is sent without a confirm, if
  // Cancel sends anything, or if Reject all sends ids beyond its row.
  it("asks before a rejection, and Reject all sends the row's ids", async () => {
    const a = kind("k1", "decisions/db");
    const b = link("l1", "decisions/db");
    const other = kind("k2", "decisions/cache");
    vi.mocked(listSuggestions).mockResolvedValue(page([a, b, other]));
    vi.mocked(decideSuggestions).mockResolvedValue([decided("k1"), decided("l1")]);
    seed("writer");
    render(<SuggestionsPanel />);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(
      await screen.findByRole("button", { name: /^Reject 1: decision \(decided\), for decisions\/db/ }),
    );
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: rejectTitle(1), message: rejectBody(1), confirmLabel: "Reject", danger: true }),
    );
    expect(decideSuggestions).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Reject all 2 for decisions/db" }));
    expect(confirmAction).toHaveBeenLastCalledWith(expect.objectContaining({ title: rejectTitle(2) }));
    expect(decideSuggestions).toHaveBeenCalledWith(expect.anything(), [a, b], "reject");
    await waitFor(() => expect(live()).toBe(resultLine("reject", 2, [])));
  });

  it.each(["accept kind", "reject link", "reject all"])(
    "keeps a scoped link and its prerequisites out of Accept all and can still %s",
    async (action) => {
      const a = kind("k1", "decisions/db");
      const b = link("l1", "decisions/db", { needs_kind: ["k1"] });
      vi.mocked(listSuggestions).mockResolvedValue(page([a, b]));
      vi.mocked(decideSuggestions).mockResolvedValue([]);
      seed("writer");
      render(<SuggestionsPanel linkReason="Accepting a link needs access to the whole namespace." />);
      const row = within(await screen.findByRole("region", { name: /^decisions\/db/ }));
      for (const label of [/^Accept 2 and the kind/, /^Accept all 2/]) {
        const button = row.getByRole("button", { name: label });
        expect(button).toHaveAttribute("aria-disabled", "true");
        expect(button).toHaveAccessibleDescription(/whole namespace/);
        await userEvent.click(button);
      }
      expect(decideSuggestions).not.toHaveBeenCalled();
      const name = action === "accept kind" ? /^Accept 1:/ : action === "reject link" ? /^Reject 2:/ : /^Reject all 2/;
      await userEvent.click(row.getByRole("button", { name }));
      await waitFor(() =>
        expect(decideSuggestions).toHaveBeenCalledWith(
          { org: "acme", namespace: "team" },
          action === "accept kind" ? [a] : action === "reject link" ? [b] : [a, b],
          action === "accept kind" ? "accept" : "reject",
        ),
      );
    },
  );

  // Fails if a role below writer can press a decision, or is not told why.
  it("keeps the decisions unavailable below writer, with the reason", async () => {
    vi.mocked(listSuggestions).mockResolvedValue(page([kind("k1", "decisions/db")]));
    seed("viewer");
    render(<SuggestionsPanel />);
    const accept = await screen.findByRole("button", { name: /^Accept 1/ });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription(/writer/i);
    await userEvent.click(accept);
    expect(decideSuggestions).not.toHaveBeenCalled();
  });

  // Fails if a second decision can start while one runs, or the row deciding is not marked
  // busy.
  it("marks the row busy and holds every decision while one runs", async () => {
    let answer: (r: SuggestionDecided[]) => void = () => {};
    vi.mocked(listSuggestions).mockResolvedValue(page([kind("k1", "decisions/db"), kind("k2", "decisions/cache")]));
    vi.mocked(decideSuggestions).mockReturnValueOnce(new Promise((r) => (answer = r)));
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(
      await screen.findByRole("button", { name: /^Accept 1: decision \(decided\), for decisions\/db/ }),
    );
    expect(screen.getByRole("region", { name: /^decisions\/db/ })).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("region", { name: /^decisions\/cache/ })).not.toHaveAttribute("aria-busy");
    for (const b of screen.getAllByRole("button", { name: /^(Accept|Reject)/ })) expect(b).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: MINE })).toBeDisabled();
    await act(async () => answer([decided("k1")]));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^Accept 1: .* for decisions\/cache$/ })).toBeEnabled(),
    );
  });

  // Fails if a decision can start while Load more reads: the decision's read of the first
  // page would race the page after it and list a suggestion twice.
  it("holds every decision while Load more reads", async () => {
    let more: (p: SuggestionsPage) => void = () => {};
    vi.mocked(listSuggestions)
      .mockResolvedValueOnce(page([kind("k1", "decisions/db")], { next_cursor: "c-2" }))
      .mockReturnValueOnce(new Promise((r) => (more = r)));
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    for (const b of screen.getAllByRole("button", { name: /^(Accept|Reject)/ })) expect(b).toBeDisabled();
    await act(async () => more(page([kind("k2", "decisions/cache")])));
    await waitFor(() => {
      for (const b of screen.getAllByRole("button", { name: /^(Accept|Reject)/ })) expect(b).toBeEnabled();
    });
    expect(screen.getAllByRole("heading", { level: 4 })).toHaveLength(2);
  });

  // Fails if a left id shows its code, or its words lose the memory and the suggestion it
  // names; a link refused to a narrowed token reads its own words.
  it("words each id a decision left, never its code", async () => {
    const items = [
      kind("k1", "decisions/db"),
      link("l1", "decisions/db"),
      link("l2", "decisions/db", { relation: "supersedes", target_key: "decisions/old" }),
      kind("k2", "decisions/db", { suggested_kind: "hypothesis", suggested_status: "" }),
    ];
    vi.mocked(listSuggestions).mockResolvedValue(page(items));
    vi.mocked(decideSuggestions).mockResolvedValue([
      decided("k1", "not_permitted"),
      decided("l1", "not_permitted"),
      decided("l2", "not_permitted"),
      decided("k2", "brand_new_code"),
    ]);
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Accept all 4 for decisions/db" }));
    expect(
      await screen.findByText("decisions/db: decision (decided): Only its writer can set this kind"),
    ).toBeVisible();
    expect(screen.getByText("decisions/db: rests on assumption/pg: This token cannot add links here")).toBeVisible();
    expect(
      screen.getByText(
        "decisions/db: replaces decisions/old: This token cannot add links here, or you may not retire the older decision alone",
      ),
    ).toBeVisible();
    expect(screen.getByText("decisions/db: hypothesis: Reload and try again")).toBeVisible();
    expect(document.body).not.toHaveTextContent(/not_permitted|brand_new_code/);
    expect(live()).toMatch(/^Accepted 0 suggestions; 4 not applied: only its writer can set this kind, /);
    // Nothing was decided: the counts are not read again.
    expect(useStore.getState().reviewDecisions).toBe(0);
  });

  // Fails if a code shows in place of its words, in the not-applied list or the live line.
  it.each(Object.entries(CODE_WORDS))("words %s, never the code", async (code, words) => {
    vi.mocked(listSuggestions).mockResolvedValue(page([kind("k1", "decisions/db")]));
    vi.mocked(decideSuggestions).mockResolvedValue([decided("k1", code)]);
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: /^Accept 1/ }));
    expect(await screen.findByText(`decisions/db: decision (decided): ${words}`)).toBeVisible();
    expect(live()).toBe(resultLine("accept", 0, [words]));
  });

  // Fails if a replica a release behind, met mid-upgrade by a decision or by the read after
  // it, reads as a missing thing instead of the older server's line, or the list goes.
  it("says the older server's line when a decision or its read meets one", async () => {
    const older = new ApiError({ status: 404, code: "UNKNOWN_OP" });
    vi.mocked(listSuggestions)
      .mockResolvedValueOnce(page([kind("k1", "decisions/db")]))
      .mockRejectedValue(older);
    vi.mocked(decideSuggestions).mockRejectedValue(older);
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: /^Accept 1/ }));
    await waitFor(() => expect(screen.getAllByText(UNKNOWN)).toHaveLength(2));
    expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
    expect(screen.getByRole("heading", { level: 4, name: /^decisions\/db/ })).toBeVisible();
    expect(screen.queryByText(new RegExp(`^${NOT_READ}`))).toBeNull();
  });

  // Fails if focus is lost when a row's last suggestion leaves, or when the list empties.
  it("moves focus to the next row's heading, then to the empty line", async () => {
    const a = kind("k1", "decisions/db");
    const b = kind("k2", "decisions/cache");
    vi.mocked(listSuggestions)
      .mockResolvedValueOnce(page([a, b]))
      .mockResolvedValueOnce(page([b]))
      .mockResolvedValue(page([]));
    vi.mocked(decideSuggestions)
      .mockResolvedValueOnce([decided("k1")])
      .mockResolvedValueOnce([decided("k2")]);
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: /^Accept 1: .* for decisions\/db$/ }));
    await waitFor(() => expect(screen.getByRole("heading", { level: 4, name: /^decisions\/cache/ })).toHaveFocus());
    await userEvent.click(screen.getByRole("button", { name: /^Accept 1: .* for decisions\/cache$/ }));
    await waitFor(() => expect(screen.getByText(EMPTY)).toHaveFocus());
  });

  // Fails if a decision on a row that Load more listed reads back only the first page, which
  // drops that row's neighbours and sends focus to a row on the first page.
  it("reads the loaded pages again after a decision, and keeps focus beside the row", async () => {
    const a = kind("k1", "decisions/db");
    const b = kind("k2", "decisions/cache");
    const c = kind("k3", "decisions/queue");
    vi.mocked(listSuggestions)
      .mockResolvedValueOnce(page([a], { next_cursor: "c-2" }))
      .mockResolvedValueOnce(page([b, c]))
      .mockResolvedValueOnce(page([a], { next_cursor: "c-2" }))
      .mockResolvedValueOnce(page([c]));
    vi.mocked(decideSuggestions).mockResolvedValue([decided("k2")]);
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await userEvent.click(await screen.findByRole("button", { name: /^Accept 1: .* for decisions\/cache$/ }));
    await waitFor(() => expect(screen.getByRole("heading", { level: 4, name: /^decisions\/queue/ })).toHaveFocus());
    expect(screen.getAllByRole("heading", { level: 4 }).map((h) => h.textContent)).toEqual([
      "decisions/db text of decisions/db",
      "decisions/queue text of decisions/queue",
    ]);
    const calls = vi.mocked(listSuggestions).mock.calls.map((call) => call[1]);
    expect(calls[2]).toMatchObject({ limit: 50, fresh: true, cursor: undefined });
    expect(calls[3]).toMatchObject({ limit: 49, fresh: true, cursor: "c-2" });
  });

  // Fails if focus is lost when a decision leaves no row listed while the list goes on.
  it("moves focus to Load more when a decision leaves no row but more to read", async () => {
    vi.mocked(listSuggestions)
      .mockResolvedValueOnce(page([kind("k1", "decisions/db")]))
      .mockResolvedValue(page([], { hidden: 500, next_cursor: "c-2" }));
    vi.mocked(decideSuggestions).mockResolvedValue([decided("k1")]);
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: /^Accept 1/ }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Load more" })).toHaveFocus());
    expect(screen.queryByText(EMPTY)).toBeNull();
  });

  // Fails if focus is lost when a decision leaves no row while the list goes on and the read
  // after it fails, which shows Retry in place of Load more.
  it("moves focus to Retry when that read fails", async () => {
    vi.mocked(listSuggestions)
      .mockResolvedValueOnce(page([kind("k1", "decisions/db")], { next_cursor: "c-2" }))
      .mockRejectedValue(new ApiError({ status: 500, code: "INTERNAL", message: "boom" }));
    vi.mocked(decideSuggestions).mockResolvedValue([decided("k1")]);
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: /^Accept 1/ }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Retry" })).toHaveFocus());
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  // Fails if the filter is not sent, or another filter's page is kept.
  it("sends From my sessions as mine", async () => {
    vi.mocked(listSuggestions).mockResolvedValue(page([kind("k1", "decisions/db")]));
    seed("viewer");
    render(<SuggestionsPanel />);
    await screen.findByRole("heading", { level: 4 });
    expect(vi.mocked(listSuggestions).mock.calls[0][1]).toMatchObject({ mine: false, limit: 50 });
    vi.mocked(listSuggestions).mockResolvedValue(page([]));
    await userEvent.click(screen.getByRole("checkbox", { name: MINE }));
    expect(await screen.findByText(EMPTY)).toBeVisible();
    expect(vi.mocked(listSuggestions).mock.calls.at(-1)?.[1]).toMatchObject({ mine: true, limit: 50 });
  });

  // Fails if a decision's not-applied lines or its failure stay above the list a filter
  // change reads, which they no longer describe.
  it("drops a decision's lines when the filter changes", async () => {
    vi.mocked(listSuggestions).mockImplementation(async (_scope, { mine }) =>
      page([mine ? kind("k2", "decisions/cache") : kind("k1", "decisions/db")]),
    );
    vi.mocked(decideSuggestions)
      .mockResolvedValueOnce([decided("k1", "expired")])
      .mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    seed("writer");
    render(<SuggestionsPanel />);
    const left = "decisions/db: decision (decided): Expired";
    await userEvent.click(await screen.findByRole("button", { name: /^Accept 1: .* for decisions\/db$/ }));
    expect(await screen.findByText(left)).toBeVisible();
    await userEvent.click(screen.getByRole("checkbox", { name: MINE }));
    await screen.findByRole("heading", { level: 4, name: /^decisions\/cache/ });
    expect(screen.queryByText(left)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /^Accept 1: .* for decisions\/cache$/ }));
    expect(await screen.findByText(UNKNOWN)).toBeVisible();
    await userEvent.click(screen.getByRole("checkbox", { name: MINE }));
    await screen.findByRole("heading", { level: 4, name: /^decisions\/db/ });
    expect(screen.queryByText(UNKNOWN)).toBeNull();
  });

  // Fails if the list shows no loading state, or a server a release behind, which does not
  // serve the op, reads as a failure.
  it("shows a skeleton while it reads, and says when the server does not serve suggestions", async () => {
    vi.mocked(listSuggestions).mockReturnValueOnce(new Promise(() => {}));
    seed("viewer");
    const first = render(<SuggestionsPanel />);
    expect(await screen.findByRole("status", { name: LOADING })).toBeInTheDocument();
    expect(screen.getByText(INTRO)).toBeVisible();
    first.unmount();
    vi.mocked(listSuggestions).mockRejectedValue(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    render(<SuggestionsPanel />);
    expect(await screen.findByText(UNKNOWN)).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails if a failed first read has no Retry, or Retry does not read again.
  it("says a failed read, and Retry reads again", async () => {
    vi.mocked(listSuggestions)
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL", message: "boom" }))
      .mockResolvedValue(page([]));
    seed("viewer");
    render(<SuggestionsPanel />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load suggestions");
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(EMPTY)).toBeVisible();
    expect(listSuggestions).toHaveBeenCalledTimes(2);
  });

  // Fails if Load more does not send the cursor, drops what was listed, or a failed page
  // takes the list away.
  it("reads the next page after the list, and keeps the list when that read fails", async () => {
    vi.mocked(listSuggestions)
      .mockResolvedValueOnce(page([kind("k1", "decisions/db")], { next_cursor: "c-2" }))
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL", message: "boom" }))
      .mockResolvedValue(page([kind("k2", "decisions/cache")]));
    seed("viewer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText(new RegExp(`^${NOT_READ}`))).toBeVisible();
    expect(screen.getByRole("heading", { level: 4, name: /^decisions\/db/ })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByRole("heading", { level: 4, name: /^decisions\/cache/ });
    expect(screen.getByRole("heading", { level: 4, name: /^decisions\/db/ })).toBeVisible();
    expect(vi.mocked(listSuggestions).mock.calls[2][1]).toMatchObject({ cursor: "c-2", fresh: false });
  });

  // Fails if why suggestions are paused is not said in the plugins' words, or an unknown
  // reason says nothing.
  it.each([
    ["cost_cap", PAUSED.cost_cap],
    ["off", PAUSED.off],
    ["a_newer_reason", "Suggestions are paused."],
  ])("says suggestions are paused for %s", async (reason, words) => {
    vi.mocked(listSuggestions).mockResolvedValue(page([], { paused_reason: reason }));
    seed("viewer");
    render(<SuggestionsPanel />);
    expect(await screen.findByText(words)).toBeVisible();
    // The panel hears of the change requests' empty list in an effect, a render after the paused sentence shows.
    expect(await screen.findByText(EMPTY)).toBeVisible();
  });

  // Fails if the suggestions not shown are not counted, the line blames the reader's access
  // alone for those whose memory changed, or "more" is said with nothing listed.
  it("counts the suggestions that name a memory the caller cannot read or that changed", async () => {
    vi.mocked(listSuggestions).mockResolvedValue(page([], { hidden: 2 }));
    seed("viewer");
    const first = render(<SuggestionsPanel />);
    expect(await screen.findByText("2 suggestions name memories you cannot read or that changed since.")).toBeVisible();
    first.unmount();
    vi.mocked(listSuggestions).mockResolvedValue(page([kind("k1", "decisions/db")], { hidden: 1 }));
    render(<SuggestionsPanel />);
    expect(await screen.findByText(hiddenLine(1, true))).toHaveTextContent(
      "1 more suggestion names a memory you cannot read or that changed since.",
    );
  });

  // Fails if a page that showed none of what it read says nothing waits while the list goes
  // on, or offers no Load more.
  it("says nothing waits only when the list has ended", async () => {
    vi.mocked(listSuggestions).mockResolvedValue(page([], { hidden: 500, next_cursor: "c-2" }));
    seed("viewer");
    render(<SuggestionsPanel />);
    expect(await screen.findByRole("button", { name: "Load more" })).toBeVisible();
    expect(screen.getByText(hiddenLine(500, false))).toBeVisible();
    // Either text: the panel shows the first until it hears the change requests' list is empty.
    expect(screen.queryByText(NONE)).toBeNull();
    expect(screen.queryByText(EMPTY)).toBeNull();
  });
});

const asked = (key: string, texts = ["new text"]): ChangeRequest => ({
  memory_id: `m-${key}`,
  memory_key: key,
  current: { value: "old text", version_text: "1" },
  suggestions: texts.map((value) => ({
    fingerprint: `f-${value}`,
    action: "text",
    value,
    asked: 1,
    agents: 1,
    asked_at: "2026-12-02T09:00:00",
  })),
  may_decide: true,
});
const cards = (list: ChangeRequest[], next_cursor = "", total = list.length) => ({ cards: list, total, next_cursor });

describe("the changes agents ask for", () => {
  // Fails if the changes do not lead the tab, the two halves share a heading level with
  // what they hold, or the tab says nothing waits while a change does.
  it("leads the tab, over the kinds and links Loom suggested", async () => {
    vi.mocked(listChangeRequests).mockResolvedValue(cards([asked("deploy/freeze")]));
    vi.mocked(listSuggestions).mockResolvedValue(page([]));
    seed("writer");
    const { container } = render(<SuggestionsPanel />);
    await screen.findByRole("heading", { level: 3, name: "deploy/freeze" });
    expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual([CHANGES, HEADING]);
    expect(await screen.findByText(NONE)).toBeVisible();
    expect(screen.queryByText(EMPTY)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the first half shows while it is empty, or on a server that lacks the op.
  it.each([
    ["none wait", () => vi.mocked(listChangeRequests).mockResolvedValue(cards([]))],
    [
      "the server lacks the op",
      () => vi.mocked(listChangeRequests).mockRejectedValue(new ApiError({ status: 404, message: "Not Found" })),
    ],
  ])("is left out when %s", async (_case, answer) => {
    answer();
    vi.mocked(listSuggestions).mockResolvedValue(page([]));
    seed("writer");
    render(<SuggestionsPanel />);
    expect(await screen.findByText(EMPTY)).toBeVisible();
    expect(screen.queryByRole("heading", { name: CHANGES })).toBeNull();
    expect(screen.queryByText(CHANGES_LOADING)).toBeNull();
  });

  // Fails if a half that cannot be read takes the other with it, or Retry reads both.
  it("one half fails, the other stays", async () => {
    vi.mocked(listChangeRequests).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    vi.mocked(listSuggestions).mockResolvedValue(page([kind("k1", "decisions/db")]));
    seed("writer");
    render(<SuggestionsPanel />);
    expect(await screen.findByText(`Couldn't load ${CHANGES_THINGS}`)).toBeVisible();
    expect(await screen.findByRole("heading", { level: 4, name: /^decisions\/db/ })).toBeVisible();
    vi.mocked(listChangeRequests).mockResolvedValue(cards([asked("deploy/freeze")]));
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("heading", { level: 3, name: "deploy/freeze" })).toBeVisible();
    expect(listSuggestions).toHaveBeenCalledTimes(1);
    cleanup();

    vi.mocked(listSuggestions).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    render(<SuggestionsPanel />);
    expect(await screen.findByText("Couldn't load suggestions")).toBeVisible();
    expect(screen.getByRole("heading", { level: 3, name: "deploy/freeze" })).toBeVisible();
  });

  // Fails if the focus falls to the page after a decision, or the counts are not read again.
  it("after the last card the focus is on the second heading", async () => {
    const [a, b] = [asked("deploy/freeze", ["one", "two"]), asked("deploy/hosts")];
    vi.mocked(listChangeRequests)
      .mockResolvedValueOnce(cards([a, b]))
      .mockResolvedValueOnce(cards([asked("deploy/freeze", ["two"]), b]))
      .mockResolvedValueOnce(cards([b]))
      .mockResolvedValue(cards([]));
    vi.mocked(listSuggestions).mockResolvedValue(page([kind("k1", "decisions/db")]));
    seed("writer");
    render(<SuggestionsPanel />);
    const heading = (name: string) => screen.getByRole("heading", { level: 3, name });
    // The card still holds a change: the focus stays on it.
    await userEvent.click(await screen.findByRole("button", { name: "Accept change 1 for deploy/freeze" }));
    await waitFor(() => expect(heading("deploy/freeze")).toHaveFocus());
    expect(vi.mocked(listChangeRequests).mock.lastCall?.[1]).toMatchObject({ fresh: true });
    expect(useStore.getState().reviewDecisions).toBe(1);
    await userEvent.click(screen.getByRole("button", { name: "Reject for deploy/freeze" }));
    await waitFor(() => expect(heading("deploy/hosts")).toHaveFocus());
    expect(useStore.getState().reviewDecisions).toBe(2);
    await userEvent.click(screen.getByRole("button", { name: "Accept for deploy/hosts" }));
    await waitFor(() => expect(screen.getByRole("heading", { level: 2, name: HEADING })).toHaveFocus());
    expect(screen.queryByRole("heading", { name: CHANGES })).toBeNull();
    expect(useStore.getState().reviewDecisions).toBe(3);
  });

  it("after the last card of the tab the focus is on the empty line", async () => {
    vi.mocked(listChangeRequests)
      .mockResolvedValueOnce(cards([asked("deploy/freeze")]))
      .mockResolvedValue(cards([]));
    vi.mocked(listSuggestions).mockResolvedValue(page([]));
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Accept for deploy/freeze" }));
    await waitFor(() => expect(screen.getByText(EMPTY)).toHaveFocus());
  });

  // Fails if a decided card stays, or takes the focus or the count with it, when the list
  // cannot be read again, or if Retry says nothing waits before the server does.
  it("drops the decided change when the list cannot be read again", async () => {
    let answer = (_page: ReturnType<typeof cards>) => {};
    vi.mocked(listChangeRequests)
      .mockResolvedValueOnce(cards([asked("deploy/freeze")]))
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }))
      .mockReturnValue(new Promise((resolve) => (answer = resolve)));
    vi.mocked(listSuggestions).mockResolvedValue(page([]));
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Accept for deploy/freeze" }));
    await waitFor(() => expect(screen.getByRole("heading", { level: 2, name: CHANGES })).toHaveFocus());
    expect(screen.queryByRole("heading", { level: 3, name: "deploy/freeze" })).toBeNull();
    expect(useStore.getState().reviewDecisions).toBe(1);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(CHANGES_LOADING)).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2, name: CHANGES })).toBeVisible();
    expect(screen.queryByText(EMPTY)).toBeNull();
    act(() => answer(cards([])));
    expect(await screen.findByText(EMPTY)).toBeVisible();
    expect(screen.queryByRole("heading", { name: CHANGES })).toBeNull();
  });

  // Fails if the next page replaces the list, lists a card twice, or drops the focus when
  // the last page removes the button.
  it("reads the next page after the list", async () => {
    vi.mocked(listChangeRequests)
      .mockResolvedValueOnce(cards([asked("a"), asked("b")], "c-2", 3))
      .mockResolvedValue(cards([asked("b"), asked("c")], "", 3));
    vi.mocked(listSuggestions).mockResolvedValue(page([]));
    seed("writer");
    render(<SuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() => expect(screen.getByRole("heading", { level: 3, name: "c" })).toHaveFocus());
    expect(vi.mocked(listChangeRequests).mock.lastCall?.[1]).toMatchObject({ cursor: "c-2" });
    expect(screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual(["a", "b", "c"]);
  });

  // Fails if a list that holds fewer memories than wait ends with no sign of the rest, or
  // says so before its last page or of a list that holds them all.
  it("says more wait after the last page of a list that holds fewer than wait", async () => {
    vi.mocked(listChangeRequests)
      .mockResolvedValueOnce({ ...cards([asked("a")], "c-2", 2), truncated: true })
      .mockResolvedValue({ ...cards([asked("b")], "", 2), truncated: true });
    vi.mocked(listSuggestions).mockResolvedValue(page([]));
    seed("writer");
    render(<SuggestionsPanel />);
    await screen.findByRole("heading", { level: 3, name: "a" });
    expect(screen.queryByText(MORE_WAIT)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText(MORE_WAIT)).toBeVisible();
    cleanup();

    vi.mocked(listChangeRequests)
      .mockReset()
      .mockResolvedValue(cards([asked("a")]));
    render(<SuggestionsPanel />);
    await screen.findByRole("heading", { level: 3, name: "a" });
    expect(screen.queryByText(MORE_WAIT)).toBeNull();
  });

  // Fails if a card stays after the person made its change in the memory drawer.
  it("reads the list and the counts again after a write in the drawer", async () => {
    vi.mocked(listChangeRequests)
      .mockResolvedValueOnce(cards([asked("deploy/freeze")]))
      .mockResolvedValue(cards([]));
    vi.mocked(listSuggestions).mockResolvedValue(page([]));
    seed("writer");
    render(<SuggestionsPanel />);
    await screen.findByRole("heading", { level: 3, name: "deploy/freeze" });
    act(() => useStore.getState().bumpMemoriesVersion());
    expect(await screen.findByText(EMPTY)).toBeVisible();
    expect(useStore.getState().reviewDecisions).toBe(1);
  });
});
