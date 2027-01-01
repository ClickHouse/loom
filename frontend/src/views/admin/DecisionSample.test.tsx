import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, listCollections, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { reviewDecision, type ReviewResult } from "../../api/decisionReview";
import { decisionLabel, decisionSample, type LabelItem } from "../../api/decisionStrata";
import { listReviewQueue, type ReviewQueuePage } from "../../api/reviewQueue";
import { ConfirmViewport } from "../../components/ConfirmDialog";
import { ToastViewport } from "../../components/Toast";
import { invalidateSharedCollections } from "../../lib/collectionPlaces";
import { SAMPLES_ABSENT } from "../../lib/decisionStrataWords";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { urlParam, useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { labelItem, labels, NO_SAMPLE_DRAWN, NO_TASK, progress, sample } from "../../test/decisionStrata";
import { queueRow } from "../../test/reviewQueue";
import { DiscussionReviewTab } from "./DiscussionReview";

// The Decisions tab's Sample mode. These fail when a role is offered a mode or a
// control it cannot use (or refused one the server would serve, on a collection), when a
// call goes to the header's namespace while the mode reads a collection, when a claimed
// decision is reviewed anywhere but through the tab's own row or, for one the queue does
// not list, the memory drawer, when a link drops the collection or carries a key of this
// page, or when a draw or a close skips its dialog or mangles its seed.

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listCollections: vi.fn(),
}));
vi.mock("../../api/decisionStrata", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/decisionStrata")>()),
  decisionSample: vi.fn(),
  decisionLabel: vi.fn(),
}));
vi.mock("../../api/reviewQueue", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reviewQueue")>()),
  listReviewQueue: vi.fn(),
}));
vi.mock("../../api/decisionReview", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/decisionReview")>()),
  reviewDecision: vi.fn(),
}));

const SAMPLE = "/admin/review_queue?tab=meetings_chat&decisions_mode=sample";
const ON_HANDBOOK = `${SAMPLE}&sample_of=col-handbook`;
const PAGE: ReviewQueuePage = { rows: [], total: 0, participant_items: 0, older_total: 0, next_cursor: "" };
const ADMIN_REASON = "Needs admin on team. An admin of it can grant that.";

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};

function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      authed: true,
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [
        {
          namespace: "team",
          role,
          status: "active",
          visibility: "private",
          description: "",
          joined_at: null,
          is_new: false,
        },
      ],
      deniedNamespace: null,
      view: "admin:review_queue",
      inspectedMemoryKey: null,
    });
  });
}

const at = (address: string) => window.history.replaceState(null, "", address);

const show = (onReviewed?: () => void) =>
  render(
    <>
      <DiscussionReviewTab onReviewed={onReviewed} />
      <ConfirmViewport />
      <ToastViewport />
    </>,
  );

/** A sampled decision the writer holds: the queue row's decision. */
const DECISION: LabelItem = labelItem({
  item_id: "p-1",
  item_kind: "precision",
  set_id: "p-1",
  memory_id: "m-1",
  memory_key: "decision:1",
});

const calls = (action: string) => vi.mocked(decisionLabel).mock.calls.filter((c) => c[1] === action);

beforeEach(() => {
  resetNamespaceRoleCache();
  invalidateSharedCollections();
  vi.mocked(decisionLabel).mockReset();
  vi.mocked(decisionSample).mockReset();
  vi.mocked(listReviewQueue).mockReset();
  vi.mocked(listReviewQueue).mockResolvedValue(PAGE);
  vi.mocked(reviewDecision).mockReset();
  vi.mocked(listCollections).mockResolvedValue({
    collections: [{ namespace: "col-handbook", parent: "", personal: false, role: "viewer", title: "Handbook" }],
    next_cursor: null,
  });
  vi.mocked(decisionLabel).mockResolvedValue(labels([]));
  vi.mocked(decisionSample).mockResolvedValue(sample());
  seed("writer");
  at(SAMPLE);
});
afterEach(() => {
  cleanup();
  at("/");
});

describe("Sample mode on the picked namespace", () => {
  it("a viewer sees Sample unavailable with the writer role, and reads nothing of the sample", async () => {
    seed("viewer");
    at("/admin/review_queue?tab=meetings_chat");
    const user = userEvent.setup();
    const { container } = show();
    const group = screen.getByRole("group", { name: "Decisions" });
    const option = within(group).getByRole("button", { name: "Sample" });
    expect(option).toHaveAttribute("aria-disabled", "true");
    // styles.css gives it the button group's disabled look.
    expect(option).toHaveAttribute("data-unavailable", "group");
    expect(option).toHaveAccessibleDescription(
      "Sample is unavailable. Needs writer on team. An admin of it can grant that.",
    );
    await user.click(option);
    expect(urlParam("decisions_mode")).toBeNull();
    await waitFor(() => expect(listReviewQueue).toHaveBeenCalled());
    expect(decisionLabel).not.toHaveBeenCalled();
    expect(decisionSample).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("a writer with no open sample reads who draws one, and is offered no Take", async () => {
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    show();
    expect(await screen.findByText("No sample is open. An admin of team draws one.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Take 5 decisions" })).toBeNull();
    expect(screen.getByRole("button", { name: "Draw a sample" })).toHaveAccessibleDescription(ADMIN_REASON);
    // A writer's visit reads its own part once, and never the admin's.
    expect(calls("list").map((c) => c[2])).toEqual([expect.objectContaining({ itemKind: "precision" })]);
    expect(decisionSample).not.toHaveBeenCalled();
  });

  it("a writer takes decisions, reviews one through the tab's own row, which the tab hears, and goes on to Label documents", async () => {
    let held: LabelItem[] = [];
    vi.mocked(decisionLabel).mockImplementation(async (_s, action) => {
      if (action === "claim") held = [DECISION];
      return labels(held);
    });
    vi.mocked(listReviewQueue).mockResolvedValue({ ...PAGE, rows: [queueRow({ namespace: "team" })], total: 1 });
    vi.mocked(reviewDecision).mockImplementation(async () => {
      held = [{ ...DECISION, state: "reviewed" }];
      return { changed: true, actor: "human:o@example.com" } as ReviewResult;
    });
    const user = userEvent.setup();
    // The Review queue's counts are read again after a review here, as after one in Queue mode.
    const onReviewed = vi.fn();
    const { container } = show(onReviewed);
    await user.click(await screen.findByRole("button", { name: "Take 5 decisions" }));
    expect(calls("claim")[0][2]).toMatchObject({ itemKind: "precision", count: 5, taskId: "t-1" });
    const mine = await screen.findByRole("list", { name: "Your sampled decisions" });
    await user.click(within(mine).getByRole("button", { name: "Open decision" }));
    expect(await within(mine).findByText("Roll out payments in Rusk at 18%")).toBeInTheDocument();
    expect(vi.mocked(listReviewQueue).mock.calls.at(-1)?.slice(0, 2)).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      { memoryKey: "decision:1", windowDays: 0, limit: 1 },
    ]);
    expect(await axeViolations(container)).toEqual([]);
    expect(onReviewed).not.toHaveBeenCalled();
    await user.click(within(mine).getByRole("button", { name: "Confirm" }));
    expect(await within(mine).findByText("Reviewed")).toBeInTheDocument();
    expect(onReviewed).toHaveBeenCalledTimes(1);
    expect(vi.mocked(reviewDecision).mock.calls[0].slice(0, 3)).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      "m-1",
      "confirm",
    ]);

    await user.click(screen.getByRole("button", { name: "Label documents" }));
    expect(useStore.getState().view).toBe("admin:suites");
    const address = new URLSearchParams(window.location.search);
    expect(address.get("suites_tab")).toBe("decision_labelling");
    expect(address.get("suites_of")).toBeNull();
    expect(address.get("decisions_mode")).toBeNull();
  });

  it("an email decision the queue does not list opens in the memory drawer, and a review there reads the sample again", async () => {
    const email = { ...DECISION, item_id: "p-2", set_id: "p-2", origin: "email" as const, memory_key: "decision:2" };
    let held: LabelItem[] = [email];
    vi.mocked(decisionLabel).mockImplementation(async () => labels(held));
    const user = userEvent.setup();
    show();
    const mine = await screen.findByRole("list", { name: "Your sampled decisions" });
    await user.click(within(mine).getByRole("button", { name: "Open decision" }));
    // The queue lists every origin's decisions, so it is asked first; it lists none here.
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("decision:2"));
    expect(vi.mocked(listReviewQueue).mock.calls.at(-1)?.[1]).toEqual({
      memoryKey: "decision:2",
      windowDays: 0,
      limit: 1,
    });
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "decision:2",
      inspectedAgent: "*",
      inspectedScope: { namespace: "team" },
    });
    // The drawer's review writes, which the page hears as a memory write.
    held = [{ ...email, state: "reviewed" }];
    const lists = calls("list").length;
    act(() => useStore.getState().bumpMemoriesVersion());
    expect(await within(mine).findByText("Reviewed")).toBeInTheDocument();
    expect(calls("list")).toHaveLength(lists + 1);
  });

  it("a meeting decision that no longer waits in the queue opens in the memory drawer", async () => {
    vi.mocked(decisionLabel).mockResolvedValue(labels([DECISION]));
    const user = userEvent.setup();
    show();
    const mine = await screen.findByRole("list", { name: "Your sampled decisions" });
    await user.click(within(mine).getByRole("button", { name: "Open decision" }));
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("decision:1"));
    expect(listReviewQueue).toHaveBeenCalledTimes(1);
  });

  it("Give back releases a held decision", async () => {
    let held: LabelItem[] = [DECISION];
    vi.mocked(decisionLabel).mockImplementation(async (_s, action) => {
      if (action === "release") held = [];
      return labels(held);
    });
    const user = userEvent.setup();
    show();
    const mine = await screen.findByRole("list", { name: "Your sampled decisions" });
    await user.click(within(mine).getByRole("button", { name: "Give back" }));
    expect(await screen.findByText("You hold no sampled decision.")).toBeInTheDocument();
    expect(calls("release")[0][2]).toMatchObject({ itemId: "p-1", taskId: "t-1" });
  });

  it("an admin with no sample sees Draw a sample, whose dialog starts at the defaults", async () => {
    seed("admin");
    vi.mocked(decisionSample).mockResolvedValue(NO_SAMPLE_DRAWN);
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    const user = userEvent.setup();
    show();
    expect(await screen.findByText("No sample is open.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Draw a sample" }));
    const dialog = await screen.findByRole("dialog", { name: "Draw a sample" });
    expect(within(dialog).getByLabelText("Decisions per origin")).toHaveValue(100);
    expect(within(dialog).getByLabelText("Documents per origin")).toHaveValue(30);
    expect(
      within(dialog)
        .getAllByRole("checkbox")
        .filter((c) => c.getAttribute("aria-checked") === "true"),
    ).toHaveLength(5);
    // The window shows its name on screen, as Origins does.
    for (const name of ["Origins", "Window"])
      expect(within(dialog).getByRole("group", { name })).toContainElement(within(dialog).getByText(name));
    // Each hint describes its field.
    expect(within(dialog).getByLabelText("From")).toHaveAccessibleDescription(
      "Empty: the last 90 days. At most 366 days.",
    );
    expect(within(dialog).getByLabelText("Seed (optional)")).toHaveAccessibleDescription(
      "Set the seed of an earlier sample to draw it again.",
    );
  });

  it("the largest seed, 2^53 - 1, is sent as a number, and one past it is refused", async () => {
    seed("admin");
    vi.mocked(decisionSample).mockImplementation(async (_s, action) =>
      action === "draw" ? sample() : NO_SAMPLE_DRAWN,
    );
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    const user = userEvent.setup();
    show();
    await user.click(await screen.findByRole("button", { name: "Draw a sample" }));
    const dialog = await screen.findByRole("dialog", { name: "Draw a sample" });
    const field = within(dialog).getByLabelText("Seed (optional)");
    await user.type(field, "9007199254740992");
    await user.click(within(dialog).getByRole("button", { name: "Draw" }));
    expect(field).toHaveAccessibleDescription(
      "Set the seed of an earlier sample to draw it again. A whole number from 0 to 9007199254740991.",
    );
    expect(vi.mocked(decisionSample).mock.calls.some((c) => c[1] === "draw")).toBe(false);
    await user.clear(field);
    await user.type(field, "9007199254740991");
    await user.click(within(dialog).getByRole("button", { name: "Draw" }));
    await waitFor(() =>
      expect(vi.mocked(decisionSample).mock.calls.find((c) => c[1] === "draw")?.[2]?.rule?.seed).toBe(9007199254740991),
    );
  });

  it("a window that ends before it starts marks both dates with its error", async () => {
    seed("admin");
    vi.mocked(decisionSample).mockResolvedValue(NO_SAMPLE_DRAWN);
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    const user = userEvent.setup();
    show();
    await user.click(await screen.findByRole("button", { name: "Draw a sample" }));
    const dialog = await screen.findByRole("dialog", { name: "Draw a sample" });
    fireEvent.change(within(dialog).getByLabelText("From"), { target: { value: "2026-12-10" } });
    fireEvent.change(within(dialog).getByLabelText("To"), { target: { value: "2026-12-01" } });
    await user.click(within(dialog).getByRole("button", { name: "Draw" }));
    for (const name of ["From", "To"]) {
      const date = within(dialog).getByLabelText(name);
      expect(date).toHaveAttribute("aria-invalid", "true");
      expect(date).toHaveAccessibleDescription(
        "Empty: the last 90 days. At most 366 days. The window ends before it starts.",
      );
    }
  });

  // Fails if a window the server refuses as too wide is sent, or its refusal lands anywhere
  // but under the window: an empty To is now, and an empty From the 90 days before To.
  it.each([
    ["a From and a To that span 367 days", "2025-01-01", "2026-01-02"],
    ["a From more than 366 days ago with no To", "2020-01-01", ""],
  ])("%s marks both dates as too wide and draws nothing", async (_case, from, to) => {
    seed("admin");
    vi.mocked(decisionSample).mockResolvedValue(NO_SAMPLE_DRAWN);
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    const user = userEvent.setup();
    show();
    await user.click(await screen.findByRole("button", { name: "Draw a sample" }));
    const dialog = await screen.findByRole("dialog", { name: "Draw a sample" });
    fireEvent.change(within(dialog).getByLabelText("From"), { target: { value: from } });
    fireEvent.change(within(dialog).getByLabelText("To"), { target: { value: to } });
    await user.click(within(dialog).getByRole("button", { name: "Draw" }));
    for (const name of ["From", "To"])
      expect(within(dialog).getByLabelText(name)).toHaveAccessibleDescription(
        "Empty: the last 90 days. At most 366 days. The window spans at most 366 days.",
      );
    expect(vi.mocked(decisionSample).mock.calls.some((c) => c[1] === "draw")).toBe(false);
    // The widest window the server takes, from the start of From to the end of To: 366 days.
    fireEvent.change(within(dialog).getByLabelText("From"), { target: { value: "2025-01-01" } });
    fireEvent.change(within(dialog).getByLabelText("To"), { target: { value: "2026-01-01" } });
    expect(within(dialog).getByLabelText("From")).toHaveAccessibleDescription(
      "Empty: the last 90 days. At most 366 days.",
    );
  });

  // Fails if a picked day is bounded in UTC rather than as the person's own day, as the
  // Documents page bounds it: west of UTC, the evening of To would not be drawn.
  it("a picked window is sent from the start of From's day to the end of To's", async () => {
    vi.stubEnv("TZ", "America/New_York");
    try {
      seed("admin");
      vi.mocked(decisionSample).mockImplementation(async (_s, action) =>
        action === "draw" ? sample() : NO_SAMPLE_DRAWN,
      );
      vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
      const user = userEvent.setup();
      show();
      await user.click(await screen.findByRole("button", { name: "Draw a sample" }));
      const dialog = await screen.findByRole("dialog", { name: "Draw a sample" });
      fireEvent.change(within(dialog).getByLabelText("From"), { target: { value: "2026-12-01" } });
      fireEvent.change(within(dialog).getByLabelText("To"), { target: { value: "2026-12-10" } });
      await user.click(within(dialog).getByRole("button", { name: "Draw" }));
      await waitFor(() =>
        expect(vi.mocked(decisionSample).mock.calls.find((c) => c[1] === "draw")?.[2]?.rule).toMatchObject({
          since: "2026-12-01T05:00:00.000Z",
          until: "2026-12-11T04:59:59.999Z",
        }),
      );
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("an admin's progress says how many decision reviews it could not read now", async () => {
    seed("admin");
    const unread = progress({ precision_unread: 1 });
    vi.mocked(decisionSample).mockResolvedValue(sample({ origins: { meeting: unread, chat: unread } }));
    show();
    await screen.findByRole("table", { name: "Progress by origin" });
    // The decisions still count as drawn: only their reviews were not read.
    expect(
      screen.getByText(
        "2 decision reviews could not be read because an access check could not be made now. Read the task again after the source syncs.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/left out/)).toBeNull();
  });

  it("an admin follows each origin's progress, and Close task asks before it closes", async () => {
    seed("admin");
    const user = userEvent.setup();
    show();
    const table = await screen.findByRole("table", { name: "Progress by origin" });
    expect(within(table).getByText("Meetings")).toBeInTheDocument();
    expect(within(table).getByText("Chat")).toBeInTheDocument();
    // The admin reads the task and the writer's part, once each.
    expect(vi.mocked(decisionSample).mock.calls.map((c) => c[1])).toEqual(["get"]);
    expect(calls("list")).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Close task" }));
    const ask = await screen.findByRole("dialog", { name: "Close this sample?" });
    expect(vi.mocked(decisionSample).mock.calls.some((c) => c[1] === "close")).toBe(false);
    await user.click(within(ask).getByRole("button", { name: "Close task" }));
    await waitFor(() =>
      expect(vi.mocked(decisionSample).mock.calls.find((c) => c[1] === "close")?.[2]).toMatchObject({ taskId: "t-1" }),
    );
  });

  it("a decisions_mode that names no mode leaves the address, and the tab opens on the queue", async () => {
    at("/admin/review_queue?tab=meetings_chat&decisions_mode=browse");
    show();
    await waitFor(() => expect(urlParam("decisions_mode")).toBeNull());
    await waitFor(() => expect(listReviewQueue).toHaveBeenCalled());
    expect(decisionLabel).not.toHaveBeenCalled();
  });

  it("says once that the server lacks the ops", async () => {
    seed("admin");
    const absent = new ApiError({ status: 400, code: "UNKNOWN_OP", message: "unknown op" });
    vi.mocked(decisionSample).mockRejectedValue(absent);
    vi.mocked(decisionLabel).mockRejectedValue(absent);
    show();
    expect(await screen.findByText(SAMPLES_ABSENT)).toBeInTheDocument();
    expect(screen.getAllByText(SAMPLES_ABSENT)).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Draw a sample" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("Sample mode on a shared collection", () => {
  it("sends every call to the collection, names it, and keeps it on the way to Label documents", async () => {
    // The header's namespace gives a viewer: on a collection the dashboard knows no role.
    seed("viewer");
    at(ON_HANDBOOK);
    vi.mocked(decisionSample).mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    vi.mocked(decisionLabel).mockResolvedValue(labels([{ ...DECISION, namespace: "col-handbook" }]));
    vi.mocked(listReviewQueue).mockResolvedValue({
      ...PAGE,
      rows: [queueRow({ namespace: "col-handbook" })],
      total: 1,
    });
    const user = userEvent.setup();
    show();
    expect(await screen.findByText("Decision sample of Handbook.")).toBeInTheDocument();
    expect(
      within(screen.getByRole("group", { name: "Decisions" })).getByRole("button", { name: "Sample" }),
    ).not.toHaveAttribute("aria-disabled");
    const mine = await screen.findByRole("list", { name: "Your sampled decisions" });
    expect(vi.mocked(decisionSample).mock.calls[0][0]).toMatchObject({ namespace: "col-handbook" });
    expect(calls("list")[0][0]).toMatchObject({ namespace: "col-handbook" });
    // A refused `get` leaves the writer's part, with Close unavailable for the admin role.
    expect(screen.getByRole("button", { name: "Close task" })).toHaveAccessibleDescription(
      "Needs admin on Handbook. An admin of it can grant that.",
    );
    await user.click(within(mine).getByRole("button", { name: "Open decision" }));
    await within(mine).findByText("Roll out payments in Rusk at 18%");
    expect(vi.mocked(listReviewQueue).mock.calls.at(-1)?.[0]).toMatchObject({ namespace: "col-handbook" });

    await user.click(screen.getByRole("button", { name: "Label documents" }));
    const address = new URLSearchParams(window.location.search);
    expect(window.location.pathname).toBe("/admin/suites");
    expect(address.get("suites_of")).toBe("col-handbook");
    expect(address.get("suites_tab")).toBe("decision_labelling");
    expect(address.get("sample_of")).toBeNull();
  });

  it("with no open sample offers Draw unavailable for the admin role once `get` is refused", async () => {
    at(ON_HANDBOOK);
    vi.mocked(decisionSample).mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    vi.mocked(decisionLabel).mockResolvedValue(NO_TASK);
    show();
    expect(await screen.findByText("No sample is open. An admin of Handbook draws one.")).toBeInTheDocument();
    const draw = screen.getByRole("button", { name: "Draw a sample" });
    expect(draw).toHaveAttribute("aria-disabled", "true");
    expect(draw).toHaveAccessibleDescription("Needs admin on Handbook. An admin of it can grant that.");
  });

  it("a sample_of that names no shared collection leaves the address", async () => {
    at(`${SAMPLE}&sample_of=team`);
    show();
    await waitFor(() => expect(urlParam("sample_of")).toBeNull());
    await waitFor(() => expect(calls("list")[0]?.[0]).toMatchObject({ namespace: "team" }));
  });

  it("switching to Queue drops the collection and reads the header's namespace", async () => {
    at(ON_HANDBOOK);
    const user = userEvent.setup();
    show();
    await screen.findByText("Decision sample of Handbook.");
    await user.click(within(screen.getByRole("group", { name: "Decisions" })).getByRole("button", { name: "Queue" }));
    expect(urlParam("sample_of")).toBeNull();
    expect(urlParam("decisions_mode")).toBeNull();
    await waitFor(() => expect(vi.mocked(listReviewQueue).mock.calls.at(-1)?.[0]).toMatchObject({ namespace: "team" }));
    expect(screen.queryByText("Decision sample of Handbook.")).toBeNull();
  });
});
