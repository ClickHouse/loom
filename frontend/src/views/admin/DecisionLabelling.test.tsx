import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, listCollections, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { decisionLabel, decisionSample, type GoldDecision, type LabelItem } from "../../api/decisionStrata";
import { getKnowledge, type KnowledgeDocument } from "../../api/knowledge";
import { listReviewQueue } from "../../api/reviewQueue";
import { listSuites } from "../../api/suites";
import { ConfirmViewport } from "../../components/ConfirmDialog";
import { ToastViewport } from "../../components/Toast";
import { invalidateSharedCollections } from "../../lib/collectionPlaces";
import { LABELLING_ABSENT } from "../../lib/decisionStrataWords";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import {
  labelItem,
  labels,
  NO_SAMPLE_DRAWN,
  NO_TASK,
  originFigures,
  progress,
  REPORTED,
  sample,
  figure,
} from "../../test/decisionStrata";
import {
  ADJUDICATOR_SEAT,
  BOTH_IN,
  CHANGED,
  CLOSED,
  HIDDEN_LINE,
  LOST,
  MARK_AGAIN,
  REPINNED,
  SELECT_FIRST,
  STALE,
} from "./DecisionLabelForm";
import { NONE_LEFT, SETS_RANGE } from "./DecisionLabelling";
import { TASK_OPEN } from "./DecisionSample";
import { Suites } from "./Suites";

// Regression suites' Decision labelling tab. These fail when a writer below admin reads a
// suite or reaches the admin's controls, when the tab reads the header's namespace on a
// collection or drops it on the way to Sample mode, when a span is sent in UTF-16 units,
// relative to the wrong text or with the document's words, when a label names another
// revision than the one each of its marks was made in, when a pointer, a give back or an
// adjudication goes astray, when a refusal or a failed read of the list clears the draft or
// lands nowhere, when a navigation, another document or another tab drops unsaved edits without asking, or
// when the admin's draw, report and close say or send the wrong thing. The tab never
// reads a mined decision.

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listCollections: vi.fn(),
}));
vi.mock("../../api/suites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/suites")>()),
  listSuites: vi.fn(),
  getSuite: vi.fn(),
}));
vi.mock("../../api/decisionStrata", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/decisionStrata")>()),
  decisionSample: vi.fn(),
  decisionLabel: vi.fn(),
}));
vi.mock("../../api/knowledge", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledge")>()),
  getKnowledge: vi.fn(),
}));
vi.mock("../../api/reviewQueue", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reviewQueue")>()),
  listReviewQueue: vi.fn(),
}));

const HOME = "/admin/suites?suites_tab=decision_labelling";
const ADMIN_REASON = "Needs admin on team. An admin of it can grant that.";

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
      authed: true,
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
      deniedNamespace: null,
      view: "admin:suites",
    });
  });
}

const at = (address: string) => window.history.replaceState(null, "", address);

const page = () =>
  render(
    <>
      <Suites />
      <ConfirmViewport />
      <ToastViewport />
    </>,
  );

// The meeting's two turns; the second starts with an emoji, one code point and two UTF-16
// units. Its stored turns come in two pages, the second its turns alone, as the form asks.
const TURNS = [
  { speaker: "Ana", text: "We pick the blue plan." },
  { speaker: "Ben", text: "🎉 We ship on Friday." },
];
const NOTES_TEXT = "Intro line.\n\nWe ship on Friday.";

function meetingPage(cursor: string | undefined, text = TURNS): KnowledgeDocument {
  let start = 0;
  const turns = text.map((t, i) => {
    const end = start + Array.from(t.text).length;
    const turn = { turn_id: i + 1, speaker: t.speaker, char_start: start, char_end: end };
    start = end;
    return turn;
  });
  const page = { found: true, source_uri: "meet://weekly-planning" };
  if (cursor)
    return { ...page, discussion: { turns: turns.slice(1), next_turns_cursor: null } } as unknown as KnowledgeDocument;
  return {
    ...page,
    content: text.map((t) => t.text).join(""),
    revision: 3,
    discussion: { turns: turns.slice(0, 1), next_turns_cursor: "c2" },
  } as unknown as KnowledgeDocument;
}

const NOTES_DOC = {
  found: true,
  source_uri: "doc://launch-notes",
  content: NOTES_TEXT,
  revision: 1,
  discussion: null,
} as unknown as KnowledgeDocument;

const MEETING = labelItem();
const NOTES = labelItem({
  item_id: "i-2",
  origin: "document",
  source_uri: "doc://launch-notes",
  revision: 1,
  turns: 0,
});

const refusal = (status: number, reason: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status, code: status === 503 ? "OVERLOADED" : "CONFLICT", detail: { reason, ...detail } });

/** A server of the writer's labels: what the writer holds, and what each action does to it. */
let held: LabelItem[] = [];
function serve() {
  vi.mocked(decisionLabel).mockImplementation(async (_scope, action, opts = {}) => {
    if (action === "list") return labels(held);
    if (action === "claim") {
      held = [MEETING, NOTES];
      return labels(held);
    }
    if (action === "release") {
      held = [];
      return labels([]);
    }
    const item = held.find((i) => i.item_id === opts.itemId) ?? MEETING;
    if (action === "get") return labels([item]);
    const saved: LabelItem = {
      ...item,
      label: opts.decisions ?? [],
      label_version: item.label_version + 1,
      state: "labelled",
    };
    held = held.map((i) => (i.item_id === saved.item_id ? saved : i));
    return labels([saved]);
  });
}

const calls = (action: string) => vi.mocked(decisionLabel).mock.calls.filter((c) => c[1] === action);
const lastCall = (action: string) => calls(action).at(-1);

type User = ReturnType<typeof userEvent.setup>;

/** The label form of `uri`, opened from its set's row with the keyboard. */
async function openForm(user: User, uri = "meet://weekly-planning") {
  const button = await screen.findByRole("button", { name: `Label ${uri}` });
  button.focus();
  await user.keyboard("{Enter}");
  return screen.findByRole("region", { name: uri });
}

const passage = (name: string) => screen.findByRole("group", { name });

/** `control` pressed from the keyboard. */
async function press(user: User, control: HTMLElement) {
  control.focus();
  await user.keyboard("{Enter}");
}

/** Characters [from, to) of the text area selected, as Shift and the arrow keys leave it. */
function select(area: HTMLElement, from: number, to: number) {
  (area as HTMLTextAreaElement).setSelectionRange(from, to);
  fireEvent.select(area);
}

/** A draft of one decision: turn 1 supports it. */
async function draft(user: User) {
  await openForm(user);
  await press(user, within(await passage("Turn 1 · Ana")).getByRole("button", { name: "Supports" }));
  expect(screen.getByRole("button", { name: "Remove Turn 1" })).toBeInTheDocument();
}

/** That draft, which also points to "ship" in the second paragraph of doc://launch-notes. */
async function draftWithPointer(user: User) {
  await draft(user);
  fireEvent.click(screen.getByLabelText("Same decision as…"));
  fireEvent.click(within(screen.getByRole("dialog")).getByText("doc://launch-notes"));
  const other = await screen.findByRole("list", { name: "Passages of doc://launch-notes" });
  const second = await within(other).findByRole("group", { name: "Paragraph 2" });
  await user.click(within(second).getByRole("button", { name: "Mark text" }));
  // "ship" in the second paragraph, which starts at code point 13 of the document.
  select(within(second).getByRole("textbox", { name: "Text of paragraph 2" }), 3, 7);
  await user.click(within(second).getByRole("button", { name: "Same decision here" }));
}

const saveButton = () => screen.getByRole("button", { name: /^(Save|Adjudicate)$/ });
const draftKept = () => expect(screen.getByRole("button", { name: "Remove Turn 1" })).toBeInTheDocument();

beforeEach(() => {
  resetNamespaceRoleCache();
  invalidateSharedCollections();
  held = [];
  vi.mocked(decisionLabel).mockReset();
  vi.mocked(decisionSample).mockReset();
  vi.mocked(listSuites).mockReset();
  vi.mocked(listReviewQueue).mockReset();
  vi.mocked(listCollections).mockResolvedValue({
    collections: [{ namespace: "col-handbook", parent: "", personal: false, role: "viewer", title: "Handbook" }],
    next_cursor: null,
  });
  vi.mocked(getKnowledge).mockReset();
  vi.mocked(getKnowledge).mockImplementation(async (_at, uri, opts = {}) =>
    uri === "doc://launch-notes" ? NOTES_DOC : meetingPage(opts.turnsCursor),
  );
  serve();
  seed("writer");
  at(HOME);
});
afterEach(() => {
  cleanup();
  at("/");
});

describe("Decision labelling, writer", () => {
  it("a writer arriving on the tab reads only its own part, with Suites, Report and Close unavailable", async () => {
    const { container } = page();
    expect(await screen.findByRole("button", { name: "Take sets" })).toBeInTheDocument();
    const suites = screen.getByRole("tab", { name: "Suites" });
    expect(suites).toHaveAttribute("aria-disabled", "true");
    expect(suites).toHaveAccessibleDescription(ADMIN_REASON);
    for (const name of ["Report", "Close task"]) {
      const control = screen.getByRole("button", { name });
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(ADMIN_REASON);
    }
    expect(listSuites).not.toHaveBeenCalled();
    expect(decisionSample).not.toHaveBeenCalled();
    expect(vi.mocked(decisionLabel).mock.calls).toEqual([
      [expect.objectContaining({ namespace: "team" }), "list", expect.objectContaining({ itemKind: "labelling" })],
    ]);
    expect(lastCall("list")?.[2]?.taskId).toBeUndefined();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("with no open sample says who draws one and offers no Take", async () => {
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    page();
    expect(await screen.findByText("No sample is open. An admin of team draws one.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Take sets" })).toBeNull();
    const draw = screen.getByRole("button", { name: "Draw a sample" });
    expect(draw).toHaveAccessibleDescription(ADMIN_REASON);
  });

  it("says once that the server lacks the op, and offers nothing", async () => {
    vi.mocked(decisionLabel).mockRejectedValue(
      new ApiError({ status: 404, code: "UNKNOWN_OP", message: "no such op" }),
    );
    page();
    expect(await screen.findByText(LABELLING_ABSENT)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Take sets" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("a claimed set lists all its documents, and Give back asks, then releases the whole set", async () => {
    const user = userEvent.setup();
    page();
    await user.click(await screen.findByRole("button", { name: "Take sets" }));
    expect(lastCall("claim")?.[2]).toMatchObject({ itemKind: "labelling", count: 1, taskId: "t-1" });
    const sets = await screen.findByRole("list", { name: "Your sets" });
    expect(within(sets).getByRole("heading", { name: "Set 1" })).toBeInTheDocument();
    expect(within(sets).getByText("meet://weekly-planning")).toBeInTheDocument();
    expect(within(sets).getByText("doc://launch-notes")).toBeInTheDocument();

    await user.click(within(sets).getByRole("button", { name: "Give back" }));
    const ask = await screen.findByRole("dialog", { name: "Give back this set?" });
    expect(ask).toHaveTextContent("Your labels in it stop counting.");
    await user.click(within(ask).getByRole("button", { name: "Cancel" }));
    expect(calls("release")).toHaveLength(0);
    await user.click(within(sets).getByRole("button", { name: "Give back" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Give back" }));
    await screen.findByText("You hold no set to label.");
    expect(lastCall("release")?.[2]).toMatchObject({ itemId: "i-1", taskId: "t-1" });
  });

  it("says when nothing is left to take", async () => {
    vi.mocked(decisionLabel).mockImplementation(async (_s, action) =>
      action === "claim" ? labels([], { none_left: true }) : labels([]),
    );
    const user = userEvent.setup();
    page();
    await user.clear(await screen.findByRole("spinbutton", { name: "Sets" }));
    await user.type(screen.getByRole("spinbutton", { name: "Sets" }), "3");
    await user.click(screen.getByRole("button", { name: "Take sets" }));
    expect(await screen.findByText(NONE_LEFT)).toBeInTheDocument();
    expect(lastCall("claim")?.[2]).toMatchObject({ count: 3 });
  });

  it("a Sets count out of range shows the field's error and claims nothing", async () => {
    const user = userEvent.setup();
    page();
    const field = await screen.findByRole("spinbutton", { name: "Sets" });
    for (const typed of ["50", "0", "2.5"]) {
      await user.clear(field);
      await user.type(field, typed);
      await user.click(screen.getByRole("button", { name: "Take sets" }));
      expect(field).toHaveAttribute("aria-invalid", "true");
      expect(field).toHaveAccessibleDescription(SETS_RANGE);
    }
    expect(calls("claim")).toHaveLength(0);
    await user.clear(field);
    await user.type(field, "10");
    expect(field).not.toHaveAttribute("aria-invalid");
    await user.click(screen.getByRole("button", { name: "Take sets" }));
    await waitFor(() => expect(lastCall("claim")?.[2]).toMatchObject({ count: 10 }));
  });

  it("one decision built with the keyboard alone sends turn-relative spans in code points, and no words", async () => {
    held = [MEETING, NOTES];
    const user = userEvent.setup();
    const { container } = page();
    await openForm(user);
    // Both pages of the stored turns were read, of the current document with its hidden
    // passages, the text the server counts spans in; the second page asks for its turns
    // alone, not the text again.
    expect(vi.mocked(getKnowledge).mock.calls.map((c) => c[2]?.turnsCursor)).toEqual([undefined, "c2"]);
    expect(vi.mocked(getKnowledge).mock.calls.map((c) => c[2]?.fields)).toEqual([undefined, ["discussion"]]);
    for (const [, , opts] of vi.mocked(getKnowledge).mock.calls)
      expect(opts).toMatchObject({ includeTurns: true, includeHidden: true });
    const ana = await passage("Turn 1 · Ana");
    await press(user, within(ana).getByRole("button", { name: "Supports" }));
    await press(user, within(ana).getByRole("button", { name: "Decided by this speaker" }));

    const ben = screen.getByRole("group", { name: "Turn 2 · Ben" });
    const mark = within(ben).getByRole("button", { name: "Mark text" });
    await press(user, mark);
    expect(mark).toHaveAttribute("aria-expanded", "true");
    const add = within(ben).getByRole("button", { name: "Add as support" });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(add).toHaveAccessibleDescription(SELECT_FIRST);
    const area = within(ben).getByRole("textbox", { name: "Text of turn 2 · Ben" });
    area.focus();
    // "ship" after the emoji: UTF-16 units 6 to 10, code points 5 to 9.
    select(area, 6, 10);
    expect(add).not.toHaveAttribute("aria-disabled");
    await press(user, add);
    expect(screen.getByText("Turn 2, characters 5–9")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);

    await press(user, saveButton());
    await waitFor(() => expect(calls("label")).toHaveLength(1));
    const [scope, , opts] = lastCall("label")!;
    expect(scope).toMatchObject({ namespace: "team" });
    expect(opts).toMatchObject({ taskId: "t-1", itemId: "i-1", ifVersion: 0 });
    // The revision the item's `get` answered, which its text was read at.
    expect(opts?.revisions).toEqual({ "i-1": 3 });
    expect(opts?.decisions).toEqual([
      {
        ref: "d1",
        support: [
          { turn: 1, start: -1, end: -1 },
          { turn: 2, start: 5, end: 9 },
        ],
        maker: { turn: 1, start: -1, end: -1 },
        same_as: [],
      },
    ]);
    expect(JSON.stringify(opts?.decisions)).not.toMatch(/ship|blue/);
    // Labellers label blind: no decision read.
    expect(listReviewQueue).not.toHaveBeenCalled();
    expect(await screen.findByText("Label saved.")).toBeInTheDocument();
  });

  it("a same-decision pointer to an unlabelled document of the set is sent, with a due date", async () => {
    held = [MEETING, NOTES];
    const user = userEvent.setup();
    page();
    await draftWithPointer(user);
    fireEvent.change(screen.getByLabelText("Due date"), { target: { value: "2026-12-04" } });
    await user.click(saveButton());
    await waitFor(() => expect(calls("label")).toHaveLength(1));
    expect(lastCall("label")?.[2]?.decisions).toEqual([
      {
        ref: "d1",
        support: [{ turn: 1, start: -1, end: -1 }],
        due: "2026-12-04",
        same_as: [{ item_id: "i-2", span: { turn: 0, start: 16, end: 20 } }],
      },
    ]);
    // The item's revision and that of the document the pointer names, as the list read it.
    expect(lastCall("label")?.[2]?.revisions).toEqual({ "i-1": 3, "i-2": 1 });
  });

  it("two decisions are sent as d1 and d2 in row order, each with its own marks", async () => {
    held = [MEETING];
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(screen.getByRole("button", { name: "Add decision" }));
    const second = screen.getByRole("group", { name: "Decision 2" });
    expect(within(second).getByRole("button", { name: "Marks go here" })).toHaveAttribute("aria-pressed", "true");
    const ben = await passage("Turn 2 · Ben");
    await user.click(within(ben).getByRole("button", { name: "Owner is this speaker" }));
    // A decision with no place it is stated is kept on its row, unsent.
    await user.click(saveButton());
    expect(within(second).getByText("Decision 2: mark where the document states it.")).toBeInTheDocument();
    expect(calls("label")).toHaveLength(0);
    await user.click(within(ben).getByRole("button", { name: "Supports" }));
    await user.click(saveButton());
    await waitFor(() => expect(calls("label")).toHaveLength(1));
    expect(lastCall("label")?.[2]?.decisions).toEqual([
      { ref: "d1", support: [{ turn: 1, start: -1, end: -1 }], same_as: [] },
      {
        ref: "d2",
        support: [{ turn: 2, start: -1, end: -1 }],
        owner: { turn: 2, start: -1, end: -1 },
        same_as: [],
      },
    ]);
  });

  it("a document without turns is labelled in the text a read serves, without the passages agents don't read", async () => {
    // The stored text holds a passage agents don't read, and one a read serves dimmed; a
    // read without `includeHidden` leaves the first out, with the separator before it.
    const stored = "Intro line.\n\nHidden notes.\n\nSlide notes.\n\nWe ship on Friday.";
    const served = "Intro line.\n\nSlide notes.\n\nWe ship on Friday.";
    const hiddenAt = (start: number, end: number, excluded: boolean) => ({
      passage_sha256: excluded ? "a1" : "a2",
      reason: excluded ? "low_contrast" : "hidden_slide",
      label: excluded ? "[hidden in the original: white text]" : "[hidden in the original: hidden slide]",
      place: "paragraph 2",
      start,
      end,
      excluded,
    });
    vi.mocked(getKnowledge).mockImplementation(async (_at, _uri, opts = {}) => ({
      ...NOTES_DOC,
      ...(opts.includeHidden
        ? { content: stored, hidden_passages: [hiddenAt(13, 26, true), hiddenAt(28, 40, false)] }
        : { content: served, hidden_passages: [hiddenAt(13, 25, false)] }),
    }));
    held = [NOTES];
    const user = userEvent.setup();
    const { container } = page();
    const form = await openForm(user, "doc://launch-notes");
    expect(vi.mocked(getKnowledge).mock.calls.at(-1)?.[2]).not.toHaveProperty("includeHidden");
    expect(within(form).queryByText(/Hidden notes/)).toBeNull();
    // The passage the read serves is marked as the Documents page marks it, and says so.
    expect(within(form).getByText(HIDDEN_LINE)).toBeInTheDocument();
    const slide = within(await passage("Paragraph 2")).getByTitle("[hidden in the original: hidden slide]");
    expect(slide).toHaveTextContent("Slide notes.");
    expect(slide.className).not.toContain("line-through");
    expect(await axeViolations(container)).toEqual([]);
    const third = await passage("Paragraph 3");
    await user.click(within(third).getByRole("button", { name: "Mark text" }));
    select(within(third).getByRole("textbox", { name: "Text of paragraph 3" }), 3, 7);
    await user.click(within(third).getByRole("button", { name: "Add as support" }));
    await user.click(saveButton());
    await waitFor(() => expect(calls("label")).toHaveLength(1));
    // "ship" starts at code point 3 of a paragraph that starts at 27 of the served text.
    expect(served.slice(30, 34)).toBe("ship");
    expect(lastCall("label")?.[2]?.decisions).toEqual([
      { ref: "d1", support: [{ turn: 0, start: 30, end: 34 }], same_as: [] },
    ]);
  });

  it("the adjudication view shows both labels and sends the final list", async () => {
    const first: GoldDecision[] = [{ ref: "d1", support: [{ turn: 1, start: -1, end: -1 }], same_as: [] }];
    const second: GoldDecision[] = [
      { ref: "d1", support: [{ turn: 2, start: 5, end: 9 }], maker: { turn: 2, start: -1, end: -1 }, same_as: [] },
    ];
    held = [labelItem({ state: "needs_adjudication", other_labels: [first, second] })];
    const user = userEvent.setup();
    page();
    await openForm(user);
    expect(screen.getByRole("region", { name: "Label 1" })).toHaveTextContent("Supported by Turn 1.");
    expect(screen.getByRole("region", { name: "Label 2" })).toHaveTextContent(
      "Supported by Turn 2, characters 5–9. Decided by Turn 2's speaker.",
    );
    await user.click(within(await passage("Turn 1 · Ana")).getByRole("button", { name: "Supports" }));
    await user.click(screen.getByRole("button", { name: "Adjudicate" }));
    await waitFor(() => expect(calls("adjudicate")).toHaveLength(1));
    expect(calls("label")).toHaveLength(0);
    expect(lastCall("adjudicate")?.[2]).toMatchObject({
      itemId: "i-1",
      decisions: [{ ref: "d1", support: [{ turn: 1, start: -1, end: -1 }], same_as: [] }],
    });
  });
});

describe("Decision labelling, refusals keep the draft", () => {
  beforeEach(() => {
    held = [MEETING, NOTES];
  });

  const refuseLabel = (e: ApiError) => {
    const base = vi.mocked(decisionLabel).getMockImplementation()!;
    vi.mocked(decisionLabel).mockImplementation(async (scope, action, opts) => {
      if (action === "label") throw e;
      return base(scope, action, opts);
    });
  };

  it("invalid_labels puts each line on its decision's row, and the rest above the rows", async () => {
    refuseLabel(
      refusal(422, "invalid_labels", {
        lines: ["gold d1: characters 40-90 are outside turn 7", "the label holds too many decisions"],
      }),
    );
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(saveButton());
    const row = screen.getByRole("group", { name: "Decision 1" });
    expect(await within(row).findByText("Decision 1: characters 40-90 are outside turn 7")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("the label holds too many decisions");
    draftKept();
  });

  it("stale offers Reload, which shows the saved label and takes its version for the next Save", async () => {
    let refused = false;
    const base = vi.mocked(decisionLabel).getMockImplementation()!;
    const savedElsewhere: GoldDecision[] = [{ ref: "d1", support: [{ turn: 2, start: -1, end: -1 }], same_as: [] }];
    vi.mocked(decisionLabel).mockImplementation(async (scope, action, opts) => {
      if (action === "label" && !refused) {
        refused = true;
        throw refusal(409, "stale");
      }
      if (action === "get" && refused) return labels([{ ...MEETING, label: savedElsewhere, label_version: 4 }]);
      return base(scope, action, opts);
    });
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(saveButton());
    expect(await screen.findByText(STALE)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Reload" }));
    expect(await screen.findByRole("region", { name: "Your saved label" })).toHaveTextContent("Supported by Turn 2.");
    draftKept();
    await user.click(saveButton());
    await waitFor(() => expect(calls("label")).toHaveLength(2));
    expect(lastCall("label")?.[2]).toMatchObject({
      ifVersion: 4,
      decisions: [{ ref: "d1", support: [{ turn: 1, start: -1, end: -1 }], same_as: [] }],
    });
  });

  it("item_changed after a read pinned the document again offers Read it again, which keeps the draft to mark again", async () => {
    let refused = false;
    const base = vi.mocked(decisionLabel).getMockImplementation()!;
    vi.mocked(decisionLabel).mockImplementation(async (scope, action, opts) => {
      if (action === "label" && !refused) {
        refused = true;
        throw refusal(409, "item_changed", { revisions: { "i-1": 4 } });
      }
      // The server pinned the item at the revision the document now holds.
      if (action === "get" && refused) return labels([{ ...MEETING, revision: 4 }]);
      return base(scope, action, opts);
    });
    vi.mocked(getKnowledge).mockImplementation(async (_at, _uri, opts = {}) => ({
      ...meetingPage(opts.turnsCursor),
      revision: refused ? 4 : 3,
    }));
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(saveButton());
    expect(await screen.findByText(REPINNED, { selector: "[role=alert] *" })).toBeInTheDocument();
    expect(screen.queryByText(CHANGED)).toBeNull();
    expect(saveButton()).toHaveAccessibleDescription(REPINNED);
    await user.click(screen.getByRole("button", { name: "Read it again" }));
    // The mark counts characters of the text before the change: it is marked again first.
    const row = screen.getByRole("group", { name: "Decision 1" });
    expect(
      await within(row).findByText(
        "Decision 1: Turn 1 (marked before this document changed): remove it and mark the passage again.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(REPINNED)).toBeNull();
    expect(saveButton()).toHaveAccessibleDescription(MARK_AGAIN);
    draftKept();
    await press(user, within(await passage("Turn 1 · Ana")).getByRole("button", { name: "Supports" }));
    await waitFor(() => expect(saveButton()).not.toHaveAttribute("aria-disabled"));
    expect(within(row).queryByText(/marked before/)).toBeNull();
    await user.click(saveButton());
    await waitFor(() => expect(calls("label")).toHaveLength(2));
    expect(lastCall("label")?.[2]).toMatchObject({
      revisions: { "i-1": 4 },
      decisions: [{ ref: "d1", support: [{ turn: 1, start: -1, end: -1 }], same_as: [] }],
    });
  });

  // Fails if a mark whose passage moved keeps Save shut with no word of what clears it, or
  // shows the words that now sit at its old characters.
  it("a mark whose passage moved in the text read again is removed and its passage marked again", async () => {
    let refused = false;
    const base = vi.mocked(decisionLabel).getMockImplementation()!;
    vi.mocked(decisionLabel).mockImplementation(async (scope, action, opts) => {
      if (action === "label" && !refused) {
        refused = true;
        throw refusal(409, "item_changed", { revisions: { "i-1": 4 } });
      }
      if (action === "get" && refused) return labels([{ ...MEETING, revision: 4 }]);
      return base(scope, action, opts);
    });
    // At revision 4 the second turn gains words before "ship".
    const moved = [TURNS[0], { speaker: "Ben", text: "🎉 Then we ship on Friday." }];
    vi.mocked(getKnowledge).mockImplementation(async (_at, _uri, opts = {}) =>
      refused ? { ...meetingPage(opts.turnsCursor, moved), revision: 4 } : meetingPage(opts.turnsCursor),
    );
    const user = userEvent.setup();
    page();
    await openForm(user);
    const ben = await passage("Turn 2 · Ben");
    await user.click(within(ben).getByRole("button", { name: "Mark text" }));
    const area = () => within(ben).getByRole("textbox", { name: "Text of turn 2 · Ben" });
    // "ship" after the emoji: UTF-16 units 6 to 10, code points 5 to 9.
    select(area(), 6, 10);
    await user.click(within(ben).getByRole("button", { name: "Add as support" }));
    const row = screen.getByRole("group", { name: "Decision 1" });
    const old = () => within(row).getByText("Turn 2, characters 5–9").closest("li")!;
    expect(within(old()).getByText("ship")).toBeInTheDocument();
    await user.click(saveButton());
    await user.click(await screen.findByRole("button", { name: "Read it again" }));
    const line =
      "Decision 1: Turn 2, characters 5–9 (marked before this document changed): remove it and mark the passage again.";
    expect(await within(row).findByText(line)).toBeInTheDocument();
    // Its characters now hold other words, which are not shown as the mark's.
    expect(old().querySelector("q")).toBeNull();
    // The text read again takes a new selection: "ship" at code points 10 to 14.
    await waitFor(() => expect(area()).toHaveValue("🎉 Then we ship on Friday."));
    expect(within(ben).getByRole("button", { name: "Add as support" })).toHaveAttribute("aria-disabled", "true");
    select(area(), 11, 15);
    await user.click(within(ben).getByRole("button", { name: "Add as support" }));
    expect(within(row).getByText("Turn 2, characters 10–14")).toBeInTheDocument();
    // The old mark stays beside the new one, and Save with it, until it is removed.
    expect(within(row).getByText(line)).toBeInTheDocument();
    expect(saveButton()).toHaveAccessibleDescription(MARK_AGAIN);
    await user.click(within(row).getByRole("button", { name: "Remove Turn 2, characters 5–9" }));
    expect(within(row).queryByText(line)).toBeNull();
    await waitFor(() => expect(saveButton()).not.toHaveAttribute("aria-disabled"));
    await user.click(saveButton());
    await waitFor(() => expect(calls("label")).toHaveLength(2));
    expect(lastCall("label")?.[2]).toMatchObject({
      revisions: { "i-1": 4 },
      decisions: [{ ref: "d1", support: [{ turn: 2, start: 10, end: 14 }], same_as: [] }],
    });
  });

  /** A label server that refuses the first label: the launch notes are pinned at revision
   *  2, which the document now holds. */
  const repinNotes = () => {
    let refused = false;
    const base = vi.mocked(decisionLabel).getMockImplementation()!;
    vi.mocked(decisionLabel).mockImplementation(async (scope, action, opts) => {
      if (action === "label" && !refused) {
        refused = true;
        throw refusal(409, "item_changed", { revisions: { "i-2": 2 } });
      }
      return base(scope, action, opts);
    });
    vi.mocked(getKnowledge).mockImplementation(async (_at, uri, opts = {}) =>
      uri === "doc://launch-notes" ? { ...NOTES_DOC, revision: refused ? 2 : 1 } : meetingPage(opts.turnsCursor),
    );
  };
  const POINTER_STALE =
    "Decision 1: Characters 16–20 of doc://launch-notes (marked before that document changed): remove it, then pick the document under Same decision as… and mark the passage again.";

  /** "ship" in the launch notes' second paragraph pointed to again. */
  async function pointAgain(user: User) {
    const other = await screen.findByRole("list", { name: "Passages of doc://launch-notes" });
    const second = await within(other).findByRole("group", { name: "Paragraph 2" });
    await user.click(within(second).getByRole("button", { name: "Mark text" }));
    select(within(second).getByRole("textbox", { name: "Text of paragraph 2" }), 3, 7);
    await user.click(within(second).getByRole("button", { name: "Same decision here" }));
  }

  it("item_changed naming the pointed document's revision has its pointer marked again in the text read again", async () => {
    repinNotes();
    const user = userEvent.setup();
    page();
    await draftWithPointer(user);
    await user.click(saveButton());
    expect(await screen.findByText(REPINNED, { selector: "[role=alert] *" })).toBeInTheDocument();
    const row = screen.getByRole("group", { name: "Decision 1" });
    expect(within(row).getByText(POINTER_STALE)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Read it again" }));
    await waitFor(() => expect(saveButton()).toHaveAccessibleDescription(MARK_AGAIN));
    await pointAgain(user);
    await waitFor(() => expect(saveButton()).not.toHaveAttribute("aria-disabled"));
    expect(within(row).queryByText(POINTER_STALE)).toBeNull();
    await user.click(saveButton());
    await waitFor(() => expect(calls("label")).toHaveLength(2));
    expect(lastCall("label")?.[2]?.revisions).toEqual({ "i-1": 3, "i-2": 2 });
    expect(lastCall("label")?.[2]?.decisions?.[0]?.same_as).toEqual([
      { item_id: "i-2", span: { turn: 0, start: 16, end: 20 } },
    ]);
  });

  it("a pointer to a document pinned again that is no longer the one opened is never sent at the new revision unmarked", async () => {
    repinNotes();
    const user = userEvent.setup();
    page();
    await draftWithPointer(user);
    fireEvent.click(screen.getByLabelText("Same decision as…"));
    fireEvent.click(within(screen.getByRole("dialog")).getByText("No other document"));
    await waitFor(() => expect(screen.queryByRole("list", { name: "Passages of doc://launch-notes" })).toBeNull());
    await user.click(saveButton());
    await screen.findByText(REPINNED, { selector: "[role=alert] *" });
    await user.click(screen.getByRole("button", { name: "Read it again" }));
    // Reading the form's own document again leaves the pointer counted in the old text.
    await waitFor(() => expect(saveButton()).toHaveAccessibleDescription(MARK_AGAIN));
    const row = screen.getByRole("group", { name: "Decision 1" });
    expect(within(row).getByText(POINTER_STALE)).toBeInTheDocument();
    expect(saveButton()).toHaveAttribute("aria-disabled", "true");
    await user.click(saveButton());
    expect(calls("label")).toHaveLength(1);
    fireEvent.click(screen.getByLabelText("Same decision as…"));
    fireEvent.click(within(screen.getByRole("dialog")).getByText("doc://launch-notes"));
    await pointAgain(user);
    await waitFor(() => expect(saveButton()).not.toHaveAttribute("aria-disabled"));
    await user.click(saveButton());
    await waitFor(() => expect(calls("label")).toHaveLength(2));
    expect(lastCall("label")?.[2]?.revisions).toEqual({ "i-1": 3, "i-2": 2 });
  });

  it("item_changed naming a changed pointed document puts its line on the row that points to it, and Save stays", async () => {
    refuseLabel(refusal(409, "item_changed", { items: ["i-2"] }));
    const user = userEvent.setup();
    page();
    await draftWithPointer(user);
    await user.click(saveButton());
    const row = screen.getByRole("group", { name: "Decision 1" });
    expect(
      await within(row).findByText(
        "Decision 1: doc://launch-notes changed after it was labelled; point to another document of the set.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(CHANGED)).toBeNull();
    expect(saveButton()).not.toHaveAttribute("aria-disabled");
    draftKept();
  });

  it("both_labelled turns Save unavailable with its line, and Give back stays", async () => {
    refuseLabel(refusal(409, "both_labelled"));
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(saveButton());
    expect(await screen.findByText(BOTH_IN, { selector: "[role=alert] *" })).toBeInTheDocument();
    expect(saveButton()).toHaveAttribute("aria-disabled", "true");
    expect(saveButton()).toHaveAccessibleDescription(BOTH_IN);
    const form = screen.getByRole("region", { name: "meet://weekly-planning" });
    expect(within(form).getByRole("button", { name: "Give back" })).not.toHaveAttribute("aria-disabled");
    draftKept();
  });

  it("an item whose two labels are both in opens with Save unavailable", async () => {
    held = [labelItem({ state: "needs_adjudication", label_version: 1 })];
    const user = userEvent.setup();
    page();
    await openForm(user);
    await waitFor(() => expect(saveButton()).toHaveAttribute("aria-disabled", "true"));
    expect(saveButton()).toHaveAccessibleDescription(BOTH_IN);
  });

  it("a failed Read it again says so above the form, with Retry", async () => {
    refuseLabel(refusal(409, "item_changed", { revisions: { "i-1": 4 } }));
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(saveButton());
    await screen.findByText(REPINNED, { selector: "[role=alert] *" });
    vi.mocked(getKnowledge).mockRejectedValueOnce(new ApiError({ status: 503, code: "OVERLOADED", message: "busy" }));
    await user.click(screen.getByRole("button", { name: "Read it again" }));
    expect(await screen.findByText(/^Couldn't read the document again:/)).toBeInTheDocument();
    draftKept();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByText(/^Couldn't read the document again:/)).toBeNull());
    draftKept();
  });

  it("an edit made while Read it again runs is kept over the saved label", async () => {
    // The document moved past the item's revision; the read again finds them level.
    let again = false;
    let release = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const base = vi.mocked(decisionLabel).getMockImplementation()!;
    vi.mocked(decisionLabel).mockImplementation(async (scope, action, opts) =>
      action === "get" && again ? labels([{ ...MEETING, revision: 4 }]) : base(scope, action, opts),
    );
    vi.mocked(getKnowledge).mockImplementation(async (_at, _uri, opts = {}) => {
      if (again) await gate;
      return { ...meetingPage(opts.turnsCursor), revision: 4 };
    });
    const user = userEvent.setup();
    page();
    await openForm(user);
    again = true;
    await user.click(await screen.findByRole("button", { name: "Read it again" }));
    // The passages stay on screen while the read runs, and take a mark.
    await press(user, within(await passage("Turn 1 · Ana")).getByRole("button", { name: "Supports" }));
    release();
    await waitFor(() => expect(screen.queryByRole("button", { name: "Read it again" })).toBeNull());
    draftKept();
  });

  it("a failed read of the list after Take sets keeps the sets and the open form's draft, with Retry", async () => {
    const user = userEvent.setup();
    page();
    await draft(user);
    const base = vi.mocked(decisionLabel).getMockImplementation()!;
    vi.mocked(decisionLabel).mockImplementation(async (scope, action, opts) => {
      if (action === "list") throw new ApiError({ status: 503, code: "OVERLOADED", message: "busy" });
      return base(scope, action, opts);
    });
    await user.click(screen.getByRole("button", { name: "Take sets" }));
    expect(await screen.findByText(/^Couldn't refresh the decision sample:/)).toBeInTheDocument();
    draftKept();
    expect(screen.getByRole("list", { name: "Your sets" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "meet://weekly-planning" })).toBeInTheDocument();
    vi.mocked(decisionLabel).mockImplementation(base);
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByText(/^Couldn't refresh the decision sample:/)).toBeNull());
    draftKept();
  });

  it("item_changed turns Save unavailable with its line, and Give back stays", async () => {
    refuseLabel(refusal(409, "item_changed"));
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(saveButton());
    expect(await screen.findByText(CHANGED, { selector: "[role=alert] *" })).toBeInTheDocument();
    expect(saveButton()).toHaveAttribute("aria-disabled", "true");
    expect(saveButton()).toHaveAccessibleDescription(CHANGED);
    const form = screen.getByRole("region", { name: "meet://weekly-planning" });
    expect(within(form).getByRole("button", { name: "Give back" })).not.toHaveAttribute("aria-disabled");
    draftKept();
  });

  it("task_closed turns every write unavailable with its line", async () => {
    refuseLabel(refusal(409, "task_closed"));
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(saveButton());
    expect(await screen.findByText(CLOSED, { selector: "[role=alert] *" })).toBeInTheDocument();
    const form = screen.getByRole("region", { name: "meet://weekly-planning" });
    for (const control of [saveButton(), within(form).getByRole("button", { name: "Give back" })]) {
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(CLOSED);
    }
    draftKept();
  });

  it("not_assigned says the item is no longer yours and reads the list again", async () => {
    const lost = new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", detail: { reason: "not_assigned" } });
    let refused = false;
    const base = vi.mocked(decisionLabel).getMockImplementation()!;
    vi.mocked(decisionLabel).mockImplementation(async (scope, action, opts) => {
      if (action === "label") refused = true;
      if (refused && (action === "label" || action === "get")) throw lost;
      return base(scope, action, opts);
    });
    const user = userEvent.setup();
    page();
    await draft(user);
    const lists = calls("list").length;
    await user.click(saveButton());
    expect(await screen.findByText(LOST, { selector: "[role=alert] *" })).toBeInTheDocument();
    await waitFor(() => expect(calls("list").length).toBeGreaterThan(lists));
    expect(saveButton()).toHaveAttribute("aria-disabled", "true");
    draftKept();
  });

  it("not_assigned on an item still held says the caller holds the set to adjudicate, and Give back stays", async () => {
    refuseLabel(
      new ApiError({
        status: 403,
        code: "AUTH_INSUFFICIENT",
        message: "you hold this set to adjudicate: send the adjudicate action",
        detail: { reason: "not_assigned" },
      }),
    );
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(saveButton());
    expect(await screen.findByText(ADJUDICATOR_SEAT, { selector: "[role=alert] *" })).toBeInTheDocument();
    expect(saveButton()).toHaveAccessibleDescription(ADJUDICATOR_SEAT);
    // The seat is worded here: no role line, and no API words.
    expect(screen.queryByText(/doesn't allow this|adjudicate action/)).toBeNull();
    expect(screen.queryByText(LOST)).toBeNull();
    expect(saveButton()).toHaveAttribute("aria-disabled", "true");
    const form = screen.getByRole("region", { name: "meet://weekly-planning" });
    expect(within(form).getByRole("button", { name: "Give back" })).not.toHaveAttribute("aria-disabled");
    draftKept();
  });

  it("rollout_incomplete says the servers are upgrading", async () => {
    refuseLabel(refusal(503, "rollout_incomplete"));
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(saveButton());
    expect(await screen.findByText(ROLLOUT_LINE)).toBeInTheDocument();
    draftKept();
  });

  it("a navigation with unsaved edits asks first, and Close does too", async () => {
    const user = userEvent.setup();
    page();
    await draft(user);
    act(() => useStore.getState().navigate("memories"));
    const ask = await screen.findByRole("dialog", { name: "Leave without saving?" });
    expect(ask).toHaveTextContent("Your edits to this label are lost.");
    await user.click(within(ask).getByRole("button", { name: "Keep editing" }));
    expect(useStore.getState().view).toBe("admin:suites");
    draftKept();
    const form = screen.getByRole("region", { name: "meet://weekly-planning" });
    await user.click(within(form).getByRole("button", { name: "Close" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Leave" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "meet://weekly-planning" })).toBeNull());
  });

  it("opening another document with unsaved edits asks first", async () => {
    const user = userEvent.setup();
    page();
    await draft(user);
    await user.click(screen.getByRole("button", { name: "Label doc://launch-notes" }));
    const ask = await screen.findByRole("dialog", { name: "Leave without saving?" });
    await user.click(within(ask).getByRole("button", { name: "Keep editing" }));
    expect(screen.queryByRole("region", { name: "doc://launch-notes" })).toBeNull();
    draftKept();
    await user.click(screen.getByRole("button", { name: "Label doc://launch-notes" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Leave" }));
    expect(await screen.findByRole("region", { name: "doc://launch-notes" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "meet://weekly-planning" })).toBeNull();
    // The new form holds no edits: opening the first again asks nothing.
    await user.click(screen.getByRole("button", { name: "Label meet://weekly-planning" }));
    expect(await screen.findByRole("region", { name: "meet://weekly-planning" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("switching to the Suites tab with unsaved edits asks first", async () => {
    seed("admin");
    vi.mocked(decisionSample).mockResolvedValue(sample());
    vi.mocked(listSuites).mockResolvedValue({ suites: [] });
    const user = userEvent.setup();
    page();
    await draft(user);
    const suites = screen.getByRole("tab", { name: "Suites" });
    await user.click(suites);
    const ask = await screen.findByRole("dialog", { name: "Leave without saving?" });
    await user.click(within(ask).getByRole("button", { name: "Keep editing" }));
    expect(screen.getByRole("tab", { name: "Decision labelling" })).toHaveAttribute("aria-selected", "true");
    expect(listSuites).not.toHaveBeenCalled();
    draftKept();
    await user.click(suites);
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Leave" }));
    await waitFor(() => expect(suites).toHaveAttribute("aria-selected", "true"));
    expect(new URLSearchParams(window.location.search).get("suites_tab")).toBeNull();
  });
});

describe("Decision labelling on a shared collection", () => {
  it("reads the collection though the header's namespace gives a viewer, and links to Sample mode with it", async () => {
    seed("viewer");
    at("/admin/suites?suites_of=col-handbook&suites_tab=decision_labelling");
    vi.mocked(decisionSample).mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    vi.mocked(listSuites).mockResolvedValue({ suites: [] });
    const user = userEvent.setup();
    page();
    expect(await screen.findByRole("button", { name: "Take sets" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Suites" })).not.toHaveAttribute("aria-disabled");
    expect(screen.getByRole("tab", { name: "Decision labelling" })).toHaveAttribute("aria-selected", "true");
    expect(vi.mocked(decisionSample).mock.calls[0][0]).toMatchObject({ namespace: "col-handbook" });
    expect(vi.mocked(decisionLabel).mock.calls[0][0]).toMatchObject({ namespace: "col-handbook" });
    // A refused `get` leaves the writer's part, with the admin's controls unavailable.
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Report" })).toHaveAccessibleDescription(
        "Needs admin on Handbook. An admin of it can grant that.",
      ),
    );
    expect(screen.getByRole("button", { name: "Close task" })).toHaveAttribute("aria-disabled", "true");

    await user.click(screen.getByRole("button", { name: "Review sampled decisions" }));
    expect(useStore.getState().view).toBe("admin:review_queue");
    const address = new URLSearchParams(window.location.search);
    expect(address.get("sample_of")).toBe("col-handbook");
    expect(address.get("tab")).toBe("meetings_chat");
    expect(address.get("decisions_mode")).toBe("sample");
    expect(address.get("suites_of")).toBeNull();
    expect(address.get("suites_tab")).toBeNull();
  });
});

describe("Decision labelling, admin", () => {
  beforeEach(() => seed("admin"));

  it("with no sample offers Draw, whose dialog starts at the defaults and shows the rule after the draw", async () => {
    vi.mocked(decisionSample).mockImplementation(async (_s, action) =>
      action === "draw"
        ? sample({ rule_text: "Per origin (meeting), the first 100 mined decisions." })
        : NO_SAMPLE_DRAWN,
    );
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    const user = userEvent.setup();
    const { container } = page();
    expect(await screen.findByText("No sample is open.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Draw a sample" }));
    const dialog = await screen.findByRole("dialog", { name: "Draw a sample" });
    for (const name of ["Meetings", "Chat", "Email", "Issues", "Documents"])
      expect(within(dialog).getByRole("checkbox", { name })).toBeChecked();
    expect(within(dialog).getByLabelText("Decisions per origin")).toHaveValue(100);
    expect(within(dialog).getByLabelText("Documents per origin")).toHaveValue(30);
    expect(within(dialog).getByRole("switch", { name: /linked documents/ })).toBeChecked();
    expect(within(dialog).getByText("Empty: the last 90 days. At most 366 days.")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    const reads = vi.mocked(decisionSample).mock.calls.length;
    await user.click(within(dialog).getByRole("button", { name: "Draw" }));
    expect(await within(dialog).findByText("Per origin (meeting), the first 100 mined decisions.")).toBeInTheDocument();
    expect(vi.mocked(decisionSample).mock.calls.at(-1)?.slice(1)).toEqual([
      "draw",
      {
        rule: {
          origins: ["meeting", "chat", "email", "issue", "document"],
          precision_per_origin: 100,
          documents_per_origin: 30,
          linked: true,
          sources: [],
        },
      },
    ]);
    await user.click(within(dialog).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(vi.mocked(decisionSample).mock.calls.length).toBe(reads + 2));
    expect(vi.mocked(decisionSample).mock.calls.at(-1)?.[1]).toBe("get");
  });

  it("a draw beside an open sample says so and reads the page again", async () => {
    vi.mocked(decisionSample).mockImplementation(async (_s, action) => {
      if (action === "draw") throw refusal(409, "task_open");
      return NO_SAMPLE_DRAWN;
    });
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    const user = userEvent.setup();
    page();
    await user.click(await screen.findByRole("button", { name: "Draw a sample" }));
    const dialog = await screen.findByRole("dialog", { name: "Draw a sample" });
    await user.click(within(dialog).getByRole("button", { name: "Draw" }));
    expect(await within(dialog).findByText(TASK_OPEN)).toBeInTheDocument();
    const reads = vi.mocked(decisionSample).mock.calls.length;
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(vi.mocked(decisionSample).mock.calls.length).toBe(reads + 1));
  });

  it("shows each origin's progress and the stored report, and Report computes a fresh one", async () => {
    vi.mocked(decisionSample).mockImplementation(async (_s, action) =>
      action === "report"
        ? {
            ...REPORTED,
            figures: { meeting: originFigures({ decision_recall: figure({ value: 0.7, ci_low: 0.6, ci_high: 0.8 }) }) },
            caller_counted: 3,
            caller_unchecked: 2,
          }
        : REPORTED,
    );
    vi.mocked(decisionLabel).mockResolvedValue(labels([]));
    const user = userEvent.setup();
    const { container } = page();
    const progress = await screen.findByRole("table", { name: "Progress by origin" });
    const meetings = within(progress).getByText("Meetings").closest("[role=row], tr") as HTMLElement;
    for (const n of ["100", "12", "37", "3", "1"]) expect(within(meetings).getByText(n)).toBeInTheDocument();
    expect(screen.getByText(/^Reported/)).toBeInTheDocument();
    const figures = screen.getByRole("table", { name: "Meetings figures" });
    const row = (name: string) => within(within(figures).getByText(name).closest("[role=row], tr") as HTMLElement);
    const recall = row("Decision recall");
    expect(recall.getByText("50%")).toBeInTheDocument();
    expect(recall.getByText("35%–65%")).toBeInTheDocument();
    expect(recall.getByText("20 of 40")).toBeInTheDocument();
    expect(recall.getByText("Below the gate")).toBeInTheDocument();
    expect(row("Due precision").getByText("Not measured")).toBeInTheDocument();
    for (const name of ["Decision-maker precision", "Lineage precision", "Lineage recall"])
      expect(row(name).getByText("Too few")).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Figures by source" })).toHaveTextContent("acme-meetings");
    expect(screen.getByText("Loom's public stratum passed: Meetings.")).toBeInTheDocument();
    expect(screen.queryByText(/also count/)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    await user.click(screen.getByRole("button", { name: "Report" }));
    await waitFor(() =>
      expect(within(screen.getByRole("table", { name: "Meetings figures" })).getByText("60%–80%")).toBeInTheDocument(),
    );
    expect(vi.mocked(decisionSample).mock.calls.at(-1)?.slice(1)).toEqual(["report", { taskId: "t-1" }]);
    // The computed figures count items and decisions the admin's access admits that not every
    // admin reads, which the stored report leaves out: the page says so.
    expect(
      screen.getByText(
        "These figures also count 3 items and decisions your access admits that not every admin reads. The stored report, which other admins and the alert read, leaves them out.",
      ),
    ).toBeInTheDocument();
    // It left out items because a copy's access could not be checked now: the report says
    // so, and the progress, which read every review, says nothing.
    expect(
      screen.getByText(
        "2 items are left out because an access check could not be made now. Run the report again after the source syncs.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Read the task again/)).toBeNull();
  });

  it.each([
    ["with a stored report", REPORTED],
    ["before the first report", sample()],
  ])("a get whose progress left reviews unread says so beside the progress, %s", async (_, read) => {
    const origins = { ...read.origins, meeting: progress({ precision_unread: 1 }) };
    vi.mocked(decisionSample).mockResolvedValue({ ...read, origins });
    vi.mocked(decisionLabel).mockResolvedValue(labels([]));
    page();
    await screen.findByRole("table", { name: "Progress by origin" });
    expect(
      screen.getByText(
        "1 decision review could not be read because an access check could not be made now. Read the task again after the source syncs.",
      ),
    ).toBeInTheDocument();
    // The stored report counts none of them: no report note reads them as its own.
    expect(screen.queryByText(/Run the report again/)).toBeNull();
  });

  it("Close task asks first, then closes the task", async () => {
    vi.mocked(decisionSample).mockResolvedValue(sample());
    vi.mocked(decisionLabel).mockResolvedValue(labels([]));
    const user = userEvent.setup();
    page();
    expect(await screen.findByText("No report yet.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Close task" }));
    const ask = await screen.findByRole("dialog", { name: "Close this sample?" });
    expect(ask).toHaveTextContent("Labellers can no longer claim or label; its report stays readable.");
    await user.click(within(ask).getByRole("button", { name: "Cancel" }));
    expect(vi.mocked(decisionSample).mock.calls.some((c) => c[1] === "close")).toBe(false);
    await user.click(screen.getByRole("button", { name: "Close task" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Close task" }));
    expect(await screen.findByText("Sample closed.")).toBeInTheDocument();
    expect(vi.mocked(decisionSample).mock.calls.find((c) => c[1] === "close")?.[2]).toMatchObject({ taskId: "t-1" });
  });

  it("a closed task keeps its stored report and offers Draw", async () => {
    vi.mocked(decisionSample).mockResolvedValue({ ...REPORTED, state: "closed" });
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    page();
    expect(await screen.findByText("The latest sample is closed.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Draw a sample" })).not.toHaveAttribute("aria-disabled");
    expect(screen.getByRole("table", { name: "Meetings figures" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close task" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Take sets" })).toBeNull();
  });
});
