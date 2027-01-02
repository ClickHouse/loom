// The Review queue's Entity suggestions tab: each pair's ends and evidence, an example or a
// preview whose read ran out of time, the dry run a decision opens with and its commit, the
// kept end of two records, a refusal in words and the list read again when it says the list
// is stale, a revoke of a decided pair by the decision that holds it or, when none does, by
// its two addresses, the states and kinds, a Load more the filters outran, and the role; and
// a re-resolved mention in words, its rules named when only they change.
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../../api";
import {
  entityDecide,
  listEntityKinds,
  listEntitySuggestions,
  type AddressDecisionView,
  type DecideAnswer,
  type ReResolved,
  type SuggestedPair,
  type SuggestionsAnswer,
} from "../../api/entity";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import {
  DECISION_GONE,
  EMPTY,
  EXAMPLE_UNREAD,
  EntitySuggestionsPanel,
  INTRO,
  KEEP_LABEL,
  KIND_FILTER,
  NO_EXAMPLE,
  NO_KINDS,
  NOT_IN_FORCE,
  PAIR_CHANGED,
  PREVIEW_UNREAD,
  UNKNOWN,
  movedLine,
} from "./EntitySuggestionsTab";

vi.mock("../../api/entity", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/entity")>()),
  listEntitySuggestions: vi.fn(),
  listEntityKinds: vi.fn(),
  entityDecide: vi.fn(),
}));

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

const BILLING = "entity:service/billing";
const PAY = "entity:service/pay";

const pair = (over: Partial<SuggestedPair> = {}): SuggestedPair => ({
  kind: "service",
  left: BILLING,
  right: PAY,
  left_view: {
    end: "record",
    names: ["Billing"],
    origin: "catalog:repos/list",
    partition: "",
    state: "live",
  },
  right_view: {
    end: "mention",
    text: "pay",
    example_item: "kb://docs/a.md",
    example_namespace: "docs",
  },
  pair_kind: "mention_record",
  evidence: { shared_keys: ["handle"], name_score: 0.8, co_mentions: 2 },
  state: "open",
  opened_at: "2026-05-01T12:00:00Z",
  ...over,
});
const answer = (pairs: SuggestedPair[], over: Partial<SuggestionsAnswer> = {}): SuggestionsAnswer => ({
  pairs,
  open_total: pairs.length,
  dropped_total: 0,
  next_cursor: null,
  ...over,
});
const preview: DecideAnswer = {
  dry_run: true,
  applied: false,
  re_resolved: [
    {
      item: "kb://docs/a.md",
      namespace: "docs",
      address: PAY,
      before: { targets: [], strength: "lead", outcome: "unresolved" },
      after: { targets: [BILLING], strength: "strong", outcome: "exact", rule: "decision:d1" },
    },
  ],
  re_resolved_total: 1,
  re_resolved_capped: false,
};
const D1: AddressDecisionView = {
  decision_id: "d1",
  decision: "same",
  left: BILLING,
  right: PAY,
  pair_kind: "mention_record",
  keep: BILLING,
  actor: "ana",
  decided_at: "2026-05-01T12:00:00Z",
};
const D1_REVOKED: AddressDecisionView = { ...D1, revoked_at: "2026-05-02T12:00:00Z", revoked_by: "ana" };

beforeEach(() => {
  resetNamespaceRoleCache();
  vi.mocked(listEntitySuggestions).mockReset();
  vi.mocked(listEntityKinds).mockReset();
  vi.mocked(listEntityKinds).mockResolvedValue(["person", "service"]);
  vi.mocked(entityDecide).mockReset();
  useStore.setState({ reviewDecisions: 0 });
});
afterEach(cleanup);

describe("EntitySuggestionsPanel", () => {
  it("words each pair's ends before their addresses, linking a mention's example to the Library", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockResolvedValue(
      answer([pair(), pair({ right: "entity:service/pa", right_view: { end: "mention", text: "pa" } })]),
    );
    const { container } = render(<EntitySuggestionsPanel />);
    const [record] = await screen.findAllByText("Billing (record from catalog:repos/list)");
    expect(screen.getByText(INTRO)).toBeTruthy();
    const [address] = screen.getAllByText(BILLING);
    expect(record.compareDocumentPosition(address) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // The example sits in another namespace than the page's: the link opens it there.
    const example = screen.getByRole("link", { name: "kb://docs/a.md" });
    const [path, query] = (example.getAttribute("href") ?? "").split("?");
    expect(path).toBe("/library");
    expect(Object.fromEntries(new URLSearchParams(query))).toEqual({ namespace: "docs", doc: "kb://docs/a.md" });
    expect(screen.getByText(`"pa" (name only), ${NO_EXAMPLE}`)).toBeTruthy();
    // No end links to the Graph: the one link is the example's.
    expect(screen.getAllByRole("link")).toEqual([example]);
    expect(screen.getAllByText("name match 80%; shared keys: handle; mentioned together 2 times")).toHaveLength(2);
    expect(vi.mocked(listEntitySuggestions).mock.calls[0][1]).toEqual({ state: "open", limit: 50 });
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says a name-only end's example was not read on a page whose example read ran out of time", async () => {
    seed("admin");
    const bare = (right: string, text: string) => pair({ right, right_view: { end: "mention", text } });
    vi.mocked(listEntitySuggestions).mockImplementation(async (_scope, input) =>
      input.cursor
        ? answer([bare("entity:service/pb", "pb")])
        : answer([pair(), bare("entity:service/pa", "pa")], {
            next_cursor: "c1",
            degraded: ["identity: mention_examples_unread"],
          }),
    );
    render(<EntitySuggestionsPanel />);
    expect(await screen.findByText(`"pa" (name only), ${EXAMPLE_UNREAD}`)).toBeTruthy();
    expect(screen.getByRole("link", { name: "kb://docs/a.md" })).toBeTruthy();
    // A later page that read its examples whole says no example of its own end; the end of
    // the page before still says its example was not read.
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText(`"pb" (name only), ${NO_EXAMPLE}`)).toBeTruthy();
    expect(screen.getByText(`"pa" (name only), ${EXAMPLE_UNREAD}`)).toBeTruthy();
  });

  it("lists one entity kind when one is picked", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([pair()]));
    render(<EntitySuggestionsPanel />);
    await screen.findByText("Billing (record from catalog:repos/list)");
    await userEvent.click(await screen.findByLabelText(KIND_FILTER));
    // Click UI's Select items carry no option role.
    const item = await waitFor(() => {
      const el = document.querySelector<HTMLElement>('[cui-select-item][data-value="service"]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    await userEvent.click(item);
    await waitFor(() =>
      expect(vi.mocked(listEntitySuggestions).mock.calls.at(-1)?.[1]).toEqual({
        state: "open",
        limit: 50,
        kind: "service",
      }),
    );
  });

  it("says when the namespace has no entity kinds", async () => {
    seed("admin");
    vi.mocked(listEntityKinds).mockResolvedValue([]);
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([]));
    render(<EntitySuggestionsPanel />);
    expect(await screen.findByText(NO_KINDS)).toBeTruthy();
    expect(screen.queryByText(EMPTY.open)).toBeNull();
  });

  it("opens a decision with its dry run and commits it with a reason", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([pair()]));
    vi.mocked(entityDecide)
      .mockResolvedValueOnce(preview)
      .mockResolvedValueOnce({ ...preview, dry_run: false, applied: true });
    render(<EntitySuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: `Same entity 1: ${BILLING} and ${PAY}` }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("1 mention you can read resolves differently.")).toBeTruthy();
    expect(within(dialog).getByText(`docs: kb://docs/a.md: unresolved → ${BILLING}`)).toBeTruthy();
    expect(vi.mocked(entityDecide).mock.calls[0][1]).toEqual({ decision: "same", entity: BILLING, other: PAY });
    expect(within(dialog).getByText(`Shown as ${BILLING}.`)).toBeTruthy();
    const confirm = within(dialog).getByRole("button", { name: "Confirm" });
    expect(confirm.hasAttribute("disabled") || confirm.getAttribute("aria-disabled") === "true").toBe(true);
    await userEvent.type(within(dialog).getByLabelText("Reason"), "one service");
    await userEvent.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(vi.mocked(entityDecide)).toHaveBeenCalledTimes(2));
    expect(vi.mocked(entityDecide).mock.calls[1][1]).toMatchObject({
      dry_run: false,
      reason: "one service",
    });
    await waitFor(() => expect(useStore.getState().reviewDecisions).toBe(1));
    await waitFor(() => expect(vi.mocked(listEntitySuggestions)).toHaveBeenCalledTimes(2));
  });

  it("says the mentions a decision changes could not be read in time, and still commits it", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([pair()]));
    const unread: DecideAnswer = {
      ...preview,
      re_resolved: null,
      re_resolved_total: null,
      degraded: ["identity: mention_preview_unread"],
    };
    vi.mocked(entityDecide)
      .mockResolvedValueOnce(unread)
      .mockResolvedValueOnce({ ...unread, dry_run: false, applied: true });
    render(<EntitySuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: `Same entity 1: ${BILLING} and ${PAY}` }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(PREVIEW_UNREAD)).toBeTruthy();
    expect(within(dialog).queryByText(/mentions? you can read/)).toBeNull();
    await userEvent.type(within(dialog).getByLabelText("Reason"), "one service");
    await userEvent.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(vi.mocked(entityDecide)).toHaveBeenCalledTimes(2));
  });

  it("says which decision blocks a pair", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([pair()]));
    vi.mocked(entityDecide).mockRejectedValue(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "blocked",
        detail: {
          reason: "blocking_decisions",
          blocking_decisions: [
            {
              decision_id: "d1",
              decision: "same",
              names: [BILLING, PAY],
              actor: "ana",
              decided_at: "2026-05-01T12:00:00Z",
            },
          ],
        },
      }),
    );
    render(<EntitySuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: `Different 1: ${BILLING} and ${PAY}` }));
    const dialog = await screen.findByRole("dialog");
    expect((await within(dialog).findByRole("alert")).textContent).toContain("Ana recorded these as the same entity");
  });

  it("lets the admin pick which of two records the pair is shown as, and previews that", async () => {
    seed("admin");
    const records = pair({
      right: "entity:service/payments",
      right_view: { end: "record", names: ["Payments"], origin: "catalog:repos/list", state: "live" },
      pair_kind: "record_record",
    });
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([records]));
    vi.mocked(entityDecide).mockResolvedValue(preview);
    render(<EntitySuggestionsPanel />);
    await userEvent.click(
      await screen.findByRole("button", { name: `Same entity 1: ${BILLING} and entity:service/payments` }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(KEEP_LABEL)).toBeTruthy();
    expect(within(dialog).getByText("Shown as entity:service/payments.")).toBeTruthy();
    await waitFor(() => expect(vi.mocked(entityDecide).mock.calls[0][1]).toMatchObject({ keep: "other" }));
    await userEvent.click(within(dialog).getByRole("radio", { name: "Billing (record from catalog:repos/list)" }));
    expect(within(dialog).getByText(`Shown as ${BILLING}.`)).toBeTruthy();
    await waitFor(() => expect(vi.mocked(entityDecide).mock.calls.at(-1)?.[1]).toMatchObject({ keep: "entity" }));
  });

  it("says a pair changed and reads the list again", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([pair()]));
    vi.mocked(entityDecide).mockRejectedValue(
      new ApiError({ status: 422, code: "VALIDATION_ERROR", message: "changed", detail: { reason: "pair_invalid" } }),
    );
    render(<EntitySuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: `Same entity 1: ${BILLING} and ${PAY}` }));
    const dialog = await screen.findByRole("dialog");
    expect((await within(dialog).findByRole("alert")).textContent).toBe(PAIR_CHANGED);
    await waitFor(() => expect(vi.mocked(listEntitySuggestions)).toHaveBeenCalledTimes(2));
  });

  it("revokes a decided pair by the decision that holds it", async () => {
    seed("admin");
    // The list says decided for a pair a decision holds, even one whose suggestion row a
    // failed commit left open.
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([pair({ state: "decided", decision: D1 })]));
    vi.mocked(entityDecide)
      .mockResolvedValueOnce({ ...preview, address_decision: D1 })
      .mockResolvedValueOnce({ ...preview, dry_run: false, applied: true, address_decision: D1_REVOKED });
    render(<EntitySuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: `Revoke 1: ${BILLING} and ${PAY}` }));
    expect(screen.queryByText(NOT_IN_FORCE)).toBeNull();
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("1 mention you can read resolves differently.")).toBeTruthy();
    expect(vi.mocked(entityDecide).mock.calls[0][1]).toEqual({ decision: "revoke", decision_id: "d1" });
    await userEvent.type(within(dialog).getByLabelText("Reason"), "two services");
    await userEvent.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(vi.mocked(entityDecide)).toHaveBeenCalledTimes(2));
    expect(vi.mocked(entityDecide).mock.calls[1][1]).toEqual({
      decision: "revoke",
      decision_id: "d1",
      dry_run: false,
      reason: "two services",
    });
    await waitFor(() => expect(vi.mocked(listEntitySuggestions)).toHaveBeenCalledTimes(2));
  });

  it("finishes the revoke of a decided pair no decision holds by its two addresses", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([pair({ state: "decided" })]));
    const again: DecideAnswer = {
      dry_run: true,
      applied: false,
      address_decision: D1_REVOKED,
      re_resolved: [],
      re_resolved_total: 0,
      re_resolved_capped: false,
    };
    vi.mocked(entityDecide)
      .mockResolvedValueOnce(again)
      .mockResolvedValueOnce({ ...again, dry_run: false });
    render(<EntitySuggestionsPanel />);
    expect(await screen.findByText(NOT_IN_FORCE)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: `Revoke 1: ${BILLING} and ${PAY}` }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("0 mentions you can read resolve differently.")).toBeTruthy();
    expect(vi.mocked(entityDecide).mock.calls[0][1]).toEqual({ decision: "revoke", entity: BILLING, other: PAY });
    await userEvent.type(within(dialog).getByLabelText("Reason"), "finish the revoke");
    await userEvent.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(vi.mocked(entityDecide)).toHaveBeenCalledTimes(2));
    expect(vi.mocked(entityDecide).mock.calls[1][1]).toEqual({
      decision: "revoke",
      entity: BILLING,
      other: PAY,
      dry_run: false,
      reason: "finish the revoke",
    });
    await waitFor(() => expect(vi.mocked(listEntitySuggestions)).toHaveBeenCalledTimes(2));
  });

  it("finds the list stale when a revoke by addresses meets a decision made since", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([pair({ state: "decided" })]));
    vi.mocked(entityDecide).mockResolvedValue({ ...preview, address_decision: D1 });
    render(<EntitySuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: `Revoke 1: ${BILLING} and ${PAY}` }));
    const dialog = await screen.findByRole("dialog");
    expect((await within(dialog).findByRole("alert")).textContent).toBe(PAIR_CHANGED);
    expect(within(dialog).queryByText("1 mention you can read resolves differently.")).toBeNull();
    const confirm = within(dialog).getByRole("button", { name: "Confirm" });
    expect(confirm.hasAttribute("disabled") || confirm.getAttribute("aria-disabled") === "true").toBe(true);
    await waitFor(() => expect(vi.mocked(listEntitySuggestions)).toHaveBeenCalledTimes(2));
  });

  it("says a decision to revoke is gone and reads the list again", async () => {
    seed("admin");
    const decided = pair({ state: "decided", decision: D1 });
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([decided]));
    vi.mocked(entityDecide).mockRejectedValue(
      new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "no decision" }),
    );
    render(<EntitySuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: `Revoke 1: ${BILLING} and ${PAY}` }));
    const dialog = await screen.findByRole("dialog");
    expect((await within(dialog).findByRole("alert")).textContent).toBe(DECISION_GONE);
    expect(vi.mocked(entityDecide).mock.calls[0][1]).toEqual({ decision: "revoke", decision_id: "d1" });
    await waitFor(() => expect(vi.mocked(listEntitySuggestions)).toHaveBeenCalledTimes(2));
  });

  it("drops a Load more the state outran", async () => {
    seed("admin");
    let finish: (a: SuggestionsAnswer) => void = () => {};
    vi.mocked(listEntitySuggestions).mockImplementation(async (_scope, input) => {
      if (input.cursor) return new Promise<SuggestionsAnswer>((resolve) => (finish = resolve));
      return input.state === "open" ? answer([pair()], { next_cursor: "c1" }) : answer([]);
    });
    render(<EntitySuggestionsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await userEvent.click(screen.getByRole("radio", { name: "Dropped" }));
    expect(await screen.findByText(EMPTY.dropped)).toBeTruthy();
    await act(async () => finish(answer([pair({ right: "entity:service/late" })])));
    expect(screen.queryByText("entity:service/late")).toBeNull();
    expect(screen.getByText(EMPTY.dropped)).toBeTruthy();
  });

  it("lists another state, with nothing in it said", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockResolvedValue(answer([]));
    render(<EntitySuggestionsPanel />);
    expect(await screen.findByText(EMPTY.open)).toBeTruthy();
    await userEvent.click(screen.getByRole("radio", { name: "Dropped" }));
    expect(await screen.findByText(EMPTY.dropped)).toBeTruthy();
    expect(vi.mocked(listEntitySuggestions).mock.calls.at(-1)?.[1]).toEqual({
      state: "dropped",
      limit: 50,
    });
  });

  it("tells a role below admin what it needs, and reads nothing", async () => {
    seed("writer");
    render(<EntitySuggestionsPanel />);
    expect(await screen.findByText(/admin/)).toBeTruthy();
    expect(vi.mocked(listEntitySuggestions)).not.toHaveBeenCalled();
  });

  it("says when a server does not serve the list yet", async () => {
    seed("admin");
    vi.mocked(listEntitySuggestions).mockRejectedValue(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    render(<EntitySuggestionsPanel />);
    expect(await screen.findByText(UNKNOWN)).toBeTruthy();
  });
});

describe("movedLine", () => {
  const mention = { item: "kb://docs/a.md", namespace: "docs", address: PAY };
  const lead = { targets: [BILLING, PAY], strength: "lead", outcome: "tied" };

  it("names each side's rule when only the rule changes", () => {
    const r: ReResolved = { ...mention, before: { ...lead, rule: "context:region" }, after: lead };
    expect(movedLine(r)).toBe(`docs: kb://docs/a.md: ${BILLING}, ${PAY} (context:region) → ${BILLING}, ${PAY}`);
  });

  it("leaves the rules out when the targets move", () => {
    const r: ReResolved = {
      ...mention,
      before: { ...lead, rule: "context:region" },
      after: { targets: [BILLING], strength: "strong", outcome: "exact", rule: "decision:d1" },
    };
    expect(movedLine(r)).toBe(`docs: kb://docs/a.md: ${BILLING}, ${PAY} → ${BILLING}`);
  });
});
