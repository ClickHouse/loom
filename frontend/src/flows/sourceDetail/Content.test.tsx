import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as grants from "../../api";
import * as api from "../../api/knowledgeSources";
import {
  type ExtractorListing,
  extractorListing,
  type KnowledgeSourceDetail,
  type KnowledgeSourceList,
  type SourceCaller,
} from "../../lib/knowledgeSources";
import { renderAsRoles, type TestRole } from "../../test/renderAsRoles";
import userEvent from "@testing-library/user-event";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { SourceDetailsDialog } from "../SourceDetailsDialog";
import { CONTENT_EMPTY, CONTENT_HELD_MIRRORED, CONTENT_HELD_WITHHELD, EXTRACTORS_SINCE } from "./Content";

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listGrants: vi.fn(),
}));
vi.mock("../../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledgeSources")>()),
  inspectKnowledgeSource: vi.fn(),
  listKnowledgeSources: vi.fn(),
  previewSourceProfile: vi.fn(),
  setSourceProfile: vi.fn(),
}));

const DETAIL: KnowledgeSourceDetail = {
  name: "tickets",
  kind: "linear",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  created_by: "alice",
  created_at: "",
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "ok",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
  documents: [],
  profile: { link_edges: true, person_edges: false, links: [], trust: [], extractors: [], container: null },
  profile_version: 0,
};

/** The namespace's list answer: the source with its extractors, and the shipped ones. */
const LIST: KnowledgeSourceList = {
  sources: [
    {
      ...DETAIL,
      extractors: [
        {
          id: "closing_references",
          version: 2,
          origin: "default",
          matched: 1204,
          linked: 1180,
          dropped: { capped: 3, negated: 21 },
        },
        { id: "ticket_refs", version: 4, origin: "deployment", matched: 0, linked: 0, dropped: {} },
      ],
    },
  ],
  enabled: true,
  extractor_defaults: [
    { id: "closing_references", version: 2 },
    { id: "code_references", version: 1 },
  ],
};

/** The field classes the deployment defines: the built-in ones and a custom one. */
const DEFINED = ["contact", "customer_id", "region", "security_posture"];

/** The source's standing for each role of the matrix. */
const CALLERS: Record<TestRole, SourceCaller> = {
  viewer: { subject: "viewer", admin: false, writer: false, orgAdmin: false, closed: false },
  writer: { subject: "writer", admin: false, writer: true, orgAdmin: false, closed: false },
  admin: { subject: "admin", admin: true, writer: true, orgAdmin: false, closed: false },
  org_admin: { subject: "org", admin: true, writer: true, orgAdmin: true, closed: false },
  // A platform admin's sign-in counts as its member role at the place.
  platform_admin: { subject: "platform", admin: false, writer: true, orgAdmin: false, closed: false },
};

const dialog = (caller: SourceCaller, detail = DETAIL, listed?: ExtractorListing, onChanged = () => {}) => {
  vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(detail);
  return (
    <SourceDetailsDialog
      org="acme"
      namespace="team"
      name={detail.name}
      noun="namespace"
      caller={caller}
      onChanged={onChanged}
      onClose={() => {}}
      listed={listed}
    />
  );
};

/** Turns person edges on and applies the change, which the server says it stored. */
const applyChange = async () => {
  vi.mocked(api.previewSourceProfile).mockResolvedValue({
    sampled: 0,
    items: [],
    totals: {},
    rules: {},
    truncated: false,
  });
  vi.mocked(api.setSourceProfile).mockResolvedValue({ profile_version: 1, digest: "d", changed: true });
  await userEvent.click(screen.getByRole("switch", { name: "Write person edges" }));
  await userEvent.click(screen.getByRole("button", { name: "Dry run" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled());
  await userEvent.click(screen.getByRole("button", { name: "Apply" }));
};

/** The extractors' rows, as their text. */
const extractorRows = async () =>
  within(await screen.findByRole("list", { name: EXTRACTORS_SINCE }))
    .getAllByRole("listitem")
    .map((i) => i.textContent);

beforeEach(() => {
  vi.mocked(api.inspectKnowledgeSource).mockReset();
  vi.mocked(api.previewSourceProfile).mockReset();
  vi.mocked(api.setSourceProfile).mockReset();
  vi.mocked(api.listKnowledgeSources).mockReset();
  vi.mocked(api.listKnowledgeSources).mockResolvedValue(LIST);
  vi.mocked(grants.listGrants).mockReset();
  vi.mocked(grants.listGrants).mockResolvedValue({ rows: [], defined_field_classes: DEFINED });
});
afterEach(() => cleanup());

describe("Content", () => {
  it("holds the link profile for the namespace admin and no section for a writer or a viewer", async () => {
    await renderAsRoles(
      () => dialog(CALLERS.admin),
      ["admin"],
      async (_role, view) => {
        expect(await view.findByRole("heading", { name: "Link profile" })).toBeInTheDocument();
      },
    );
    for (const role of ["writer", "viewer"] as const) {
      await renderAsRoles(
        () => dialog(CALLERS[role]),
        [role],
        async (_role, view) => {
          // Drawn once the details load: the sections a caller does not see are decided.
          expect(await view.findByRole("heading", { name: "Overview" })).toBeInTheDocument();
          expect(view.queryByRole("heading", { name: "Content" })).not.toBeInTheDocument();
          expect(view.queryByRole("heading", { name: "Link profile" })).not.toBeInTheDocument();
        },
      );
    }
  });

  it("holds no profile for a source worker's own registration", async () => {
    render(dialog(CALLERS.admin, { ...DETAIL, kind: "mcp", credential_mode: "worker", profile: undefined }));
    expect(await screen.findByRole("heading", { name: "Content" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Link profile" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Reference extractors" })).not.toBeInTheDocument();
    expect(api.listKnowledgeSources).not.toHaveBeenCalled();
  });

  it("holds the link profile of a source assigned to a worker subject, with no extractors or strip rules", async () => {
    const profile = { ...DETAIL.profile, boilerplate: [] };
    const assigned = {
      ...DETAIL,
      kind: "mcp",
      credential_mode: "worker",
      worker_subject: "sa:rows",
      managed_by: "admin",
      profile,
    };
    const { baseElement } = render(dialog(CALLERS.admin, assigned));
    expect(await screen.findByRole("heading", { name: "Link profile" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Field rules" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Boilerplate" })).not.toBeInTheDocument();
    // The list answer gives the editor its default extractors; it lists none of the copies'.
    await waitFor(() => expect(api.listKnowledgeSources).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("heading", { name: "Reference extractors" })).not.toBeInTheDocument();
    await applyChange();
    await waitFor(() => expect(api.setSourceProfile).toHaveBeenCalledTimes(1));
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  it("says the held files are not shown where the counts are withheld, and for a mirrored source", async () => {
    const assigned: KnowledgeSourceDetail = {
      ...DETAIL,
      kind: "mcp",
      credential_mode: "worker",
      worker_subject: "sa:rows",
      managed_by: "admin",
    };
    // Neither is sent a held file: the empty list and its zero are no count.
    const none = { ...assigned.sync, checks_held: [], checks_held_total: 0 };
    const cases: [KnowledgeSourceDetail, string][] = [
      [{ ...assigned, sync: none, counts_withheld: true }, CONTENT_HELD_WITHHELD],
      [{ ...assigned, access: "mirrored", sync: none }, CONTENT_HELD_MIRRORED],
      // A native mirrored source's are never sent either.
      [{ ...DETAIL, access: "mirrored", sync: none }, CONTENT_HELD_MIRRORED],
      // Where its counts are shown, no held file is none.
      [{ ...assigned, sync: none }, CONTENT_EMPTY],
    ];
    for (const [detail, words] of cases) {
      const { baseElement } = render(dialog(CALLERS.admin, detail));
      expect(await screen.findByText(words)).toBeInTheDocument();
      for (const other of [CONTENT_EMPTY, CONTENT_HELD_WITHHELD, CONTENT_HELD_MIRRORED].filter((w) => w !== words))
        expect(screen.queryByText(other)).not.toBeInTheDocument();
      expect(await axeViolations(baseElement)).toEqual([]);
      cleanup();
    }
  });

  it("lists each extractor's version, origin and counters since that version first ran", async () => {
    const { baseElement } = render(dialog(CALLERS.admin));
    const list = await screen.findByRole("list", { name: EXTRACTORS_SINCE });
    const [closing, tickets] = within(list).getAllByRole("listitem");
    expect(closing).toHaveTextContent("closing_referencesversion 2default");
    expect(closing).toHaveTextContent("matched 1,204, linked 1,180; dropped: capped 3, negated 21");
    expect(tickets).toHaveTextContent("ticket_refsversion 4deployment");
    expect(tickets).toHaveTextContent("matched 0, linked 0");
    expect(tickets).not.toHaveTextContent("dropped");
    expect(api.listKnowledgeSources).toHaveBeenCalledTimes(1);
    // The list answer's defaults reach the editor's Extractors list.
    await userEvent.click(screen.getByRole("button", { name: "Add rule to Extractors" }));
    const menu = await screen.findByRole("menu", { name: "Add rule to Extractors" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((i) => i.textContent),
    ).toContain("Default code_references v1");
    await userEvent.keyboard("{Escape}");
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  it("takes the page's list answer, and an apply that changed the profile has the page read it again", async () => {
    const onChanged = vi.fn();
    const { rerender } = render(dialog(CALLERS.admin, DETAIL, extractorListing(LIST, "tickets"), onChanged));
    expect(await extractorRows()).toHaveLength(2);
    await applyChange();
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(api.listKnowledgeSources).not.toHaveBeenCalled();
    // The page's fresh answer is what the section shows, opened again or not.
    const [, tickets] = LIST.sources[0].extractors ?? [];
    const fresh = { ...LIST, sources: [{ ...DETAIL, extractors: [tickets] }] };
    rerender(dialog(CALLERS.admin, DETAIL, extractorListing(fresh, "tickets"), onChanged));
    await waitFor(async () => expect(await extractorRows()).toHaveLength(1));
    expect((await extractorRows())[0]).toContain("ticket_refs");
    expect(api.listKnowledgeSources).not.toHaveBeenCalled();
  });

  it("reads the list itself without the page's answer, and again once an apply changed the profile", async () => {
    render(dialog(CALLERS.admin));
    expect(await extractorRows()).toHaveLength(2);
    expect(api.listKnowledgeSources).toHaveBeenCalledTimes(1);
    const [, tickets] = LIST.sources[0].extractors ?? [];
    vi.mocked(api.listKnowledgeSources).mockResolvedValue({
      ...LIST,
      sources: [{ ...DETAIL, extractors: [tickets] }],
    });
    await applyChange();
    await waitFor(() => expect(api.listKnowledgeSources).toHaveBeenCalledTimes(2));
    await waitFor(async () => expect(await extractorRows()).toHaveLength(1));
  });

  it("counts the items an extractor's scan read in part apart from its drops", async () => {
    const [closing] = LIST.sources[0].extractors ?? [];
    const cut = { ...closing, dropped: { capped: 3 }, read_in_part: 2 };
    const one = { ...closing, id: "url_references", dropped: {}, read_in_part: 1 };
    render(dialog(CALLERS.admin, DETAIL, { extractors: [cut, one], defaults: LIST.extractor_defaults ?? null }));
    const [row, single] = await extractorRows();
    expect(row).toContain("matched 1,204, linked 1,180; dropped: capped 3; 2 items read in part");
    expect(single).toContain("matched 1,204, linked 1,180; 1 item read in part");
  });

  // Fails when an extractor's serving state is left out or worded wrongly, when a count the
  // list does not answer shows, when Audit links opens anything but the Link audits tab
  // with this source's extractor picked, or when an entry the list answers no audit for
  // shows one.
  it("shows each extractor's audit with a link to label its samples", async () => {
    const [source] = LIST.sources;
    const [closing, tickets] = source.extractors ?? [];
    vi.mocked(api.listKnowledgeSources).mockResolvedValue({
      ...LIST,
      sources: [
        {
          ...source,
          extractors: [
            { ...closing, serving: "lead" },
            { ...tickets, serving: "strong" },
          ],
        },
      ],
    });
    const { baseElement } = render(dialog(CALLERS.admin));
    const list = await screen.findByRole("list", { name: EXTRACTORS_SINCE });
    const [lead, strong] = within(list).getAllByRole("listitem");
    expect(lead).toHaveTextContent("links are leads");
    expect(lead).not.toHaveTextContent(/label|precision/);
    expect(strong).toHaveTextContent("links are strong");
    const link = within(lead).getByRole("link", { name: "Audit links of closing_references" });
    const href = new URL(link.getAttribute("href") ?? "", window.location.origin);
    expect(href.searchParams.get("tab")).toBe("link_audits");
    expect(href.searchParams.get("audit_source")).toBe("tickets");
    expect(href.searchParams.get("audit_extractor")).toBe("closing_references");
    expect(await axeViolations(baseElement)).toEqual([]);
    cleanup();
    // The list answers no audit: no words and no link.
    vi.mocked(api.listKnowledgeSources).mockResolvedValue(LIST);
    render(dialog(CALLERS.admin));
    const plain = await screen.findByRole("list", { name: EXTRACTORS_SINCE });
    expect(within(plain).queryByRole("link")).toBeNull();
    expect(plain).not.toHaveTextContent("links are");
  });

  it("offers a facet rule every field class the deployment defines, and no picker without them", async () => {
    const customer = { id: "customer", field: "customer", type: "keyword", rule: { kind: "field", path: "customer" } };
    const facets = { ...DETAIL, profile: { ...DETAIL.profile, facets: [customer] } };
    const edit = async () => {
      await userEvent.click(await screen.findByRole("button", { name: "Actions for customer" }));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
      await screen.findByRole("textbox", { name: "Rule JSON" });
    };
    render(dialog(CALLERS.admin, facets));
    await edit();
    await userEvent.click(await screen.findByLabelText("Field class"));
    // Click UI's Select items carry no option role; each item is its label.
    expect(await screen.findByText("region")).toBeInTheDocument();
    expect(grants.listGrants).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      expect.objectContaining({ limit: 1 }),
    );
    cleanup();
    // An older server answers no defined classes.
    vi.mocked(grants.listGrants).mockResolvedValue({ rows: [] });
    render(dialog(CALLERS.admin, facets));
    await edit();
    expect(screen.queryByLabelText("Field class")).not.toBeInTheDocument();
  });

  it("lists no extractor for an older server, and says when the list could not be read", async () => {
    vi.mocked(api.listKnowledgeSources).mockResolvedValue({ sources: [DETAIL], enabled: true });
    render(dialog(CALLERS.admin));
    expect(await screen.findByRole("heading", { name: "Link profile" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Reference extractors" })).not.toBeInTheDocument();
    cleanup();
    vi.mocked(api.listKnowledgeSources).mockRejectedValue(new Error("offline"));
    render(dialog(CALLERS.admin));
    expect(await screen.findByRole("heading", { name: "Link profile" })).toBeInTheDocument();
    expect(await screen.findByText(/offline/i)).toBeInTheDocument();
  });
});
