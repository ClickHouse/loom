/** A source's Answer in team channels in its Access section: the stored bindings shown, a
 *  check sent as `audience_admission` with `dry_run` and its counts shown, Save sending the
 *  same list with the check's hash, a change after a check needing a new one, a reload of
 *  an equal list keeping the draft, and a server that ignored the field shown as not
 *  applied. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  ADD_BINDING,
  AUDIENCE_NONE,
  AUDIENCE_SAVED,
  type AudienceEnrolment,
  CHECK_AUDIENCE,
  SAVE_AUDIENCE,
} from "../../lib/audienceAdmission";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ROLE_NAMESPACE, roleState } from "../../test/renderAsRoles";
import { act, cleanup, render, screen } from "../../test/rtl";
import { AudienceAdmission } from "./AudienceAdmission";

const UPDATE = "/v1/knowledge.source.update";
const HASH = "a".repeat(64);

type Answer = Record<string, unknown> | [number, unknown];
let answers: Answer[];
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path !== UPDATE) return json({ detail: { code: "NOT_FOUND", message: "unknown" } }, 404);
  const next = answers.shift() ?? { name: "handbook" };
  return Array.isArray(next) ? json({ detail: next[1] }, next[0]) : json(next);
});
const sent = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === UPDATE)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

const STORED: AudienceEnrolment[] = [
  {
    bot: "helpdesk",
    bindings: [{ group: "group:support", conversation: "C100", host_enforced: false, accountable: "ada@example.com" }],
  },
];
const KEPT = [
  { bot: "helpdesk", bindings: [{ group: "group:support", conversation: "C100", accountable: "ada@example.com" }] },
];
const PREVIEW = {
  name: "handbook",
  audience_admission: {
    enrolments: STORED,
    min_members: 2,
    max_members: 50,
    bindings: [
      {
        bot: "helpdesk",
        group: "group:support",
        conversation: "C100",
        host_enforced: false,
        accountable: "ada@example.com",
        conversation_state: "private",
        members: 4,
        members_within_bounds: true,
        members_presenting: null,
        accountable_presenting: null,
        items: 12,
        items_admitted: 7,
        items_members: 9,
        items_accountable: 10,
        warnings: ["accountable_reads_fewer"],
      },
    ],
    bots: [{ bot: "helpdesk", isolates_contexts: false, write_cost: "Writes are labelled.", remedy: "" }],
    preview_sha256: HASH,
  },
};

function shown(enrolments = STORED) {
  const onSaved = vi.fn();
  render(
    <AudienceAdmission
      org="dev"
      namespace={ROLE_NAMESPACE}
      name="handbook"
      enrolments={enrolments}
      onSaved={onSaved}
    />,
  );
  return { onSaved };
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
});

describe("Answer in team channels", () => {
  // Fails when Save sends a list other than the one checked, or without the check's hash.
  it("checks the list, shows what each binding admits, and saves it with the hash", async () => {
    const user = userEvent.setup();
    const { onSaved } = shown();
    expect(screen.getByText(/helpdesk · group:support in C100 · accountable: ada@example.com/)).toBeInTheDocument();
    answers = [PREVIEW, { name: "handbook", audience_admission: { ...PREVIEW.audience_admission, bindings: [] } }];
    await user.click(screen.getByRole("button", { name: CHECK_AUDIENCE }));
    await settle();
    expect(screen.getByText(/4 members; 7 of 12 items admitted/)).toBeInTheDocument();
    expect(screen.getByText("ada@example.com is on 10 of 12 items' lists")).toBeInTheDocument();
    expect(screen.getByText(/may read fewer of the items/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: SAVE_AUDIENCE }));
    await settle();
    const base = { org: "dev", namespace: ROLE_NAMESPACE, name: "handbook" };
    expect(sent()).toEqual([
      { ...base, audience_admission: KEPT, dry_run: true },
      { ...base, audience_admission: KEPT, preview_sha256: HASH },
    ]);
    expect(onSaved).toHaveBeenCalled();
    expect(screen.getByText(AUDIENCE_SAVED)).toBeInTheDocument();
  });

  // Fails when a binding added after a check could be saved under the old hash.
  it("needs a new check after the list changes, and sends a host-enforced binding with no conversation", async () => {
    const user = userEvent.setup();
    shown([]);
    answers = [PREVIEW];
    await user.click(screen.getByRole("button", { name: CHECK_AUDIENCE }));
    await settle();
    await user.type(screen.getByLabelText("Bot"), "helpdesk");
    await user.type(screen.getByLabelText("Team (group:<id>)"), "ops");
    await user.click(screen.getByLabelText(/host keeps its answers/));
    await user.click(screen.getByRole("button", { name: ADD_BINDING }));
    await user.click(screen.getByRole("button", { name: SAVE_AUDIENCE }));
    await settle();
    expect(sent()).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: CHECK_AUDIENCE }));
    await settle();
    expect(sent()[1]).toMatchObject({
      audience_admission: [{ bot: "helpdesk", bindings: [{ group: "group:ops", host_enforced: true }] }],
      dry_run: true,
    });
  });

  // Fails when a binding the draft already holds is listed twice, which sends it twice and
  // gives two rows the same key.
  it("lists a binding added again once", async () => {
    const user = userEvent.setup();
    shown();
    await user.type(screen.getByLabelText("Bot"), "helpdesk");
    await user.type(screen.getByLabelText("Team (group:<id>)"), "support");
    await user.type(screen.getByLabelText("Conversation id"), "C100");
    await user.type(screen.getByLabelText("Accountable person"), "ada@example.com");
    await user.click(screen.getByRole("button", { name: ADD_BINDING }));
    expect(screen.getAllByRole("button", { name: /^Remove / })).toHaveLength(1);
    answers = [PREVIEW];
    await user.click(screen.getByRole("button", { name: CHECK_AUDIENCE }));
    await settle();
    expect(sent()[0]).toMatchObject({ audience_admission: KEPT, dry_run: true });
  });

  // Fails when a reload that answers an equal list, as one after a save of the source's
  // tier or acknowledgement does, drops the unsaved bindings and their check.
  it("keeps the draft and its check over a reload of an equal list, and takes a changed one", async () => {
    const user = userEvent.setup();
    const card = (enrolments: AudienceEnrolment[]) => (
      <AudienceAdmission
        org="dev"
        namespace={ROLE_NAMESPACE}
        name="handbook"
        enrolments={enrolments}
        onSaved={vi.fn()}
      />
    );
    const { rerender } = render(card(STORED));
    await user.type(screen.getByLabelText("Bot"), "helpdesk");
    await user.type(screen.getByLabelText("Team (group:<id>)"), "ops");
    await user.click(screen.getByLabelText(/host keeps its answers/));
    await user.click(screen.getByRole("button", { name: ADD_BINDING }));
    answers = [PREVIEW];
    await user.click(screen.getByRole("button", { name: CHECK_AUDIENCE }));
    await settle();
    rerender(card(structuredClone(STORED)));
    expect(screen.getAllByRole("button", { name: /^Remove / })).toHaveLength(2);
    expect(screen.getByText(/4 members; 7 of 12 items admitted/)).toBeInTheDocument();
    rerender(card([]));
    expect(screen.getByText(AUDIENCE_NONE)).toBeInTheDocument();
    expect(screen.queryByText(/items admitted/)).not.toBeInTheDocument();
  });

  // Fails when an observed source's check hides how many members present, or that the
  // accountable person does not; the CLI's dry run prints the same lines.
  it("shows on an observed source how many members present and whether the accountable person does", async () => {
    const user = userEvent.setup();
    shown();
    const [binding] = PREVIEW.audience_admission.bindings;
    const observed = {
      ...binding,
      members_presenting: 3,
      accountable_presenting: false,
      warnings: ["members_not_presenting", "accountable_not_presenting"],
    };
    answers = [{ ...PREVIEW, audience_admission: { ...PREVIEW.audience_admission, bindings: [observed] } }];
    await user.click(screen.getByRole("button", { name: CHECK_AUDIENCE }));
    await settle();
    expect(
      screen.getByText("3 of 4 members present; items are admitted only when all of group:support present"),
    ).toBeInTheDocument();
    expect(screen.getByText("ada@example.com presents: no")).toBeInTheDocument();
    expect(screen.queryByText(/items' lists/)).not.toBeInTheDocument();
  });

  // Fails when a group that does not resolve is shown outside the bounds, or a conversation
  // whose member list does not read looks ready; the CLI's dry run prints the same words.
  it("shows a group that does not resolve as unknown and warns of a conversation it cannot read", async () => {
    const user = userEvent.setup();
    shown();
    const [binding] = PREVIEW.audience_admission.bindings;
    const unread = {
      ...binding,
      conversation_state: "members_unread",
      members: null,
      members_within_bounds: false,
      items_admitted: 0,
      warnings: ["group_unresolved", "conversation_unreadable"],
    };
    answers = [{ ...PREVIEW, audience_admission: { ...PREVIEW.audience_admission, bindings: [unread] } }];
    await user.click(screen.getByRole("button", { name: CHECK_AUDIENCE }));
    await settle();
    expect(screen.getByText(/in C100: members unknown; 0 of 12 items admitted$/)).toBeInTheDocument();
    expect(screen.getByText(/members can't be read/)).toBeInTheDocument();
  });

  it("shows a server that ignored the field as not applied", async () => {
    const user = userEvent.setup();
    shown();
    answers = [{ name: "handbook", ignored_args: ["audience_admission"] }];
    await user.click(screen.getByRole("button", { name: CHECK_AUDIENCE }));
    await settle();
    expect(screen.getByRole("alert")).toBeInTheDocument();
  });

  it("has no accessibility violations", async () => {
    const { container } = render(
      <AudienceAdmission org="dev" namespace={ROLE_NAMESPACE} name="handbook" enrolments={STORED} onSaved={vi.fn()} />,
    );
    expect(await axeViolations(container)).toEqual([]);
  });
});
