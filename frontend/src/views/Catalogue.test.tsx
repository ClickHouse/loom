// The Library's Catalogue tab over a fake `fetch`: its opening line for a viewer and a
// namespace admin, in every state, what each sees of the same catalogue and what each read
// asks for, what an admin whose `lint` the server ignored is told and offered, the empty
// state's words and Show Sources for each answer of who adds a source, the reads again on
// Refresh and after an Edit card dialog closes, a failed read with its request id, a server
// without the op, every page read through `next.cursor`, and the read again after a move of
// a card's mode advice is applied, and a composite read's card left to the Composite reads
// section. The pages are the server-written answers of catalog.fixture.json.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CARD_FIELDS, type CatalogCard, type KnowledgeCatalogOutput } from "../api/catalog";
import fixture from "../api/catalog.fixture.json";
import type { PlaceNoun } from "../lib/knowledgeSources";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, within } from "../test/rtl";
import { Catalogue, CATALOGUE_CUT, type WhoAdds } from "./Catalogue";

// The dialog has its own tests: here it only has to open and close.
vi.mock("../flows/SourceCardDialog", () => ({
  SourceCardDialog: ({ name, onClose }: { name: string; onClose: () => void }) => (
    <div role="dialog" aria-label={`Edit card: ${name}`}>
      <button type="button" onClick={onClose}>
        Close
      </button>
    </div>
  ),
}));

// The section reads its own list and has its own tests: here it only has to be rendered,
// with Add from file, which stands for its changes, when the tab gives it an admin.
vi.mock("./CatalogueComposites", () => ({
  CatalogueComposites: ({ admin }: { admin: boolean }) => (
    <section aria-label="Composite reads">{admin && <button type="button">Add from file</button>}</section>
  ),
}));

const ADMIN: KnowledgeCatalogOutput = fixture.admin;
const COMPOSITE: CatalogCard = fixture.composite;
const LIVE: CatalogCard = fixture.live;
const VIEWER: KnowledgeCatalogOutput = fixture.viewer;
const EMPTY: KnowledgeCatalogOutput = { sources: [], repository_sets: [], pushed_sets: [], summary: [], next: null };
// Answers with no source's card: only repository document sets, only pushed sets, only a
// live registration or only a composite read.
const SETS_ONLY: KnowledgeCatalogOutput = { ...EMPTY, repository_sets: ADMIN.repository_sets };
const PUSHED_ONLY: KnowledgeCatalogOutput = { ...EMPTY, pushed_sets: ADMIN.pushed_sets };
const LIVE_ONLY: KnowledgeCatalogOutput = { ...EMPTY, sources: [LIVE] };
const COMPOSITE_ONLY: KnowledgeCatalogOutput = { ...EMPTY, sources: [COMPOSITE] };
// The answer to a caller who asked for lint and whom the server does not take as the
// namespace's admin: a viewer's cards, with `lint` in `ignored_args`.
const LINT_IGNORED: KnowledgeCatalogOutput = { ...VIEWER, ignored_args: ["lint"] };
// What an admin whose `lint` the server ignored is told, in a namespace and a collection:
// of lint findings on a tab with a source's card, else of the admin actions.
const lintAdminOnly = (noun: PlaceNoun) =>
  `Lint findings show only to an admin of this ${noun}, and this read did not confirm you as one. Refresh to ask again.`;
const actionsAdminOnly = (noun: PlaceNoun) =>
  `This read did not confirm you as an admin of this ${noun}, so the admin actions are hidden. Refresh to ask again.`;
const WAIT = { timeout: 5000 };
// The opening line, and the sentences it adds for an admin whose cards carry spend, rate and
// lint findings.
const INTRO =
  "Each source has a card here that says what the source holds and how current it is. Agents read the catalogue, including each source's example questions, to choose where to look before they search.";
const adminIntro = (noun: PlaceNoun) =>
  `${INTRO} You administer this ${noun}, so the cards also show spend over the last 30 days, upstream rate and lint findings. On a source's card, Edit card… changes it.`;
// Every part a card shows, the contract included: what each read of the tab names.
const ALL = [...CARD_FIELDS];

// Each call's answer in order; the last answers every later call. An applied move's update
// is taken as sent.
let answers: Array<() => Response | Promise<Response>>;
const UPDATE = "/v1/knowledge.source.update";
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  if (path === UPDATE) return Response.json({ name: "runbooks" });
  if (path !== "/v1/knowledge.catalog") throw new Error(`unexpected call: ${path}`);
  const next = (answers.length > 1 ? answers.shift() : answers[0]) ?? page(EMPTY);
  return next();
});
const page = (body: KnowledgeCatalogOutput) => () => Response.json(body);
/** The bodies sent, without the label the client puts on every call. */
const sent = () =>
  fetchMock.mock.calls.map(([, init]) => {
    const { consumer: _label, ...body } = JSON.parse(init.body) as Record<string, unknown>;
    return body;
  });

const onApplied = vi.fn();
const onAbsent = vi.fn();
const onShowSources = vi.fn();
const show = (admin: boolean, whoAdds: WhoAdds = null, noun: PlaceNoun = "namespace") =>
  render(
    <main>
      <Catalogue
        org="acme"
        namespace="eng"
        admin={admin}
        noun={noun}
        whoAdds={whoAdds}
        onShowSources={onShowSources}
        onApplied={onApplied}
        onAbsent={onAbsent}
      />
    </main>,
  );

beforeEach(() => vi.stubGlobal("fetch", fetchMock));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("the Catalogue tab", () => {
  // Fails when a viewer's tab shows an admin's spend, rate or lint, or asks for lint, or a
  // mirrored item the viewer may not read shows.
  it("shows a viewer the cards without spend, rate or lint", async () => {
    answers = [page(VIEWER)];
    const { baseElement } = show(false);
    expect(await screen.findByRole("region", { name: "runbooks" }, WAIT)).toBeInTheDocument();
    expect(screen.queryByText(/Last 30 days/)).toBeNull();
    expect(screen.queryByText(/^Rate:/)).toBeNull();
    expect(screen.queryByRole("list", { name: "Lint findings" })).toBeNull();
    expect(screen.queryByText("p", { exact: true })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit card…" })).toBeNull();
    expect(sent()).toEqual([{ org: "acme", namespace: "eng", fields: ALL, lint: false }]);
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when the tab does not open with what the catalogue is, draws it as a heading or
  // names the wrong place, or tells a viewer, or an admin whose tab has no source's card,
  // about spend, rate, lint findings or Edit card.
  it.each([
    ["a viewer, with sources", false, VIEWER, "namespace", false],
    ["a viewer, with no source", false, EMPTY, "namespace", false],
    ["an admin, with sources", true, ADMIN, "namespace", true],
    ["an admin, with no source", true, EMPTY, "namespace", false],
    ["an admin, with only repository document sets", true, SETS_ONLY, "namespace", false],
    ["an admin, with only pushed sets", true, PUSHED_ONLY, "namespace", false],
    ["an admin, with only a live registration", true, LIVE_ONLY, "namespace", false],
    ["an admin, with only a composite read", true, COMPOSITE_ONLY, "namespace", false],
    ["a collection's admin", true, ADMIN, "collection", true],
  ] as const)("says what the catalogue is to %s", async (_who, admin, answer, noun, adminLine) => {
    answers = [page(answer)];
    const { baseElement } = show(admin, null, noun);
    expect(await screen.findByRole("button", { name: "Refresh" }, WAIT)).toBeInTheDocument();
    const intro = screen.getByText(adminLine ? adminIntro(noun) : INTRO);
    expect(intro).toBeVisible();
    expect(intro.tagName).toBe("P");
    expect(screen.queryByRole("heading", { name: /Each source has a card/ })).toBeNull();
    if (!adminLine) expect(screen.queryByText(/You administer/)).toBeNull();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when the opening line waits for the read's answer or leaves with a failed read, or
  // an admin is told what their cards show before any card is read.
  it("says what the catalogue is while it reads and after a failed read", async () => {
    answers = [() => new Promise<Response>(() => {})];
    show(true);
    expect(screen.getByText(INTRO)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    cleanup();
    answers = [() => Response.json({ detail: "boom" }, { status: 500, headers: { "X-Request-Id": "req-123" } })];
    show(true);
    expect(await screen.findByText(/req-123/, {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText(INTRO)).toBeVisible();
  });

  // Fails when an admin's tab leaves out the spend, rate or lint the answer carries, or
  // does not ask for lint.
  it("shows an admin the spend, rate and lint the answer carries", async () => {
    answers = [page(ADMIN)];
    const { baseElement } = show(true);
    const card = await screen.findByRole("region", { name: "runbooks" }, WAIT);
    expect(within(card).getByText(/Last 30 days: \$0\.42 embedding/)).toBeInTheDocument();
    expect(within(card).getByText(/^Rate:/)).toBeInTheDocument();
    expect(within(card).getByRole("list", { name: "Lint findings" })).toHaveTextContent("missing_limits");
    expect(within(card).getByRole("button", { name: "Edit card…" })).toBeInTheDocument();
    expect(screen.getByText("p", { exact: true })).toBeInTheDocument();
    expect(sent()).toEqual([{ org: "acme", namespace: "eng", fields: ALL, lint: true }]);
    expect(screen.queryByText(/^Lint findings show only/)).toBeNull();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when the empty state names the operation instead of the step in words, offers Show
  // Sources to a reader the Sources tab offers no Add a source, words an instruction while
  // adding is turned off, or makes Show Sources a second primary on the Library page.
  it.each([
    ["you", "Add a source from the Sources tab.", true],
    ["others", "The namespace's writers and admins add sources.", false],
    [null, null, false],
  ] as const)("says how a source is added when there is none (who adds: %s)", async (whoAdds, line, offered) => {
    answers = [page(EMPTY)];
    const { baseElement } = show(false, whoAdds);
    expect(await screen.findByText("No source in this namespace", {}, WAIT)).toBeInTheDocument();
    if (line) expect(screen.getByText(line)).toBeVisible();
    for (const other of ["Add a source from the Sources tab.", "The namespace's writers and admins add sources."])
      if (other !== line) expect(screen.queryByText(other)).toBeNull();
    expect(screen.queryByText(/knowledge\.source\.add/)).toBeNull();
    const button = screen.queryByRole("button", { name: "Show Sources" });
    expect(!!button).toBe(offered);
    if (button) {
      expect(button.className).toMatch(/secondary/);
      await userEvent.click(button);
      expect(onShowSources).toHaveBeenCalledTimes(1);
    }
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when Refresh, or a closed Edit card dialog, does not read the catalogue again.
  it("reads again on Refresh and when the Edit card dialog closes", async () => {
    answers = [page(ADMIN)];
    const user = userEvent.setup();
    show(true);
    const card = await screen.findByRole("region", { name: "runbooks" }, WAIT);
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    await user.click(within(card).getByRole("button", { name: "Edit card…" }));
    const dialog = await screen.findByRole("dialog", { name: "Edit card: runbooks" }, WAIT);
    await user.click(within(dialog).getByRole("button", { name: "Close" }));
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // Fails when an applied move does not read the tab again or tell the page, or the card
  // still shows the advice the server cleared, or another card's part is lost in the read,
  // or the focus leaves with the panel rather than staying on the card's name.
  it("reads again once a move of a card's advice is applied, and the move is gone", async () => {
    const [runbooks, ...rest] = ADMIN.sources;
    answers = [page(ADMIN), page({ ...ADMIN, sources: [{ ...runbooks, mode_advice: null }, ...rest] })];
    const user = userEvent.setup();
    show(true);
    const card = await screen.findByRole("region", { name: "runbooks" }, WAIT);
    await user.click(within(card).getByRole("button", { name: "Apply" }));
    await user.click(within(card).getByRole("button", { name: "Confirm" }));
    await vi.waitFor(() => expect(within(card).queryByRole("heading", { name: "Mode advice" })).toBeNull());
    const calls = fetchMock.mock.calls.map(([path]) => path);
    expect(calls).toEqual(["/v1/knowledge.catalog", UPDATE, "/v1/knowledge.catalog"]);
    expect(onApplied).toHaveBeenCalledTimes(1);
    expect(sent()[1]).toEqual({
      org: "acme",
      namespace: "eng",
      name: "runbooks",
      modes: { documents: runbooks.mode_advice?.moves[0].to },
    });
    expect(within(card).getByText(/^Rate:/)).toBeInTheDocument();
    expect(within(card).getByRole("heading", { name: "runbooks" })).toHaveFocus();
  });

  // Fails when a failed read hides its request id or shows an empty catalogue.
  it("shows a failed read with its request id", async () => {
    answers = [() => Response.json({ detail: "boom" }, { status: 500, headers: { "X-Request-Id": "req-123" } })];
    show(true);
    expect(await screen.findByText(/req-123/, {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByText("No source in this namespace")).toBeNull();
    expect(onAbsent).not.toHaveBeenCalled();
  });

  // Fails when a server without the op shows an error in place of dropping the tab.
  it("calls onAbsent for a server without the op", async () => {
    answers = [() => Response.json({ detail: { code: "UNKNOWN_OP" } }, { status: 404 })];
    show(false);
    await vi.waitFor(() => expect(onAbsent).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when a cut answer's next page is not read with its cursor, or a card the second
  // page continues shows twice.
  it("reads every page through next.cursor", async () => {
    const header = {
      ...ADMIN.sources[0],
      continued: true,
      items: [{ ...ADMIN.sources[0].items[0], key: "folder:more", name: "More runbooks" }],
    };
    answers = [page({ ...ADMIN, next: { arguments: { cursor: "c2" } } }), page({ ...EMPTY, sources: [header] })];
    show(true);
    expect(await screen.findByText("More runbooks", {}, WAIT)).toBeInTheDocument();
    expect(screen.getAllByRole("region", { name: "runbooks" })).toHaveLength(1);
    expect(sent()).toEqual([
      { org: "acme", namespace: "eng", fields: ALL, lint: true },
      { org: "acme", namespace: "eng", fields: ALL, lint: true, cursor: "c2" },
    ]);
    expect(screen.queryByText(CATALOGUE_CUT, { exact: false })).toBeNull();
  });

  // Fails when an approved composite read renders as a card in the grid as well as in its
  // own section.
  it("leaves a composite read's card to the Composite reads section", async () => {
    answers = [page({ ...VIEWER, sources: [...VIEWER.sources, COMPOSITE] })];
    show(false);
    expect(await screen.findByRole("region", { name: "runbooks" }, WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: COMPOSITE.name })).toBeNull();
    expect(screen.getAllByRole("region", { name: "Composite reads" })).toHaveLength(1);
  });

  // Fails when a namespace whose only card is a composite read loses its empty line.
  it("shows the empty line when the only card is a composite read", async () => {
    answers = [page(COMPOSITE_ONLY)];
    show(true);
    expect(await screen.findByText("No source in this namespace", {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: COMPOSITE.name })).toBeNull();
    expect(screen.getByRole("region", { name: "Composite reads" })).toBeInTheDocument();
  });

  // Fails when an admin is not told that lint findings show only to an admin, or a viewer
  // is, or an admin is told the admin actions are hidden as well, or an admin whose answer
  // came without lint is told about spend, rate, lint findings or Edit card.
  it.each(["namespace", "collection"] as const)("says when the server ignored lint (%s)", async (noun) => {
    answers = [page(LINT_IGNORED)];
    const { baseElement } = show(true, null, noun);
    expect(await screen.findByRole("region", { name: "runbooks" }, WAIT)).toBeInTheDocument();
    expect(screen.getByText(lintAdminOnly(noun))).toBeVisible();
    expect(screen.queryByText(actionsAdminOnly(noun))).toBeNull();
    expect(screen.getByText(INTRO)).toBeVisible();
    expect(screen.queryByText(/You administer/)).toBeNull();
    expect(sent()).toEqual([{ org: "acme", namespace: "eng", fields: ALL, lint: true }]);
    expect(await axeViolations(baseElement)).toEqual([]);
    cleanup();
    answers = [page(LINT_IGNORED)];
    show(false, null, noun);
    expect(await screen.findByRole("region", { name: "runbooks" }, WAIT)).toBeInTheDocument();
    expect(screen.queryByText(lintAdminOnly(noun))).toBeNull();
  });

  // Fails when Edit card shows on a source's card to an admin whose answer came without
  // lint, a caller whose save of a card the server refuses, or is missing from a source's
  // card when the answer carries lint.
  it.each([
    ["shows", "carries lint", ADMIN, true],
    ["hides", "came without lint", LINT_IGNORED, false],
  ] as const)("%s an admin's Edit card when the answer %s", async (_does, _answer, answer, offered) => {
    answers = [page(answer)];
    show(true);
    const card = await screen.findByRole("region", { name: "runbooks" }, WAIT);
    expect(!!within(card).queryByRole("button", { name: "Edit card…" })).toBe(offered);
    const sourceCards = answer.sources.filter((c) => c.type === "source").length;
    expect(screen.queryAllByRole("button", { name: "Edit card…" })).toHaveLength(offered ? sourceCards : 0);
  });

  // Fails when an admin is told that lint findings show only to an admin on a tab with no
  // source's card, the only card that carries them, or is not told that the admin actions
  // are hidden, or a viewer is.
  it.each([
    ["no card", EMPTY],
    ["only repository document sets", SETS_ONLY],
    ["only pushed sets", PUSHED_ONLY],
    ["only a live registration", LIVE_ONLY],
  ] as const)(
    "names the admin actions, not lint, when the server ignored it on a tab with %s",
    async (_tab, answer) => {
      answers = [page({ ...answer, ignored_args: ["lint"] })];
      show(true);
      expect(await screen.findByRole("button", { name: "Refresh" }, WAIT)).toBeInTheDocument();
      expect(screen.getByText(actionsAdminOnly("namespace"))).toBeVisible();
      expect(screen.queryByText(/^Lint findings show only/)).toBeNull();
      expect(screen.queryByText(/You administer/)).toBeNull();
      cleanup();
      answers = [page({ ...answer, ignored_args: ["lint"] })];
      show(false);
      expect(await screen.findByRole("button", { name: "Refresh" }, WAIT)).toBeInTheDocument();
      expect(screen.queryByText(actionsAdminOnly("namespace"))).toBeNull();
    },
  );

  // Fails when an admin whose answer came without lint, on a tab whose only card is a
  // composite read, is not told why the composite reads' changes are hidden, is told about
  // lint findings, or is offered those changes, or a viewer is shown either notice.
  it.each(["namespace", "collection"] as const)(
    "says the admin actions are hidden on a composite-only tab (%s)",
    async (noun) => {
      answers = [page({ ...COMPOSITE_ONLY, ignored_args: ["lint"] })];
      const { baseElement } = show(true, null, noun);
      const section = await screen.findByRole("region", { name: "Composite reads" }, WAIT);
      expect(await screen.findByText(actionsAdminOnly(noun), {}, WAIT)).toBeVisible();
      expect(screen.queryByText(lintAdminOnly(noun))).toBeNull();
      expect(within(section).queryByRole("button", { name: "Add from file" })).toBeNull();
      expect(await axeViolations(baseElement)).toEqual([]);
      cleanup();
      answers = [page({ ...COMPOSITE_ONLY, ignored_args: ["lint"] })];
      show(false, null, noun);
      expect(await screen.findByRole("region", { name: "Composite reads" }, WAIT)).toBeInTheDocument();
      expect(screen.queryByText(actionsAdminOnly(noun))).toBeNull();
      expect(screen.queryByText(lintAdminOnly(noun))).toBeNull();
    },
  );

  // Fails when the Composite reads section offers its changes (Add from file, Approve,
  // Discard this version, Remove), which need the admin role, to an admin whose answer came
  // without lint, or withholds them when the answer carries lint.
  it.each([
    ["offers", "carries lint", ADMIN, true],
    ["withholds", "came without lint", LINT_IGNORED, false],
  ] as const)("%s the composite reads' changes when an admin's answer %s", async (_does, _answer, answer, offered) => {
    answers = [page(answer)];
    show(true);
    const section = await screen.findByRole("region", { name: "Composite reads" }, WAIT);
    expect(!!within(section).queryByRole("button", { name: "Add from file" })).toBe(offered);
  });
});
