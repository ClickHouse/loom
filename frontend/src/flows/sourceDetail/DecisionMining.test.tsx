/** A source's Decision mining block in its details' Content section: the reason, progress,
 *  selection, budget, queue and quiet period lines; the switch, budget and quiet period as
 *  inputs for the place's administrator alone, each save sending only its field; Use the
 *  deployment default sending `reset` alone; a source that cannot mine shown with its
 *  reason alone; a field an older server ignored shown as not applied; a switch change
 *  that rewrote a chat source's notice showing the notice to post again; and a rolling
 *  source turned on only once its warning is confirmed. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { ConfirmViewport } from "../../components/ConfirmDialog";
import {
  MINING_DISCOVERING,
  MINING_PER_ITEM_WITHHELD,
  MINING_WITHHELD,
  type MiningView,
  ROLLING_MINING_WARNING,
} from "../../lib/decisionMining";
import { type KnowledgeSourceDetail, PER_ITEM_MINING_LINE } from "../../lib/knowledgeSources";
import { useStore } from "../../lib/state";
import { axeViolations, unlabeledControls } from "../../test/axe";
import { ROLE_NAMESPACE, renderAsRoles, roleState } from "../../test/renderAsRoles";
import { act, cleanup, render, screen, within } from "../../test/rtl";
import {
  BUDGET_LABEL,
  DecisionMining,
  QUIET_LABEL,
  QUIET_SECONDS_LABEL,
  RAISE_BUDGET,
  SAVE_BUDGET,
  SAVE_QUIET,
  USE_DEFAULT,
} from "./DecisionMining";

const UPDATE = "/v1/knowledge.source.update";
const SWITCH = "Mine decisions from these documents";

type Answer = Record<string, unknown> | [number, unknown];
let answers: Answer[];
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path !== UPDATE) return json({ detail: { code: "NOT_FOUND", message: "unknown" } }, 404);
  const next = answers.shift() ?? { name: "eng-chat" };
  return Array.isArray(next) ? json({ detail: next[1] }, next[0]) : json(next);
});
/** The bodies sent to the update op, without the place and the dashboard's `consumer`. */
const sent = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === UPDATE)
    .map(([, init]) => {
      const {
        consumer: _consumer,
        org: _org,
        namespace: _namespace,
        ...body
      } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

const VIEW: MiningView = {
  mine_decisions: false,
  origin: "issue",
  default_reason: "origin_not_listed",
  select: [],
  exclude: [],
  daily_budget_usd: 25,
  daily_budget_default: true,
  spent_today_usd: 3.1,
  queued: 0,
  pending: 0,
  discovering: false,
  quiet_period_s: 21_600,
  quiet_period_default: true,
};
const NOTICE = "Loom now reads the public messages of this channel so that people in Engineering can search them.";

function source(mining: Partial<MiningView> | null, over: Partial<KnowledgeSourceDetail> = {}): KnowledgeSourceDetail {
  return {
    name: "eng-chat",
    kind: "linear",
    credential_mode: "shared",
    access: "namespace",
    documents: [],
    mine_decisions: mining?.mine_decisions ?? false,
    mining: mining === null ? undefined : { ...VIEW, ...mining },
    ...over,
  } as KnowledgeSourceDetail;
}

function shown(detail: KnowledgeSourceDetail, onShowWaiting?: () => void) {
  const onChanged = vi.fn();
  const block = (d: KnowledgeSourceDetail) => (
    <DecisionMining
      org="dev"
      namespace={ROLE_NAMESPACE}
      detail={d}
      onChanged={onChanged}
      onShowWaiting={onShowWaiting}
    />
  );
  const view = render(block(detail));
  return { onChanged, container: view.container, reload: (d: KnowledgeSourceDetail) => view.rerender(block(d)) };
}

beforeEach(() => {
  vi.clearAllMocks();
  answers = [];
  useStore.setState(roleState("admin"));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useStore.setState({ whoami: null, myNamespaces: null });
});

describe("DecisionMining", () => {
  // Fails when a reason, the selection or a budget line reads otherwise than inspect's.
  it("shows each reason, the selection with its item names, the budget and the quiet period", () => {
    shown(source({}));
    expect(
      screen.getByText("Off by default: issue sources are not mined until their decision quality check passes."),
    ).toBeInTheDocument();
    expect(screen.getByText("Mines everything")).toBeInTheDocument();
    expect(screen.getByText("Daily budget: $25 (deployment default)")).toBeInTheDocument();
    expect(screen.getByText("Spent today (UTC): $3.10")).toBeInTheDocument();
    expect(screen.getByText("Quiet period: 6 h (deployment default)")).toBeInTheDocument();
    cleanup();

    shown(
      source({
        mine_decisions: true,
        origin: "meeting",
        default_reason: "origin_listed",
        select: [{ field: "channels", values: [{ id: "C024BE91L", name: "#design" }] }],
        exclude: [{ facet: "label", values: ["draft"] }],
      }),
    );
    expect(screen.getByText("On by default: meeting sources pass the decision quality check.")).toBeInTheDocument();
    expect(screen.getByText("Mines: channels: #design (C024BE91L); excludes label: draft")).toBeInTheDocument();
    cleanup();

    shown(source({ default_reason: "set_by_admin" }));
    expect(screen.getByText("Set by an admin.")).toBeInTheDocument();
    cleanup();

    // A source stored before the reason was kept says none.
    shown(source({ default_reason: "" }));
    expect(screen.queryByText(/by default|Set by an admin/)).toBeNull();
  });

  it("shows the starting line, then the documents waiting, while mining is on", () => {
    const { reload } = shown(source({ mine_decisions: true, discovering: true, pending: 9 }));
    expect(
      screen.getByText("Starting: finding the source's documents. Mining starts once all are found, newest first."),
    ).toBeInTheDocument();
    reload(source({ mine_decisions: true, pending: 9 }));
    expect(
      screen.getByText("9 documents wait to be mined; a thread waits for the quiet period after its last message."),
    ).toBeInTheDocument();
    // Off, nothing is said of the documents.
    reload(source({ pending: 9 }));
    expect(screen.queryByText(/wait to be mined/)).toBeNull();
  });

  // Fails when a source whose counts the server withheld shows its 0 spend, queue or
  // pending documents as counts, or does not say they are not shown.
  it("says the counts are not shown in place of the spend and the documents waiting when withheld", () => {
    const { reload } = shown(
      source({ mine_decisions: true, pending: 0, queued: 0, spent_today_usd: 0 }, { counts_withheld: true }),
    );
    expect(screen.getByText(MINING_WITHHELD)).toBeInTheDocument();
    expect(screen.getByText("Daily budget: $25 (deployment default)")).toBeInTheDocument();
    expect(screen.queryByText(/^Spent today/)).toBeNull();
    expect(screen.queryByText(/^Queued:/)).toBeNull();
    reload(source({ mine_decisions: true, spent_today_usd: 0 }));
    expect(screen.queryByText(MINING_WITHHELD)).toBeNull();
    expect(screen.getByText("Spent today (UTC): $0")).toBeInTheDocument();
  });

  // Fails when a source whose mining is off says its mining counts are hidden: an off
  // switch mines nothing, so only its withheld spend is left out.
  it("says nothing of withheld counts while mining is off, and leaves the spend out", () => {
    shown(source({ mine_decisions: false, spent_today_usd: 0 }, { counts_withheld: true }));
    expect(screen.queryByText(MINING_WITHHELD)).toBeNull();
    expect(screen.getByText("Daily budget: $25 (deployment default)")).toBeInTheDocument();
    expect(screen.queryByText(/^Spent today/)).toBeNull();
  });

  it("says a budget of $0 pauses mining, in place of the budget and the spend", () => {
    shown(source({ daily_budget_usd: 0, daily_budget_default: false }));
    expect(screen.getByText("Paused: the daily budget is $0.")).toBeInTheDocument();
    expect(screen.queryByText(/^Daily budget:/)).toBeNull();
    expect(screen.queryByText(/^Spent today/)).toBeNull();
  });

  // Fails when a save sends a field it did not change, so the selection would change with
  // the budget, or the deployment default is sent as a value.
  it("sends only the budget on a budget save, and reset alone for the deployment default", async () => {
    const { onChanged, container } = shown(
      source({ mine_decisions: true, daily_budget_usd: 40, daily_budget_default: false }),
    );
    const user = userEvent.setup();
    const field = screen.getByLabelText(BUDGET_LABEL);
    await user.clear(field);
    await user.type(field, "50");
    await user.click(screen.getByRole("button", { name: SAVE_BUDGET }));
    await settle();
    expect(sent()).toEqual([{ name: "eng-chat", mining: { daily_budget_usd: 50 } }]);
    expect(onChanged).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: `${USE_DEFAULT} for the budget` }));
    await settle();
    expect(sent().at(-1)).toEqual({ name: "eng-chat", mining: { reset: ["daily_budget_usd"] } });
    expect(unlabeledControls(container)).toEqual([]);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when the busy state of a reset shows on the field's Save button instead of the
  // button pressed.
  it("shows the reset pressed as busy while its save runs, and not the Save beside it", async () => {
    let answer: (r: Response) => void = () => {};
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => (answer = resolve)));
    shown(
      source({ daily_budget_usd: 40, daily_budget_default: false, quiet_period_s: 600, quiet_period_default: false }),
    );
    const user = userEvent.setup();
    const reset = screen.getByRole("button", { name: `${USE_DEFAULT} for the budget` });
    await user.click(reset);
    expect(reset).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("button", { name: SAVE_BUDGET })).not.toHaveAttribute("aria-busy");
    expect(screen.getByRole("button", { name: `${USE_DEFAULT} for the quiet period` })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    answer(new Response(JSON.stringify({ name: "eng-chat" })));
    await settle();
    expect(reset).not.toHaveAttribute("aria-busy");
  });

  // Fails when a save starts while another runs: the first to end clears the busy state
  // of the one still in flight.
  it("starts no budget save while a quiet period save runs", async () => {
    let answer: (r: Response) => void = () => {};
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => (answer = resolve)));
    shown(source({ daily_budget_usd: 40, daily_budget_default: false }));
    const user = userEvent.setup();
    const quiet = screen.getByLabelText(QUIET_LABEL);
    await user.clear(quiet);
    await user.type(quiet, "90");
    await user.click(screen.getByRole("button", { name: SAVE_QUIET }));
    const budget = screen.getByLabelText(BUDGET_LABEL);
    await user.clear(budget);
    await user.type(budget, "50");
    await user.click(screen.getByRole("button", { name: SAVE_BUDGET }));
    expect(sent()).toEqual([{ name: "eng-chat", mining: { quiet_period_s: 5400 } }]);
    expect(screen.getByRole("button", { name: SAVE_QUIET })).toHaveAttribute("aria-busy", "true");
    answer(new Response(JSON.stringify({ name: "eng-chat" })));
    await settle();
    expect(sent()).toHaveLength(1);
  });

  it("sends the quiet period in seconds alone, and offers the default only for a value of its own", async () => {
    shown(source({}));
    expect(screen.queryByRole("button", { name: new RegExp(USE_DEFAULT) })).toBeNull();
    const user = userEvent.setup();
    const field = screen.getByLabelText(QUIET_LABEL);
    expect(field).toHaveValue("360");
    // An unchanged or malformed value sends nothing.
    await user.click(screen.getByRole("button", { name: SAVE_QUIET }));
    await user.clear(field);
    await user.type(field, "1.5");
    await user.click(screen.getByRole("button", { name: SAVE_QUIET }));
    await settle();
    expect(sent()).toEqual([]);
    await user.clear(field);
    await user.type(field, "90");
    await user.click(screen.getByRole("button", { name: SAVE_QUIET }));
    await settle();
    expect(sent()).toEqual([{ name: "eng-chat", mining: { quiet_period_s: 5400 } }]);
  });

  // Fails when a value the CLI or the API stored opens its field in the error state, or a
  // save with nothing typed rewrites it (90 s as 2 min).
  it("shows a stored budget past cents and a quiet period of whole seconds as unchanged", async () => {
    shown(source({ daily_budget_usd: 3.333, daily_budget_default: false, quiet_period_s: 90 }));
    const budget = screen.getByLabelText(BUDGET_LABEL);
    expect(budget).toHaveValue("3.333");
    expect(screen.queryByText(/^Type an amount/)).toBeNull();
    const quiet = screen.getByLabelText(QUIET_SECONDS_LABEL);
    expect(quiet).toHaveValue("90");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: SAVE_BUDGET }));
    await user.click(screen.getByRole("button", { name: SAVE_QUIET }));
    await settle();
    expect(sent()).toEqual([]);
    await user.type(budget, "3");
    expect(screen.getByText(/^Type an amount/)).toBeInTheDocument();
    await user.clear(quiet);
    await user.type(quiet, "120");
    await user.click(screen.getByRole("button", { name: SAVE_QUIET }));
    await settle();
    expect(sent()).toEqual([{ name: "eng-chat", mining: { quiet_period_s: 120 } }]);
  });

  it("turns mining on alone, and shows the starting line until the next read", async () => {
    const { onChanged } = shown(source({}));
    await userEvent.setup().click(screen.getByRole("switch", { name: SWITCH }));
    await settle();
    expect(sent()).toEqual([{ name: "eng-chat", mine_decisions: true }]);
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/^Starting: finding the source's documents/)).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: SWITCH })).toBeChecked();
  });

  // Fails when a rolling source's switch or its reader's line does not say that its
  // decisions, confirmed ones too, are purged with the window, when the switch does not
  // name the shortest window mining needs, or when an attested source that keeps no window
  // says so.
  it("says a rolling source's mining purges its decisions with the window", async () => {
    const drive = { kind: "gdrive", kind_options: { rolling_days: 14, rolling_rederive: true } };
    const { reload } = shown(source({}, drive));
    const help = /^On: decisions and what is derived from them are purged with the window/;
    expect(screen.getByText(help)).toHaveTextContent(/Needs a window of at least 4 days\.$/);
    await userEvent.setup().click(screen.getByRole("switch", { name: SWITCH }));
    await settle();
    expect(sent()).toEqual([{ name: "eng-chat", mine_decisions: true }]);
    reload(source({}, { ...drive, terms_attested_at: "2026-12-02T09:00:00Z", kind_options: {} }));
    expect(screen.queryByText(help)).toBeNull();
    cleanup();
    useStore.setState(roleState("viewer"));
    shown(source({ mine_decisions: true }, drive));
    expect(screen.getByText("On: decisions purged with the window, even when confirmed")).toBeInTheDocument();
    cleanup();
    shown(source({ mine_decisions: true }, { ...drive, terms_attested_at: "2026-12-02T09:00:00Z", kind_options: {} }));
    expect(screen.getByText("On")).toBeInTheDocument();
    cleanup();
    shown(source({}, drive));
    expect(screen.getByText("Off")).toBeInTheDocument();
  });

  // Fails when a rolling source's mining turns on with no question first, or after Cancel.
  it("asks before turning a rolling source on, and sends nothing on Cancel", async () => {
    const detail = source({ origin: "document", default_reason: "rolling", rolling: true }, { kind: "gdrive" });
    const { container } = render(
      <>
        <DecisionMining org="dev" namespace={ROLE_NAMESPACE} detail={detail} onChanged={() => {}} />
        <ConfirmViewport />
      </>,
    );
    expect(
      screen.getByText(
        "Off by default: this source keeps copies for a limited window, and decisions mined from it are removed with them.",
      ),
    ).toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(screen.getByRole("switch", { name: SWITCH }));
    let dialog = await screen.findByRole("dialog", { name: "Turn on decision mining?" });
    expect(within(dialog).getByText(ROLLING_MINING_WARNING)).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await settle();
    expect(sent()).toEqual([]);
    expect(screen.getByRole("switch", { name: SWITCH })).not.toBeChecked();
    await user.click(screen.getByRole("switch", { name: SWITCH }));
    dialog = await screen.findByRole("dialog", { name: "Turn on decision mining?" });
    await user.click(within(dialog).getByRole("button", { name: "Turn on" }));
    await settle();
    expect(sent()).toEqual([{ name: "eng-chat", mine_decisions: true }]);
    expect(unlabeledControls(container)).toEqual([]);
  });

  it("turns a rolling source off with no question", async () => {
    shown(source({ mine_decisions: true, default_reason: "set_by_admin", rolling: true }, { kind: "gdrive" }));
    await userEvent.setup().click(screen.getByRole("switch", { name: SWITCH }));
    await settle();
    expect(sent()).toEqual([{ name: "eng-chat", mine_decisions: false }]);
  });

  it("focuses the budget input from Raise the budget beside the queued documents", async () => {
    shown(source({ mine_decisions: true, queued: 120 }));
    expect(screen.getByText(/^Queued: 120 documents wait for the next day's budget/)).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: RAISE_BUDGET }));
    expect(document.activeElement).toBe(screen.getByLabelText(BUDGET_LABEL));
  });

  // Fails when a reader is offered a control the server refuses them, or misses a line.
  it("gives the inputs and Raise the budget to the place's administrator alone", async () => {
    const detail = source({ mine_decisions: true, queued: 120, daily_budget_default: false });
    await renderAsRoles(
      () => <DecisionMining org="dev" namespace={ROLE_NAMESPACE} detail={detail} onChanged={() => {}} />,
      ["viewer", "writer", "admin"],
      (role, s) => {
        const admin = role === "admin";
        expect(s.getByText(/^Queued: 120 documents/)).toBeInTheDocument();
        expect(s.getByText("Quiet period: 6 h (deployment default)")).toBeInTheDocument();
        expect(!!s.queryByRole("switch", { name: SWITCH })).toBe(admin);
        expect(!!s.queryByRole("button", { name: RAISE_BUDGET })).toBe(admin);
        expect(!!s.queryByLabelText(BUDGET_LABEL)).toBe(admin);
        expect(!!s.queryByLabelText(QUIET_LABEL)).toBe(admin);
        expect(!!s.queryByRole("button", { name: new RegExp(USE_DEFAULT) })).toBe(admin);
        if (!admin) expect(s.getByText("On")).toBeInTheDocument();
      },
    );
  });

  // Fails when a chat source's channels waiting for the mining notice go uncounted, or a
  // reader is offered the waiting list only its administrator confirms from.
  it("counts the channels waiting for the mining notice, a link to them for the administrator", async () => {
    const pending_notice = { count: 2, channels: ["C024BE91L", "C0B2E7Q1R"], notice_sha256: "0".repeat(64) };
    const detail = source({ mine_decisions: true, origin: "chat", pending_notice }, { kind: "slack" });
    const line = "Waiting for the mining notice: 2 channels";
    const onShowWaiting = vi.fn();
    await renderAsRoles(
      () => (
        <DecisionMining
          org="dev"
          namespace={ROLE_NAMESPACE}
          detail={detail}
          onChanged={() => {}}
          onShowWaiting={onShowWaiting}
        />
      ),
      ["viewer", "writer", "admin"],
      (role, s) => {
        expect(s.getByText(line)).toBeInTheDocument();
        expect(!!s.queryByRole("button", { name: line })).toBe(role === "admin");
      },
    );
    shown(detail, onShowWaiting);
    await userEvent.setup().click(screen.getByRole("button", { name: line }));
    expect(onShowWaiting).toHaveBeenCalledOnce();
    cleanup();

    shown(source({ mine_decisions: true, origin: "chat" }, { kind: "slack" }), onShowWaiting);
    expect(screen.queryByText(/^Waiting for the mining notice/)).toBeNull();
  });

  it("shows why a source that cannot mine is not mined, with no switch or other line", () => {
    shown(
      source(
        { not_mined: "A person's connected account is never mined for decisions." },
        { credential_mode: "connected", access: "mirrored" },
      ),
    );
    expect(
      screen.getByText("Not mined: A person's connected account is never mined for decisions."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("switch")).toBeNull();
    expect(screen.queryByText(/^Daily budget|^Quiet period|^Mines/)).toBeNull();
    expect(screen.queryByText(PER_ITEM_MINING_LINE)).toBeNull();
  });

  // Fails when a mirrored or observed source's block hides its switch, or does not say that
  // only the people each item's list admits read its decisions.
  it("gives a mirrored or observed source its switch and says who reads its decisions", () => {
    shown(source({ mine_decisions: true, origin: "chat" }, { kind: "slack", access: "mirrored" }));
    expect(screen.getByRole("switch", { name: SWITCH })).toBeChecked();
    expect(screen.getByText(PER_ITEM_MINING_LINE)).toBeInTheDocument();
    cleanup();
    shown(source({ mine_decisions: false }, { access: "observed" }));
    expect(screen.getByText(PER_ITEM_MINING_LINE)).toBeInTheDocument();
    cleanup();
    shown(source({ mine_decisions: true }));
    expect(screen.queryByText(PER_ITEM_MINING_LINE)).toBeNull();
  });

  // Fails when a mirrored or observed source, whose mining counts no caller is shown, shows
  // its 0 spend, queue or pending documents as counts, or says why as for withheld labels.
  it("says a mirrored or observed source's mining counts are not shown to anyone", () => {
    shown(source({ mine_decisions: true, spent_today_usd: 0 }, { access: "mirrored" }));
    expect(screen.getByText(MINING_PER_ITEM_WITHHELD)).toBeInTheDocument();
    expect(screen.queryByText(MINING_WITHHELD)).toBeNull();
    expect(screen.queryByText(/^Spent today/)).toBeNull();
    expect(screen.queryByText(/^Queued:/)).toBeNull();
    cleanup();
    shown(source({ mine_decisions: true, spent_today_usd: 0 }));
    expect(screen.queryByText(MINING_PER_ITEM_WITHHELD)).toBeNull();
    expect(screen.getByText("Spent today (UTC): $0")).toBeInTheDocument();
  });

  // Fails when an older server's real counts for a mirrored or observed source show: its
  // spend, its queue, its documents waiting or its discovery.
  it("shows none of an older server's counts for a mirrored or observed source", () => {
    const counts = { mine_decisions: true, queued: 3, pending: 5, spent_today_usd: 1.5, discovering: true };
    for (const access of ["mirrored", "observed"] as const) {
      shown(source(counts, { access }));
      expect(screen.getByText(MINING_PER_ITEM_WITHHELD)).toBeInTheDocument();
      expect(screen.queryByText(/^Spent today/)).toBeNull();
      expect(screen.queryByText(/^Queued:/)).toBeNull();
      expect(screen.queryByText(/wait to be mined/)).toBeNull();
      expect(screen.queryByText(MINING_DISCOVERING)).toBeNull();
      cleanup();
    }
    shown(source({ ...counts, discovering: false }));
    expect(screen.getByText("Spent today (UTC): $1.50")).toBeInTheDocument();
    expect(screen.getByText(/^Queued: 3 documents wait/)).toBeInTheDocument();
  });

  it("shows nothing for an answer without the view", () => {
    shown(source(null));
    expect(screen.queryByText("Decision mining")).toBeNull();
  });

  // Fails when a switch an older server ignored reads as saved, or its line shows the wire name.
  it("says a switch or an option the server did not apply in its own words", async () => {
    answers = [{ name: "eng-chat", ignored_args: ["mine_decisions"] }];
    const { onChanged } = shown(source({}));
    await userEvent.setup().click(screen.getByRole("switch", { name: SWITCH }));
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(
      /Not applied by this server: Mine decisions from these documents/,
    );
    expect(onChanged).not.toHaveBeenCalled();
    expect(screen.queryByText(/^Starting/)).toBeNull();
    cleanup();
    answers = [{ name: "eng-chat", ignored_args: ["mining"] }];
    shown(source({ mine_decisions: true }));
    const user = userEvent.setup();
    await user.clear(screen.getByLabelText(BUDGET_LABEL));
    await user.type(screen.getByLabelText(BUDGET_LABEL), "10");
    await user.click(screen.getByRole("button", { name: SAVE_BUDGET }));
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(/Not applied by this server: the decision mining options/);
  });

  it("shows the server's refusal and stays as it was", async () => {
    answers = [[503, { code: "OVERLOADED", message: "rollout_incomplete: every Loom process mines with a budget" }]];
    shown(source({ mine_decisions: true }));
    const user = userEvent.setup();
    await user.clear(screen.getByLabelText(BUDGET_LABEL));
    await user.type(screen.getByLabelText(BUDGET_LABEL), "10");
    await user.click(screen.getByRole("button", { name: SAVE_BUDGET }));
    await settle();
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.getByLabelText(BUDGET_LABEL)).toHaveValue("10");
  });

  // Fails when a switch that rewrote a chat source's notice leaves the members told the
  // old text, the read channels left waiting go unsaid, or the save's count outlives the
  // view read after it.
  it("shows the notice a chat source's switch rewrote, with the channels waiting for it until the next read", async () => {
    const waiting = { id: "C0123ABCD", name: "design", status: "mining_pending_notice", read_from: "" };
    answers = [
      {
        name: "eng-chat",
        notice: `${NOTICE} A language model reads the messages to record decisions.`,
        hint: "Post this notice in each listed channel, then confirm them.",
        channels: [waiting, { ...waiting, id: "C0456EFGH", name: "eng-api" }],
      },
    ];
    const onShowWaiting = vi.fn();
    const chat = {
      kind: "slack",
      notice: NOTICE,
      channels: [{ id: "C0123ABCD", name: "design", status: "ok", read_from: "" }],
    };
    const { container, reload } = shown(
      source({ origin: "chat" }, chat as Partial<KnowledgeSourceDetail>),
      onShowWaiting,
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole("switch", { name: SWITCH }));
    await settle();
    expect(screen.getByRole("status")).toHaveTextContent("Post this notice in each listed channel, then confirm them.");
    expect(screen.getByText("The notice changed. Post the new text in #design:")).toBeInTheDocument();
    expect(screen.queryByText(/^Waiting for the mining notice/)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "2 channels wait for the mining notice" }));
    expect(onShowWaiting).toHaveBeenCalledOnce();
    // One channel was confirmed before the view was read again: the view counts the rest.
    const pending_notice = { count: 1, channels: ["C0456EFGH"], notice_sha256: "0".repeat(64) };
    reload(source({ origin: "chat", mine_decisions: true, pending_notice }, chat as Partial<KnowledgeSourceDetail>));
    expect(screen.getByRole("button", { name: "Waiting for the mining notice: 1 channel" })).toBeInTheDocument();
    expect(screen.queryByText(/waits? for the mining notice/)).toBeNull();
    expect(screen.getByText("The notice changed. Post the new text in #design:")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByText(/^The notice changed/)).toBeNull();
    cleanup();

    // A notice the switch left as it was is not shown again.
    answers = [{ name: "eng-chat", notice: NOTICE }];
    shown(source({ origin: "chat", mine_decisions: true }, chat as Partial<KnowledgeSourceDetail>));
    await user.click(screen.getByRole("switch", { name: SWITCH }));
    await settle();
    expect(sent().at(-1)).toEqual({ name: "eng-chat", mine_decisions: false });
    expect(screen.queryByText(/^The notice changed/)).toBeNull();
  });
});
