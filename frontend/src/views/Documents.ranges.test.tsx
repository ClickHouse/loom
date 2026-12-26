// A long document in the Library's preview is read a page at a time: the first read asks
// for one page, a line says which characters the preview holds of how many, and Read more
// posts the answer's `cut.next` as given and adds the next page to the text. A failed page
// keeps the text with a Retry, a document that changed, or a page that does not follow the
// text, stops the chain, and an answer with no range (an older server) shows the text alone.
import userEvent from "@testing-library/user-event";
import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeDocument } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { joinPage, type RangedDocument } from "./DocumentRange";
import { Documents } from "./Documents";

// The document's panels read on their own: their own tests cover them.
vi.mock("../components/docs/DocumentPanels", () => ({ DocumentPanels: () => null }));

const URI = "docs/tides.md";
const ROW = { source_uri: URI, title: "Tides", description: "", tags: [], has_blob: false };
const NEXT = {
  op: "knowledge.get",
  arguments: {
    source_uri: URI,
    namespace: "team",
    reply_chars: 100_000,
    reply_offset: 100_000,
    reply_set: "ab".repeat(16),
  },
};
const FIRST: KnowledgeDocument = {
  found: true,
  source_uri: URI,
  title: "Tides",
  content: "The first page of the tables.",
  body_total: 150_000,
  range: { char_start: 0, char_end: 100_000, line_start: 1, line_end: 900 },
  complete: false,
  evidence: "partial",
  truncated: true,
  cut: { reason: "reply_budget", remaining: 50_000, next: NEXT },
};
const SECOND: KnowledgeDocument = {
  found: true,
  source_uri: URI,
  title: "Tides",
  content: " The second page of the tables.",
  body_total: 150_000,
  range: { char_start: 100_000, char_end: 150_000, line_start: 900, line_end: 1400 },
  complete: true,
  evidence: "complete",
};

/** What each `knowledge.get` answers, in turn: a document, or a status with no answer. */
let pages: (KnowledgeDocument | number | Promise<KnowledgeDocument>)[] = [];
/** The body of each `knowledge.get` sent, without the `consumer` every call names. */
let reads: Record<string, unknown>[] = [];

function stubNetwork() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const path = url.replace(/^https?:\/\/[^/]+/, "").split("?")[0];
      const { consumer: _every, ...sent } = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      let body: unknown = { rows: [], entries: [], sources: [], total: 0, next_cursor: null, status: "ok" };
      if (path === "/v1/knowledge.list") body = { rows: [ROW], next_cursor: null };
      else if (path === "/v1/knowledge.get") {
        reads.push(sent);
        const answer = await pages.shift();
        if (typeof answer === "number")
          return Response.json(
            { detail: { code: "UNAVAILABLE", message: "the store is busy" } },
            { status: answer, headers: { "X-Request-Id": "req-5c1d" } },
          );
        body = answer;
      }
      return Response.json(body);
    }),
  );
}

async function settle() {
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
}

async function openTides() {
  window.history.replaceState(null, "", "/documents");
  render(<Documents />);
  await userEvent.click(await screen.findByRole("button", { name: "Preview Tides" }, { timeout: 5000 }));
  await settle();
  return screen.getByRole("dialog", { name: "Tides" });
}

describe("A long document in the preview", () => {
  beforeEach(() => {
    reads = [];
    pages = [];
    resetNamespaceRoleCache();
    stubNetwork();
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "w", org: "acme", roles: ["VIEWER"], namespaces: ["team"] },
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "knowledge",
      pendingDocSourceUri: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
    window.history.replaceState(null, "", "/");
    useStore.setState({ identity: null, whoami: null });
  });

  // Fails when the first read asks for no page, the line miscounts, or Read more rebuilds
  // the continuation, takes a second press while it reads, or drops the first page's text.
  it("reads a page, says its range, and Read more adds the next one as cut.next names it", async () => {
    let land: (doc: KnowledgeDocument) => void = () => {};
    pages = [FIRST, new Promise((resolve) => (land = resolve))];
    const dialog = await openTides();
    expect(reads[0]).toEqual({
      include_per_item: true,
      org: "acme",
      namespace: "team",
      source_uri: URI,
      reply_chars: 100_000,
    });
    const line = within(dialog).getByText("Characters 1–100,000 of 150,000");
    expect(line).toHaveAttribute("aria-live", "polite");
    expect(dialog).toHaveTextContent(FIRST.content ?? "");
    const more = within(dialog).getByRole("button", { name: "Read more" });
    await userEvent.click(more);
    expect(more).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(more);
    expect(reads).toHaveLength(2);
    expect(reads[1]).toEqual({ include_per_item: true, org: "acme", ...NEXT.arguments });
    await act(async () => land(SECOND));
    await waitFor(() => expect(line).toHaveTextContent("Characters 1–150,000 of 150,000. Complete"));
    expect(dialog).toHaveTextContent(`${FIRST.content}${SECOND.content}`);
    expect(within(dialog).queryByRole("button", { name: "Read more" })).toBeNull();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails when a failed page takes the text shown with it, hides its request id, or Retry
  // asks for another page.
  it("a failed page keeps the text and offers Retry, which sends the same arguments", async () => {
    pages = [FIRST, 503, SECOND];
    const dialog = await openTides();
    await userEvent.click(within(dialog).getByRole("button", { name: "Read more" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/Request id req-5c1d\./);
    expect(dialog).toHaveTextContent(FIRST.content ?? "");
    await userEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(dialog).toHaveTextContent("Characters 1–150,000 of 150,000. Complete"));
    expect(reads.slice(1)).toEqual([reads[1], reads[1]]);
    expect(reads[2]).toEqual({ include_per_item: true, org: "acme", ...NEXT.arguments });
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  // Fails when a page of a changed document is joined to the first, or the chain goes on.
  it("a page of a document that changed stops the chain and says to reopen it", async () => {
    pages = [FIRST, { ...SECOND, complete: false, set_changed: true, content: "Another text." }];
    const dialog = await openTides();
    await userEvent.click(within(dialog).getByRole("button", { name: "Read more" }));
    expect(
      await within(dialog).findByText(
        /The document changed while you read it; reopen it to read the current version\.$/,
      ),
    ).toBeVisible();
    expect(dialog).not.toHaveTextContent("Another text.");
    expect(within(dialog).queryByRole("button", { name: "Read more" })).toBeNull();
  });

  // Fails when a next page that starts elsewhere is joined to the first: a replica of an
  // older build ignores the page's arguments and answers the whole text again, with no range.
  it("a next page that does not follow the text joins nothing and says to reopen it", async () => {
    const whole = "The whole text of the tables.";
    pages = [
      FIRST,
      {
        found: true,
        source_uri: URI,
        title: "Tides",
        content: whole,
        ignored_args: ["reply_offset", "reply_set", "reply_chars"],
      },
    ];
    const dialog = await openTides();
    await userEvent.click(within(dialog).getByRole("button", { name: "Read more" }));
    expect(
      await within(dialog).findByText(
        "Characters 1–100,000 of 150,000. The next page did not follow this one; reopen the document to read the rest.",
      ),
    ).toBeVisible();
    expect(dialog).toHaveTextContent(FIRST.content ?? "");
    expect(dialog).not.toHaveTextContent(whole);
    expect(within(dialog).queryByRole("button", { name: "Read more" })).toBeNull();
  });

  // Fails when an answer with no range (an older server) is given a line it cannot fill.
  it("an answer with no range shows the text and no line", async () => {
    pages = [{ found: true, source_uri: URI, title: "Tides", content: "The whole text." }];
    const dialog = await openTides();
    expect(dialog).toHaveTextContent("The whole text.");
    expect(within(dialog).queryByText(/^Characters /)).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Read more" })).toBeNull();
  });
});

describe("joinPage", () => {
  // Fails when a later page's hidden passages keep their page offsets, or are moved by
  // UTF-16 units where the server counts code points.
  it("moves a page's hidden passages by the code points before it", () => {
    const passage = { passage_sha256: "a".repeat(64), reason: "vanish", label: "", place: "", excluded: true };
    const first: RangedDocument = {
      ...FIRST,
      content: "🌊 ab",
      range: { char_start: 0, char_end: 4, line_start: 1, line_end: 1 },
      hidden_passages: [{ ...passage, start: 0, end: 1 }],
    };
    const second = { ...SECOND, content: "cd", range: { char_start: 4, char_end: 6, line_start: 1, line_end: 1 } };
    const page = { ...second, hidden_passages: [{ ...passage, start: 0, end: 2 }] };
    const joined = joinPage(first, page);
    expect(joined.content).toBe("🌊 abcd");
    expect(joined.hidden_passages?.map((p) => [p.start, p.end])).toEqual([
      [0, 1],
      [4, 6],
    ]);
    expect(joined.range).toEqual({ char_start: 0, char_end: 6, line_start: 1, line_end: 1 });
    expect(joined.complete).toBe(true);
    expect(joined.cut).toBeNull();
  });

  // Fails when a page that does not start where the text read ends adds its text, or leaves
  // the read looking complete or with a way on.
  it.each([
    ["no range", { ...SECOND, range: null, complete: undefined }],
    [
      "a range that starts elsewhere",
      { ...SECOND, range: { char_start: 0, char_end: 50_000, line_start: 1, line_end: 450 } },
    ],
  ])("joins nothing from a page with %s", (_, page) => {
    const joined = joinPage(FIRST as RangedDocument, page);
    expect(joined.content).toBe(FIRST.content);
    expect(joined.range).toEqual(FIRST.range);
    expect(joined.complete).toBe(false);
    expect(joined.cut).toBeNull();
  });
});
