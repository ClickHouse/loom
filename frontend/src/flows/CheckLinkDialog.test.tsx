/** Check a link: one call with the place and the pasted lines, never a source; each answer
 *  in the order sent, a match's state in words with its code, a match in an item the caller
 *  is not admitted to shown with its source and listing state alone, an entry that names
 *  nothing with what to give instead, the kinds whose forms do not read it and the sources
 *  with no link pattern, a server without the op said so, and a refusal shown with its
 *  request id. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { axeViolations } from "../test/axe";
import { act, cleanup, render, screen, within } from "../test/rtl";
import {
  ENTRY_MAX_CHARS,
  KINDS_NOT_READING,
  LOCATE_STATE_WORDS,
  NOT_ADMITTED,
  SOURCES_WITHOUT_PATTERN,
} from "../lib/sourceLocate";
import {
  CHECK,
  CheckLinkDialog,
  ENTRIES_LABEL,
  entriesProblem,
  NOT_SERVED,
  TOO_LONG,
  TOO_MANY,
} from "./CheckLinkDialog";
import { LET_BACK, LET_IT_BACK, TYPE_ADDRESS } from "./LetDocumentBackDialog";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const PLACE = { org: "acme", namespace: "docs" };
const LOCATE = "/v1/knowledge.source.locate";
const REMOVE = "/v1/erasure.suppressions_remove";

type Answer = Record<string, unknown> | [number, unknown, Record<string, string>?];
let answers: Answer[];
const fetchMock = vi.fn(async (path: string, _init: { body: string; signal?: AbortSignal }) => {
  const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
    new Response(JSON.stringify(body), { status, headers });
  if (path === REMOVE) return json({ removed: true, returns: "", address: "wiki:page:1" });
  if (path !== LOCATE) return json({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
  const next = answers.shift() ?? { entries: [] };
  return Array.isArray(next) ? json({ detail: next[1] }, next[0], next[2]) : json(next);
});
const sent = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === LOCATE)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

async function check(text: string) {
  const user = userEvent.setup();
  await user.type(screen.getByRole("textbox", { name: ENTRIES_LABEL }), text);
  await user.click(screen.getByRole("button", { name: CHECK }));
  await settle();
  return user;
}

const MATCH = {
  source: "",
  kind: "",
  state: "",
  address: "",
  reason: "",
  rule_id: "",
  holders: [],
  listing_state: "",
  seen_at: "",
};

beforeEach(() => {
  vi.clearAllMocks();
  answers = [];
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Check a link", () => {
  // Fails when the dialog sends a source, blank lines or untrimmed lines, or sends twice.
  it("sends one call with the place and each pasted line, in order", async () => {
    render(<CheckLinkDialog place={PLACE} onClose={() => {}} />);
    await check("  https://docs.example.com/d/1 {enter}{enter}notion:page:2");
    expect(sent()).toEqual([
      { org: "acme", namespace: "docs", entries: ["https://docs.example.com/d/1", "notion:page:2"] },
    ]);
  });

  // Fails when a state is not worded, its code is dropped, a keep-out entry is not listed,
  // or the answers lose the order sent.
  it("shows each answer in order, with the state in words and its code", async () => {
    answers = [
      {
        entries: [
          {
            entry: "https://docs.example.com/d/1",
            matches: [
              {
                ...MATCH,
                source: "handbook",
                kind: "notion",
                state: "excluded",
                address: "notion:page:1",
                reason: "person",
                holders: [{ entry_id: "sx_1", created_at: "2026-03-04T00:00:00+00:00", whole: true }],
              },
            ],
            more: true,
            unrecognised: null,
          },
          {
            entry: "notion:page:2",
            matches: [
              { ...MATCH, source: "handbook", state: "not_seen", address: "notion:page:2", reason: "not_listed" },
            ],
            more: false,
            unrecognised: null,
          },
        ],
      },
    ];
    render(<CheckLinkDialog place={PLACE} onClose={() => {}} />);
    await check("https://docs.example.com/d/1{enter}notion:page:2");
    const rows = within(screen.getByRole("list", { name: "Answers" })).getAllByRole("listitem");
    const entries = rows.filter((row) => row.parentElement?.getAttribute("aria-label") === "Answers");
    expect(entries.map((row) => row.firstElementChild?.textContent)).toEqual([
      "https://docs.example.com/d/1",
      "notion:page:2",
    ]);
    expect(entries[0]).toHaveTextContent(`${LOCATE_STATE_WORDS.excluded}: kept out by a person erasure`);
    expect(entries[0]).toHaveTextContent("Entry sx_1, 2026-03-04");
    expect(entries[0]).toHaveTextContent("More documents match");
    expect(entries[1]).toHaveTextContent(`${LOCATE_STATE_WORDS.not_seen}: no listing recorded it`);
    expect(entries[1]).toHaveTextContent("not_seen");
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a match the caller is not admitted to shows anything but its source and
  // listing state, or an unrecognised entry loses its words, kinds or sources.
  it("shows a match it does not admit with its source alone, and an entry that names nothing", async () => {
    answers = [
      {
        entries: [
          {
            entry: "https://acme.slack.com/archives/C1/p1",
            matches: [{ ...MATCH, source: "eng-chat", kind: "slack", listing_state: "fresh" }],
            more: false,
            unrecognised: null,
          },
          {
            entry: "https://example.com/x",
            matches: [],
            more: false,
            unrecognised: {
              state: "unrecognised",
              message: "link not recognised",
              kinds_not_reading: ["slack"],
              sources_without_pattern: ["pages", "tables"],
            },
          },
        ],
      },
    ];
    render(<CheckLinkDialog place={PLACE} onClose={() => {}} />);
    await check("https://acme.slack.com/archives/C1/p1{enter}https://example.com/x");
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent(`${NOT_ADMITTED} (eng-chat)`);
    expect(status).toHaveTextContent("fresh");
    expect(status).toHaveTextContent("link not recognised");
    expect(status).toHaveTextContent(`${KINDS_NOT_READING} slack`);
    expect(status).toHaveTextContent(`${SOURCES_WITHOUT_PATTERN} pages, tables`);
  });

  it("says a server that does not serve it does not check links yet", async () => {
    answers = [[404, "Not Found"]];
    render(<CheckLinkDialog place={PLACE} onClose={() => {}} />);
    await check("notion:page:1");
    expect(screen.getByRole("status")).toHaveTextContent(NOT_SERVED);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows a refusal as an alert with its request id", async () => {
    answers = [[503, { code: "BACKEND_UNAVAILABLE", message: "resend the call" }, { "X-Request-ID": "req-7f3a" }]];
    render(<CheckLinkDialog place={PLACE} onClose={() => {}} />);
    await check("notion:page:1");
    expect(screen.getByRole("alert")).toHaveTextContent(/req-7f3a/);
  });

  // Fails when a holder that keeps the person's turns alone out offers a let-back, the
  // dialog opens without the match's address, or the answer is not read again after.
  it("offers Let a document back in beside each entry that keeps the document out whole", async () => {
    const holders = [
      { entry_id: "sx_1", created_at: "2026-03-04T00:00:00+00:00", whole: true },
      { entry_id: "sx_2", created_at: "2026-02-01T00:00:00+00:00", whole: false },
    ];
    const answer = {
      entries: [
        {
          entry: "https://wiki.example.com/p/1",
          matches: [
            { ...MATCH, source: "handbook", state: "excluded", address: "wiki:page:1", reason: "person", holders },
          ],
          more: false,
          unrecognised: null,
        },
      ],
    };
    answers = [answer, answer];
    render(<CheckLinkDialog place={PLACE} onClose={() => {}} />);
    const user = await check("https://wiki.example.com/p/1");
    expect(screen.queryByRole("button", { name: `${LET_BACK} for entry sx_2` })).toBeNull();
    await user.click(screen.getByRole("button", { name: `${LET_BACK} for entry sx_1` }));
    const dialog = screen.getByRole("dialog", { name: "Let one document back in to docs?" });
    expect(dialog).toHaveTextContent("wiki:page:1");
    expect(within(dialog).getByRole("list", { name: "Other entries" })).toHaveTextContent(
      "Entry sx_2, 2026-02-01, the person's turns only",
    );
    await user.type(within(dialog).getByRole("textbox", { name: TYPE_ADDRESS }), "wiki:page:1");
    await user.click(within(dialog).getByRole("button", { name: LET_IT_BACK }));
    await settle();
    const removes = fetchMock.mock.calls.filter(([path]) => path === REMOVE).map(([, init]) => JSON.parse(init.body));
    expect(removes).toEqual([
      expect.objectContaining({ entry_id: "sx_1", confirm: "wiki:page:1", address: "wiki:page:1" }),
    ]);
    expect(screen.queryByRole("dialog", { name: "Let one document back in to docs?" })).toBeNull();
    expect(sent()).toHaveLength(2);
  });

  // Fails when more lines than the server reads can be sent.
  it("sends nothing for more than twenty lines", async () => {
    render(<CheckLinkDialog place={PLACE} onClose={() => {}} />);
    const user = userEvent.setup();
    const box = screen.getByRole("textbox", { name: ENTRIES_LABEL });
    await user.click(box);
    await user.paste(Array.from({ length: 21 }, (_, i) => `notion:page:${i}`).join("\n"));
    expect(screen.getByText(TOO_MANY)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: CHECK })).toBeDisabled();
    expect(sent()).toEqual([]);
  });

  // Fails when a line is measured in UTF-16 units: an emoji is two of them, one code point.
  it("measures a line in code points, as the server does", () => {
    const emoji = "\u{1F600}";
    expect(entriesProblem([emoji.repeat(ENTRY_MAX_CHARS)])).toBeNull();
    expect(entriesProblem([emoji.repeat(ENTRY_MAX_CHARS + 1)])).toBe(TOO_LONG);
    expect(entriesProblem(["x".repeat(ENTRY_MAX_CHARS + 1)])).toBe(TOO_LONG);
  });
});
