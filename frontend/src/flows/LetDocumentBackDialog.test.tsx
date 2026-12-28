/** Let a document back in: the confirmation sent is the address, never the entry id; the
 *  other entries holding the document are named first, from Check a link's answer or from
 *  one locate call; a server a release behind is answered in its own words, never resent. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { axeViolations } from "../test/axe";
import { act, cleanup, render, screen, within } from "../test/rtl";
import { CONFIRM_IS_ENTRY_ID, N1_REMOVE_WORDS, REMOVE_DIALOG } from "../api/speakerErasure";
import {
  LET_IT_BACK,
  LINK_LABEL,
  LOOK_UP,
  LetDocumentBackDialog,
  OTHERS_HEADING,
  TYPE_ADDRESS,
} from "./LetDocumentBackDialog";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const PLACE = { org: "acme", namespace: "docs" };
const LOCATE = "/v1/knowledge.source.locate";
const REMOVE = "/v1/erasure.suppressions_remove";
const ADDRESS = "wiki:page:1";
const MINE = { entry_id: "sx_1", created_at: "2026-03-04T00:00:00+00:00", whole: true };
const OTHER = { entry_id: "sx_2", created_at: "2026-02-01T00:00:00+00:00", whole: false };

type Answer = Record<string, unknown> | [number, unknown];
let answers: Record<string, Answer[]>;
const fetchMock = vi.fn(async (path: string, _init: { body: string; signal?: AbortSignal }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  const next = answers[path]?.shift();
  if (next === undefined) return json({ detail: { code: "UNKNOWN_OP", message: "unknown op" } }, 404);
  return Array.isArray(next) ? json({ detail: next[1] }, next[0]) : json(next);
});
const sent = (path: string) =>
  fetchMock.mock.calls
    .filter(([p]) => p === path)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

beforeEach(() => {
  vi.clearAllMocks();
  answers = {};
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Let a document back in", () => {
  // Fails when the entry id is accepted as the confirmation, the address is not sent as
  // both fields, or the other entries Check a link named are not shown.
  it("from Check a link, sends the typed address as the confirmation and names the other entries", async () => {
    answers[REMOVE] = [{ removed: true, returns: "", address: ADDRESS }];
    const onDone = vi.fn();
    render(
      <LetDocumentBackDialog
        place={PLACE}
        entryId={MINE.entry_id}
        address={ADDRESS}
        holders={[MINE, OTHER]}
        onClose={() => {}}
        onDone={onDone}
      />,
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent(REMOVE_DIALOG);
    expect(dialog).toHaveTextContent(OTHERS_HEADING);
    expect(within(dialog).getByRole("list", { name: "Other entries" })).toHaveTextContent(
      "Entry sx_2, 2026-02-01, the person's turns only",
    );
    expect(within(dialog).getByRole("list", { name: "Other entries" })).not.toHaveTextContent("sx_1");
    const user = userEvent.setup();
    const go = within(dialog).getByRole("button", { name: LET_IT_BACK });
    const field = within(dialog).getByRole("textbox", { name: TYPE_ADDRESS });
    await user.type(field, MINE.entry_id);
    expect(go).toBeDisabled();
    await user.clear(field);
    await user.type(field, ADDRESS);
    expect(go).toBeEnabled();
    expect(await axeViolations(dialog)).toEqual([]);
    await user.click(go);
    await settle();
    expect(sent(REMOVE)).toEqual([
      { org: "acme", namespace: "docs", entry_id: MINE.entry_id, confirm: ADDRESS, address: ADDRESS },
    ]);
    expect(sent(LOCATE)).toEqual([]);
    expect(onDone).toHaveBeenCalledOnce();
  });

  // Fails when the list's dialog sends before the link is checked, makes more than one
  // locate call, or drops the other entries the answer names.
  it("from the list, checks the typed link once and names the other entries first", async () => {
    answers[LOCATE] = [
      {
        entries: [
          {
            entry: "https://wiki.example.com/p/1",
            matches: [{ address: ADDRESS, holders: [MINE, OTHER] }],
            more: false,
            unrecognised: null,
          },
        ],
      },
    ];
    answers[REMOVE] = [{ removed: true, returns: "", address: ADDRESS }];
    render(<LetDocumentBackDialog place={PLACE} entryId={MINE.entry_id} onClose={() => {}} onDone={() => {}} />);
    const dialog = screen.getByRole("dialog");
    const user = userEvent.setup();
    const go = within(dialog).getByRole("button", { name: LET_IT_BACK });
    await user.type(within(dialog).getByRole("textbox", { name: LINK_LABEL }), "https://wiki.example.com/p/1");
    expect(go).toBeDisabled();
    await user.click(within(dialog).getByRole("button", { name: LOOK_UP }));
    await settle();
    expect(sent(LOCATE)).toEqual([{ org: "acme", namespace: "docs", entries: ["https://wiki.example.com/p/1"] }]);
    expect(within(dialog).getByRole("list", { name: "Other entries" })).toHaveTextContent("Entry sx_2, 2026-02-01");
    expect(go).toBeEnabled();
    await user.click(go);
    await settle();
    expect(sent(REMOVE)).toEqual([
      {
        org: "acme",
        namespace: "docs",
        entry_id: MINE.entry_id,
        confirm: "https://wiki.example.com/p/1",
        address: "https://wiki.example.com/p/1",
      },
    ]);
  });

  // Fails when a server without the locate op blocks the let-back or shows an error.
  it("shows the words alone when the server does not check links", async () => {
    render(<LetDocumentBackDialog place={PLACE} entryId={MINE.entry_id} onClose={() => {}} onDone={() => {}} />);
    const dialog = screen.getByRole("dialog");
    const user = userEvent.setup();
    await user.type(within(dialog).getByRole("textbox", { name: LINK_LABEL }), ADDRESS);
    await user.click(within(dialog).getByRole("button", { name: LOOK_UP }));
    await settle();
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(within(dialog).queryByText(OTHERS_HEADING)).toBeNull();
    expect(within(dialog).getByRole("button", { name: LET_IT_BACK })).toBeEnabled();
  });

  // Fails when the entry id typed as the link is sent: a server a release behind, which has
  // no locate op and so lets Check answer, would take it as a whole-entry Remove.
  it("from the list, never sends the entry id typed as the link", async () => {
    render(<LetDocumentBackDialog place={PLACE} entryId={MINE.entry_id} onClose={() => {}} onDone={() => {}} />);
    const dialog = screen.getByRole("dialog");
    const user = userEvent.setup();
    await user.type(within(dialog).getByRole("textbox", { name: LINK_LABEL }), MINE.entry_id);
    await user.click(within(dialog).getByRole("button", { name: LOOK_UP }));
    await settle();
    expect(within(dialog).getByRole("alert")).toHaveTextContent(CONFIRM_IS_ENTRY_ID);
    const go = within(dialog).getByRole("button", { name: LET_IT_BACK });
    expect(go).toBeDisabled();
    await user.click(go);
    await settle();
    expect(sent(REMOVE)).toEqual([]);
  });

  // Fails when an older server's refusal is shown as a prompt to confirm with the entry id,
  // or the dialog resends.
  it("answers a server a release behind in its own words and never resends", async () => {
    answers[REMOVE] = [[422, { code: "CONFIRM_REQUIRED", message: "confirm must equal entry_id" }]];
    const onDone = vi.fn();
    render(
      <LetDocumentBackDialog
        place={PLACE}
        entryId={MINE.entry_id}
        address={ADDRESS}
        holders={[MINE]}
        onClose={() => {}}
        onDone={onDone}
      />,
    );
    const dialog = screen.getByRole("dialog");
    const user = userEvent.setup();
    await user.type(within(dialog).getByRole("textbox", { name: TYPE_ADDRESS }), ADDRESS);
    await user.click(within(dialog).getByRole("button", { name: LET_IT_BACK }));
    await settle();
    expect(within(dialog).getByRole("alert")).toHaveTextContent(N1_REMOVE_WORDS);
    expect(sent(REMOVE)).toHaveLength(1);
    expect(onDone).not.toHaveBeenCalled();
  });
});
