// A card's mode advice over a fake `fetch`: each reader sees every move in words, an
// admin's figures and Apply only where the server sent them, and Apply sends the move's `to`
// unchanged in one update after a confirm step that stays open on a refusal or on a server
// that ignored or refused the field, and hands the focus to the heading named once the move
// is taken. That the update sets the mode and clears the move is held by the server's test
// of the same call (tests/integration/test_mode_advice.py).
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ModeAdvice, RungView } from "../api/catalog";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { renderAsRoles, ROLE_NAMESPACE } from "../test/renderAsRoles";
import { cleanup, render, screen, within } from "../test/rtl";
import { ModeAdvicePanel } from "./ModeAdvicePanel";
import { toast } from "./Toast";

vi.mock("./Toast", () => ({ toast: vi.fn() }));

const SCOPE = { org: "dev", namespace: ROLE_NAMESPACE };
const UPDATE = "/v1/knowledge.source.update";
const LIVE: RungView = { name: "live", days: null, ttl_s: null };
const ROLLING: RungView = { name: "rolling", days: 28, ttl_s: null };
const CACHE: RungView = { name: "cache", days: null, ttl_s: 900 };

/** A card's advice as `knowledge.catalog` answers an admin: two moves with their figures. */
const ADMIN_ADVICE: ModeAdvice = {
  computed_at: "2026-12-01T09:30:00Z",
  window_days: 30,
  moves: [
    {
      data_set: "issues",
      current: LIVE,
      to: ROLLING,
      reasons: ["reads_high", "latency_over_share", "capped_by_terms"],
      signals: { live_calls_per_day: 60, live_p95_share: 0.6 },
      applicable: true,
    },
    {
      data_set: "pages",
      current: LIVE,
      to: CACHE,
      reasons: ["repeats"],
      signals: { repeat_share: 0.4 },
      applicable: true,
    },
  ],
};
/** The same advice as a viewer reads it: no figures and no Apply. */
const VIEWER_ADVICE: ModeAdvice = {
  ...ADMIN_ADVICE,
  moves: ADMIN_ADVICE.moves.map((m) => ({ ...m, signals: null, applicable: false })),
};
const ISSUES = "Move issues from live to rolling (28 days)";

// What the update answers next: a body, or a failure as [status, detail].
let answer: Record<string, unknown> | [number, unknown];
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  if (path !== UPDATE) throw new Error(`unexpected call: ${path}`);
  const [status, body] = Array.isArray(answer) ? [answer[0], { detail: answer[1] }] : [200, answer];
  return Response.json(body, { status });
});
/** The bodies the update was sent, without the dashboard's `consumer`. */
const sent = () =>
  fetchMock.mock.calls.map(([, init]) => {
    const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
    return body;
  });

const onApplied = vi.fn();
// The panel in its card, whose heading outlives the panel and takes the focus once a move
// is taken.
const HEADING_ID = "card-heading";
const panel = (advice: ModeAdvice, rolling = false) => (
  <section aria-labelledby={HEADING_ID}>
    <h3 id={HEADING_ID} tabIndex={-1}>
      team-wiki
    </h3>
    <ModeAdvicePanel
      advice={advice}
      rolling={rolling}
      scope={SCOPE}
      name="team-wiki"
      focusAfterId={HEADING_ID}
      onApplied={onApplied}
    />
  </section>
);
const row = (text: string) => screen.getByText(text, { exact: false }).closest("li") as HTMLElement;

beforeEach(() => {
  answer = { name: "team-wiki" };
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("ModeAdvicePanel", () => {
  // Fails when a viewer is shown a figure or Apply, or an admin's figures or Apply are
  // dropped, or a move's words or reasons are left out for either.
  it("shows every reader each move in words, and an admin its figures and Apply", async () => {
    await renderAsRoles(
      () => panel(useStore.getState().myNamespaces?.[0]?.role === "admin" ? ADMIN_ADVICE : VIEWER_ADVICE),
      ["viewer", "admin"],
      (role, view) => {
        const admin = role === "admin";
        expect(view.getByRole("heading", { name: "Mode advice" })).toBeInTheDocument();
        expect(view.getByText(/^Advice from the last 30 days, computed/)).toBeInTheDocument();
        expect(view.getAllByRole("listitem")).toHaveLength(2);
        const issues = view.getByText(ISSUES, { exact: false });
        expect(issues).toHaveTextContent(
          admin
            ? `${ISSUES}: read live 60 times a day, p95 at 60% of the deadline, as far as the terms allow`
            : `${ISSUES}: read live often, slow upstream, as far as the terms allow`,
        );
        expect(view.getByText(/^Move pages from live to cache \(15 min\)/)).toHaveTextContent(
          admin ? "40% of calls repeat" : "the same calls repeat",
        );
        expect(view.queryAllByRole("button", { name: "Apply" })).toHaveLength(admin ? 2 : 0);
      },
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  // Fails when Apply sends without a confirm step, sends a field beside the mode, sends the
  // rung rebuilt from its words, sends twice, does not hand over for the read again, or
  // leaves the focus on the closed step rather than on the heading named.
  it("sends the move's to as the data set's mode, once, after the confirm step", async () => {
    const user = userEvent.setup();
    const { baseElement } = render(panel(ADMIN_ADVICE));
    await user.click(within(row(ISSUES)).getByRole("button", { name: "Apply" }));
    const step = screen.getByRole("group", { name: "Change issues from live to rolling (28 days)? This is audited." });
    expect(step).toHaveFocus();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(await axeViolations(baseElement)).toEqual([]);
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    await vi.waitFor(() => expect(onApplied).toHaveBeenCalledTimes(1));
    expect(sent()).toEqual([{ org: "dev", namespace: ROLE_NAMESPACE, name: "team-wiki", modes: { issues: ROLLING } }]);
    expect(toast).toHaveBeenCalledWith("Changed issues of team-wiki to rolling (28 days).", "ok");
    expect(screen.getByRole("heading", { name: "team-wiki" })).toHaveFocus();
    // Until the read again drops the move, its row offers nothing to send twice.
    expect(within(row(ISSUES)).queryByRole("button")).toBeNull();
    expect(within(row("Move pages")).getByRole("button", { name: "Apply" })).toBeInTheDocument();
  });

  // Fails when Cancel sends, or leaves the focus nowhere.
  it("sends nothing on Cancel and gives the focus back to Apply", async () => {
    const user = userEvent.setup();
    render(panel(ADMIN_ADVICE));
    await user.click(within(row(ISSUES)).getByRole("button", { name: "Apply" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("group")).toBeNull();
    expect(within(row(ISSUES)).getByRole("button", { name: "Apply" })).toHaveFocus();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  // Fails when an admin is offered Apply on a move the server says they may not set.
  it("offers no Apply on a move that is not applicable", () => {
    const [issues, pages] = ADMIN_ADVICE.moves;
    render(panel({ ...ADMIN_ADVICE, moves: [{ ...issues, applicable: false }, pages] }));
    expect(within(row(ISSUES)).queryByRole("button")).toBeNull();
    expect(within(row("Move pages")).getByRole("button", { name: "Apply" })).toBeInTheDocument();
  });

  // Fails when a source whose mode is its rolling window is sent `modes`, which it refuses,
  // or the window beside the rung; or when a Drive source a worker syncs, which keeps no
  // window and refuses every kind option, is sent the window's days.
  it("sets the window of a rolling source, and the rung of a source that keeps none", async () => {
    const user = userEvent.setup();
    const issues = { ...ADMIN_ADVICE, moves: [ADMIN_ADVICE.moves[0]] };
    for (const rolling of [true, false]) {
      render(panel(issues, rolling));
      await user.click(within(row(ISSUES)).getByRole("button", { name: "Apply" }));
      await user.click(screen.getByRole("button", { name: "Confirm" }));
      await vi.waitFor(() => expect(screen.getByRole("heading", { name: "team-wiki" })).toHaveFocus());
      cleanup();
    }
    expect(sent()).toEqual([
      { org: "dev", namespace: ROLE_NAMESPACE, name: "team-wiki", kind_options: { rolling_days: 28 } },
      { org: "dev", namespace: ROLE_NAMESPACE, name: "team-wiki", modes: { issues: ROLLING } },
    ]);
  });

  // Fails when a server a release behind, which answers 200 without setting the mode, is
  // shown as a success, closes the step, or reads the card again.
  it("keeps the step open with a failure when the server ignored the mode", async () => {
    answer = { name: "team-wiki", ignored_args: ["modes"] };
    const user = userEvent.setup();
    render(panel(ADMIN_ADVICE));
    await user.click(within(row(ISSUES)).getByRole("button", { name: "Apply" }));
    await user.click(screen.getByRole("button", { name: "Confirm" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Not applied by this server: the mode. Try again after the upgrade.");
    expect(screen.getByRole("group")).toContainElement(alert);
    expect(screen.getByRole("button", { name: "Confirm" })).toBeInTheDocument();
    expect(onApplied).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a build that knows `kind_options` but not the window, and so refuses it
  // with a validation 422, shows the raw validation text rather than the field not
  // applied, or closes the step.
  it("says the window was not applied when an older server refuses it", async () => {
    answer = [
      422,
      {
        code: "VALIDATION_FAILED",
        message: "Input validation failed",
        errors: [{ loc: ["kind_options", "rolling_days"], msg: "Extra inputs are not permitted" }],
      },
    ];
    const user = userEvent.setup();
    render(panel(ADMIN_ADVICE, true));
    await user.click(within(row(ISSUES)).getByRole("button", { name: "Apply" }));
    await user.click(screen.getByRole("button", { name: "Confirm" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Not applied by this server: the rolling window. Try again after the upgrade.");
    expect(screen.getByRole("group")).toContainElement(alert);
    expect(sent()).toEqual([
      { org: "dev", namespace: ROLE_NAMESPACE, name: "team-wiki", kind_options: { rolling_days: 28 } },
    ]);
    expect(onApplied).not.toHaveBeenCalled();
  });

  // Fails when a rung the server refuses closes the step or hides the server's words.
  it("keeps the step open with the server's words when it refuses the rung", async () => {
    const words = "issues: rolling needs the listing word, which this source has not proven";
    answer = [422, { code: "BAD_CONFIG", message: words, reason: "rung_unproven" }];
    const user = userEvent.setup();
    render(panel(ADMIN_ADVICE));
    await user.click(within(row(ISSUES)).getByRole("button", { name: "Apply" }));
    await user.click(screen.getByRole("button", { name: "Confirm" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(words);
    expect(screen.getByRole("group")).toContainElement(alert);
    expect(onApplied).not.toHaveBeenCalled();
    // Confirm sends again from the open step.
    answer = { name: "team-wiki" };
    await user.click(screen.getByRole("button", { name: "Confirm" }));
    await vi.waitFor(() => expect(onApplied).toHaveBeenCalledTimes(1));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
