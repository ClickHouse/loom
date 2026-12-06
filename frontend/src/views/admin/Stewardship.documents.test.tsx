// A document under stewardship: its row in the register, its review dialog and its item
// dialog. The memory side is in Stewardship.test.tsx.
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { getKnowledge, type KnowledgeDocument } from "../../api/knowledge";
import {
  assignStewardship,
  getStewardship,
  listStewardship,
  reviewStewardship,
  type StewardshipItem,
  type StewardshipList,
} from "../../api/stewardship";
import { confirmAction } from "../../components/ConfirmDialog";
import { StewardshipDialog } from "../../flows/StewardshipDialog";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { assignRefusal, coverageLine } from "../../lib/stewardship";
import { StewardshipPanel } from "./Stewardship";

vi.mock("../../api/stewardship", () => ({
  listStewardship: vi.fn(),
  getStewardship: vi.fn(),
  assignStewardship: vi.fn(),
  reviewStewardship: vi.fn(),
}));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listGrants: vi.fn(async () => ({ rows: [] })),
  getMemory: vi.fn(),
}));
vi.mock("../../api/knowledge", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledge")>()),
  getKnowledge: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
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
const SCOPE = { org: "acme", namespace: "team" };
const URI = "handbook/refunds.md";
const HASH = "c".repeat(64);
const TARGET = { kind: "document", uri: URI };

function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity: { ...SCOPE, agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
      inspectedMemoryKey: null,
    });
  });
}

const item = (over: Partial<StewardshipItem> = {}): StewardshipItem => ({
  target_kind: "document",
  target_key: URI,
  agent: "-",
  steward: "ana@example.com",
  responsible: "ana@example.com",
  review_every_days: 90,
  state: "never_reviewed",
  problem: null,
  ...over,
});

/** A memory and a document spelled alike, as one namespace can hold them. */
const LIST: StewardshipList = {
  items: [item(), item({ target_kind: "memory" }), item({ target_key: "handbook/gone.md", state: "missing" })],
  truncated: false,
  counts: { total: 3, by_state: { never_reviewed: 2, missing: 1 }, by_problem: {} },
  fallback_steward: "",
  fallback_problem: null,
};

const served = (over: Partial<KnowledgeDocument> = {}): KnowledgeDocument => ({
  found: true,
  source_uri: URI,
  title: "Refunds",
  content: "A refund is paid within 30 days.",
  content_sha256: HASH,
  ...over,
});

/** The rows of the register that name the address, in order. */
async function rows() {
  render(<StewardshipPanel />);
  const table = await screen.findByRole("table", { name: "Stewardship" });
  return within(table).getAllByRole("row", { name: new RegExp(URI.replace(".", "\\.")) });
}

/** The review dialog of the document, opened from its row's menu. */
async function review() {
  const [document] = await rows();
  await userEvent.click(within(document).getByRole("button", { name: `Actions for ${URI}` }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Review…" }));
  return screen.findByRole("dialog", { name: `Review · ${URI}` });
}

beforeEach(() => {
  resetNamespaceRoleCache();
  for (const mock of [listStewardship, getStewardship, assignStewardship, reviewStewardship, getMemory, getKnowledge])
    vi.mocked(mock).mockReset();
  vi.mocked(confirmAction).mockClear();
  vi.mocked(listStewardship).mockResolvedValue(LIST);
  vi.mocked(getStewardship).mockResolvedValue({ found: true, item: item(), reviews: [] });
  vi.mocked(assignStewardship).mockResolvedValue({ changed: true });
  vi.mocked(reviewStewardship).mockResolvedValue({ item: item({ state: "current" }) });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, inspectedMemoryKey: null });
});

describe("a document in the register", () => {
  // Fails when a document row is drawn or addressed as a memory: the Item cell shows the
  // address with what it is, and a write from the row names the document, never a memory
  // of the same spelling.
  it("shows its address, says it is a document and ends as one", async () => {
    seed("admin");
    const [document, memory] = await rows();
    expect(within(document).getByRole("button", { name: URI })).toBeVisible();
    expect(within(document).getByText("Document")).toBeVisible();
    expect(within(memory).queryByText("Document")).toBeNull();

    await userEvent.click(within(document).getByRole("button", { name: `Actions for ${URI}` }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "End stewardship" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenCalledWith(SCOPE, TARGET, { steward: "", review_every_days: 0 }),
    );
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toMatch(/^The document stays as it is\./);

    await userEvent.click(within(memory).getByRole("button", { name: `Actions for ${URI}` }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "End stewardship" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenLastCalledWith(
        SCOPE,
        { kind: "memory", key: URI, agent: "-" },
        { steward: "", review_every_days: 0 },
      ),
    );
    expect(vi.mocked(confirmAction).mock.calls[1][0].message).toMatch(/^The memory stays as it is\./);
  });

  // Fails when an unavailable document is explained in a memory's words.
  it("an unavailable document says why in a document's words", async () => {
    seed("viewer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    const gone = within(table).getByRole("row", { name: /handbook\/gone\.md/ });
    await userEvent.hover(within(gone).getByText("Item unavailable"));
    expect(
      await screen.findByText(
        "The document was deleted or moved, was written again by one user, or is stored without a content hash.",
      ),
    ).toBeVisible();
  });
});

describe("the review of a document", () => {
  // Fails when the dialog reads a memory under the address, hides the title the hash
  // covers, promises a verification a document does not have, or sends another hash than
  // the one served with the text on screen.
  it("reads the document, says what the review covers and sends the hash served with it", async () => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValue(served());
    const box = await review();
    const region = await within(box).findByRole("region", { name: "Content under review" });
    expect(region).toHaveTextContent("Refunds");
    expect(region).toHaveTextContent("A refund is paid within 30 days.");
    expect(vi.mocked(getKnowledge).mock.calls[0].slice(0, 2)).toEqual([SCOPE, URI]);
    expect(getMemory).not.toHaveBeenCalled();
    expect(
      within(box).getByText(
        "A review covers the title and the extracted text shown here. An edit to spacing or line breaks alone keeps the review.",
      ),
    ).toBeVisible();
    // A whole extraction has no coverage line, and a document has no verification.
    expect(within(box).queryByText(/The extraction/)).toBeNull();
    expect(box).not.toHaveTextContent(/verif/i);

    const record = within(box).getByRole("button", { name: "Record review" });
    expect(record).toBeDisabled();
    await userEvent.click(within(box).getByRole("radio", { name: "Still right" }));
    await userEvent.click(record);
    await waitFor(() => expect(reviewStewardship).toHaveBeenCalledWith(SCOPE, TARGET, "confirmed", HASH));
    expect(getKnowledge).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  // Fails when a reviewer of a partly extracted file is not told the text is partial.
  it("shows the coverage line when the extraction failed or lost anything", async () => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValue(
      served({
        coverage: { unit: "lines", total: 120, extracted: 96, failed: [{ unit: "97", reason: "x" }], lost: ["tables"] },
      }),
    );
    const box = await review();
    expect(
      await within(box).findByText(
        "The extraction read 96 of 120 lines; not kept: tables. The text shown is what was read.",
      ),
    ).toBeVisible();
    expect(within(box).getByRole("radio", { name: "Still right" })).toBeEnabled();
  });

  it("words what an extraction left out, and nothing for a whole one", () => {
    expect(coverageLine(null)).toBeNull();
    expect(coverageLine({ unit: "lines", total: 120, extracted: 120, failed: [], lost: [] })).toBeNull();
    expect(coverageLine({ unit: "statements", total: 3, extracted: 3, lost: ["sql_structure"] })).toBe(
      "The extraction read 3 of 3 statements; not kept: sql_structure. The text shown is what was read.",
    );
    expect(coverageLine({ unit: "keys", total: 1200, extracted: 1100 })).toBe(
      "The extraction read 1,100 of 1,200 keys. The text shown is what was read.",
    );
    expect(coverageLine({ failed: [{}] })).toBe(
      "The extraction did not read the whole file. The text shown is what was read.",
    );
  });

  // Fails when a review is offered on content whose hash the server did not send: the
  // record would bind nothing the person read.
  it.each([
    ["a server that serves no hash", undefined],
    ["a document stored without one", null],
  ])("an answer from %s offers no review", async (_what, sha) => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValue(served({ content_sha256: sha }));
    const box = await review();
    expect(await within(box).findByRole("region", { name: "Content under review" })).toHaveTextContent(
      "A refund is paid within 30 days.",
    );
    expect(
      within(box).getByText("This content takes no review here: the server sent no content hash with it."),
    ).toBeVisible();
    expect(within(box).queryByRole("radio")).toBeNull();
    expect(within(box).queryByRole("button", { name: "Record review" })).toBeNull();
    expect(reviewStewardship).not.toHaveBeenCalled();
  });

  // Fails when a refused hash leaves the old text on screen or is sent again unseen.
  it("a 409 reads the document again and clears the choice", async () => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValueOnce(served());
    vi.mocked(getKnowledge).mockResolvedValue(
      served({ content: "A refund is paid within 14 days.", content_sha256: "d".repeat(64) }),
    );
    vi.mocked(reviewStewardship).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "the content changed since it was read" }),
    );
    const box = await review();
    await userEvent.click(await within(box).findByRole("radio", { name: "Needs evidence" }));
    await userEvent.click(within(box).getByRole("button", { name: "Record review" }));
    expect(await within(box).findByText(/A refund is paid within 14 days\./)).toBeVisible();
    expect(within(box).getByRole("alert")).toHaveTextContent("This content changed while you were reading.");
    expect(within(box).getByRole("radio", { name: "Needs evidence" })).not.toBeChecked();
    expect(reviewStewardship).toHaveBeenCalledTimes(1);
  });

  it("a deleted document says so and offers no review", async () => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValue({ found: false, source_uri: URI });
    const box = await review();
    expect(
      await within(box).findByText(
        "This item is unavailable: the document was deleted or moved. A namespace admin can end its stewardship.",
      ),
    ).toBeVisible();
    expect(within(box).queryByRole("button", { name: "Record review" })).toBeNull();
  });
});

describe("the item dialog of a document", () => {
  // Fails when the dialog addresses a memory, or words a document that one user owns (which
  // the server answers as not found) as a memory that is gone.
  it("assigns the document and words a refusal as a document's", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    vi.mocked(assignStewardship).mockRejectedValueOnce(
      new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: `no live document ${URI} in team` }),
    );
    seed("admin");
    render(
      <StewardshipDialog org="acme" namespace="team" target={{ kind: "document", uri: URI }} onClose={() => {}} />,
    );
    const box = await screen.findByRole("dialog", { name: `Stewardship · ${URI}` });
    expect(box).toHaveTextContent("Who answers for this document, and how often it is reviewed.");
    expect(getStewardship).toHaveBeenCalledWith(SCOPE, TARGET, expect.anything());
    await userEvent.type(await within(box).findByRole("combobox", { name: "Steward" }), "ana@example.com");
    expect(within(box).getByRole("spinbutton", { name: "Review every (days)" })).toHaveValue(90);
    await userEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenCalledWith(SCOPE, TARGET, {
        steward: "ana@example.com",
        review_every_days: 90,
      }),
    );
    expect(await within(box).findByRole("alert")).toHaveTextContent(
      "This document takes no steward: it is not live any more, it belongs to one user, or it is a copy from a connected source.",
    );
    const gone = new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "no live memory k in team" });
    expect(assignRefusal(gone).text).toMatch(/^This memory is not live any more/);
  });
});
