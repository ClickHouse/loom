// The placement fields of a repository's Markdown documents: only the collections the
// person administers are offered, the link rules and path facets are sent as typed, a
// collection the person did not change is never sent, and the card says while documents
// still leave a collection or the collection takes none. The document set's description
// and tags: read when opened, sent only when changed, a refusal's findings listed, a
// field an older server ignored named, and no field offered over a read that left the
// cards unread or for a set the catalogue does not list yet.
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import type { CodeRepoDocuments, CollectionEntry } from "../api";
import type { KnowledgeCatalogOutput } from "../api/catalog";
import fixture from "../api/catalog.fixture.json";
import { ApiError } from "../lib/errors";
import { RepoMarkdownDocuments, SET_CARD_OPEN, SET_CARD_UNLISTED } from "./RepoMarkdownDocuments";

const api = vi.hoisted(() => ({
  listCollections: vi.fn(),
  setCodeRepoDocuments: vi.fn(),
}));
vi.mock("../api", async (load) => ({ ...(await load<typeof import("../api")>()), ...api }));
const catalog = vi.hoisted(() => ({ readRepositorySetCard: vi.fn() }));
vi.mock("../api/catalog", async (load) => ({ ...(await load<typeof import("../api/catalog")>()), ...catalog }));
vi.mock("../components/Toast", async (load) => ({
  ...(await load<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const TRUNK = "code-handbook";
const ON: CodeRepoDocuments = {
  enabled: true,
  paths: ["docs/**/*.md"],
  link_template: "https://docs.example.com/{doc_path}",
  namespace: TRUNK,
  count: 12,
  head: "0123456789abcdef0123456789abcdef01234567",
  left_out: 0,
  repo_id: "r-1",
  can_enable: true,
  collection: "",
  link_strip_prefix: "",
  link_extension: "keep",
  link_index_names: [],
  path_tag_segments: 0,
  unavailable: "",
  leaving: false,
};

function collection(namespace: string, role: CollectionEntry["role"], personal = false): CollectionEntry {
  return { namespace, parent: "", personal, role, title: "" };
}

function mount(entry: CodeRepoDocuments, editable = true) {
  const onSaved = vi.fn();
  render(
    <RepoMarkdownDocuments
      org="acme"
      namespace={TRUNK}
      repo="acme/handbook"
      entry={entry}
      editable={editable}
      busy={false}
      onSaved={onSaved}
    />,
  );
  return { onSaved, section: () => screen.getByRole("region", { name: "Markdown files as documents" }) };
}

const select = () => screen.getByRole("button", { name: /Collection/ });
const items = () => [...document.querySelectorAll<HTMLElement>("[cui-select-item]")];

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("RepoMarkdownDocuments — where the documents go", () => {
  it("offers the code namespace and only the collections the person administers", async () => {
    api.listCollections.mockResolvedValue({
      collections: [
        collection("col-team", "admin"),
        collection("col-read", "viewer"),
        collection("col-write", "writer"),
        collection("col-mine", "admin", true),
      ],
      next_cursor: null,
    });
    mount(ON);
    await waitFor(() => expect(api.listCollections).toHaveBeenCalledOnce());
    await userEvent.click(select());
    await waitFor(() => expect(items().map((i) => i.textContent)).toEqual(["Code namespace", "col-team"]));
  });

  it("reads every page of the collections, and describes the collection and the link rules", async () => {
    api.listCollections
      .mockResolvedValueOnce({ collections: [collection("col-read", "viewer")], next_cursor: "c-1" })
      .mockResolvedValueOnce({ collections: [collection("col-late", "admin")], next_cursor: null });
    const { section } = mount(ON);
    await waitFor(() => expect(api.listCollections).toHaveBeenCalledTimes(2));
    expect(api.listCollections.mock.calls[1]?.[1]).toMatchObject({ cursor: "c-1" });
    expect(select()).toHaveAccessibleDescription(/^Where the documents go/);
    for (const name of ["Strip prefix", "Link extension", "Index names", "Path facets"])
      expect(within(section()).getByLabelText(name)).toHaveAccessibleDescription(/is the file's path/);
    await userEvent.click(select());
    await waitFor(() => expect(items().map((i) => i.textContent)).toEqual(["Code namespace", "col-late"]));
  });

  it("sends the collection picked, the link rules and the path facets as typed", async () => {
    const user = userEvent.setup();
    api.listCollections.mockResolvedValue({ collections: [collection("col-team", "admin")], next_cursor: null });
    api.setCodeRepoDocuments.mockImplementation(async (_org: string, _ns: string, body: object) => ({
      org: "acme",
      ...ON,
      ...body,
    }));
    const { section, onSaved } = mount(ON);
    await waitFor(() => expect(api.listCollections).toHaveBeenCalledOnce());
    await user.click(select());
    await waitFor(() => expect(items().map((i) => i.textContent)).toContain("col-team"));
    await user.click(items().find((i) => i.textContent === "col-team") as HTMLElement);
    const field = (name: string) => within(section()).getByLabelText(name);
    await user.type(field("Strip prefix"), "docs/src/");
    await user.clear(field("Link extension"));
    await user.type(field("Link extension"), ".html");
    await user.type(field("Index names"), "README, index");
    await user.clear(field("Path facets"));
    await user.type(field("Path facets"), "2");
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    expect(api.setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("acme", TRUNK, {
      enabled: true,
      paths: ["docs/**/*.md"],
      link_template: "https://docs.example.com/{doc_path}",
      collection: "col-team",
      link_strip_prefix: "docs/src/",
      link_extension: ".html",
      link_index_names: ["README", "index"],
      path_tag_segments: 2,
    });
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
  });

  it("never sends a collection the person did not change, and refuses rules out of bounds", async () => {
    const user = userEvent.setup();
    api.listCollections.mockResolvedValue({ collections: [], next_cursor: null });
    api.setCodeRepoDocuments.mockResolvedValue({ org: "acme", ...ON, paths: ["**/*.md"] });
    const { section } = mount(ON);
    const save = within(section()).getByRole("button", { name: "Save" });
    await user.clear(within(section()).getByLabelText("Path facets"));
    await user.type(within(section()).getByLabelText("Path facets"), "9");
    expect(save).toBeDisabled();
    await user.clear(within(section()).getByLabelText("Path facets"));
    await user.type(within(section()).getByLabelText("Path facets"), "0");
    await user.clear(within(section()).getByLabelText("Paths"));
    await user.type(within(section()).getByLabelText("Paths"), "**/*.md");
    await user.click(save);
    const [, , body] = api.setCodeRepoDocuments.mock.calls[0] as [string, string, Record<string, unknown>];
    expect(body).not.toHaveProperty("collection");
    expect(body.path_tag_segments).toBe(0);
  });

  it("says while the documents leave a collection, and while the collection takes none", () => {
    mount({ ...ON, enabled: false, namespace: "col-team", leaving: true }, false);
    expect(
      screen.getByText(
        "Leaving a collection: the next ingest pass removes the documents from the collection they left. Then the repository can be removed.",
      ),
    ).toBeInTheDocument();
    cleanup();
    // moved to another collection, still on: removal stays refused, so none is promised
    mount({ ...ON, collection: "col-next", namespace: "col-next", leaving: true }, false);
    expect(
      screen.getByText(
        "Leaving a collection: the next ingest pass removes the documents from the collection they left.",
      ),
    ).toBeInTheDocument();
    cleanup();
    mount({ ...ON, collection: "col-gone", unavailable: "collection_unavailable" }, false);
    expect(screen.getByRole("status")).toHaveTextContent(/takes no documents now/);
  });

  it("names the collection that holds the documents, and none the person cannot read", () => {
    mount({ ...ON, collection: "col-team", namespace: "col-team" }, false);
    expect(screen.getByText(/12 files are documents in col-team, at commit 0123456789ab/)).toBeInTheDocument();
    cleanup();
    mount({ ...ON, collection: "", namespace: "", count: 0 }, false);
    expect(screen.getByText("The documents are in a collection you cannot read.")).toBeInTheDocument();
  });

  it("shows no placement fields to a server that serves none", () => {
    const old: CodeRepoDocuments = { ...ON };
    for (const key of ["collection", "link_strip_prefix", "link_extension", "link_index_names", "path_tag_segments"])
      delete (old as unknown as Record<string, unknown>)[key];
    const { section } = mount(old);
    expect(within(section()).queryByLabelText("Strip prefix")).toBeNull();
    expect(api.listCollections).not.toHaveBeenCalled();
  });
});

describe("RepoMarkdownDocuments — the document set's card", () => {
  const STORED = { description: "The handbook's guides; dates are edit dates.", tags: ["team:docs"] };
  const SENTENCE = 'description: agent_phrase ("agents must"); a description says what the documents hold';

  async function openCard() {
    api.listCollections.mockResolvedValue({ collections: [], next_cursor: null });
    catalog.readRepositorySetCard.mockResolvedValue(STORED);
    const mounted = mount(ON);
    expect(catalog.readRepositorySetCard).not.toHaveBeenCalled();
    await userEvent.click(within(mounted.section()).getByRole("button", { name: SET_CARD_OPEN }));
    const description = await within(mounted.section()).findByLabelText("Description");
    return { ...mounted, description, tags: within(mounted.section()).getByLabelText("Tags") };
  }

  const save = () => userEvent.click(within(screen.getByRole("region")).getByRole("button", { name: "Save" }));

  // Fails when the page's load reads the card, the fields do not hold the stored card, or a
  // save sends a field the person did not change or leaves out the option.
  it("reads the card when opened and sends only the changed field with the option", async () => {
    api.setCodeRepoDocuments.mockImplementation(async (_org: string, _ns: string, body: object) => ({
      org: "acme",
      ...ON,
      ...body,
      card: { ...STORED, tags: ["team:docs", "area:guides"], card_lint: [] },
    }));
    const { description, tags, onSaved } = await openCard();
    expect(catalog.readRepositorySetCard).toHaveBeenCalledExactlyOnceWith(
      { org: "acme", namespace: TRUNK },
      "repo:r-1",
      expect.anything(),
    );
    expect(description).toHaveValue(STORED.description);
    expect(tags).toHaveValue("team:docs");
    fireEvent.change(tags, { target: { value: "team:docs, area:guides" } });
    await save();
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    const body = api.setCodeRepoDocuments.mock.calls[0]?.[2] as Record<string, unknown>;
    expect(body).toMatchObject({ enabled: true, paths: ON.paths, tags: ["team:docs", "area:guides"] });
    expect(body).not.toHaveProperty("description");
  });

  // Fails when a tag the card cannot store is sent, or Save stays on for it.
  it("refuses a tag that is no prefix:value before sending", async () => {
    const { tags } = await openCard();
    fireEvent.change(tags, { target: { value: "docs" } });
    expect(tags).toHaveAccessibleDescription(/A tag is prefix:value, such as team:billing\.$/);
    expect(within(screen.getByRole("region")).getByRole("button", { name: "Save" })).toBeDisabled();
  });

  // Fails when a refusal of the card lint shows other words than the server's, or leaves
  // out a finding's field, matched words or rule id.
  it("shows a refusal's sentence and its findings", async () => {
    api.setCodeRepoDocuments.mockRejectedValue(
      new ApiError({
        status: 422,
        message: SENTENCE,
        detail: {
          reason: "description_lint",
          findings: [{ rule: "agent_phrase", action: "refuse", field: "description", detail: "agents must" }],
        },
      }),
    );
    const { description, onSaved } = await openCard();
    fireEvent.change(description, { target: { value: "Agents must read this first" } });
    await save();
    expect(await screen.findByText(SENTENCE)).toBeInTheDocument();
    const finding = screen.getByRole("list", { name: "Refusing findings" });
    expect(within(finding).getByText("agents must")).toBeInTheDocument();
    expect(within(finding).getByText("agent_phrase")).toHaveClass("font-mono");
    expect(description).toHaveValue("Agents must read this first");
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails when a description an older server ignored reads as saved, or is lost from the
  // field.
  it("names a card field an older server ignored and keeps it as typed", async () => {
    api.setCodeRepoDocuments.mockImplementation(async (_org: string, _ns: string, body: object) => ({
      org: "acme",
      ...ON,
      ...body,
      ignored_args: ["description"],
    }));
    const { description } = await openCard();
    fireEvent.change(description, { target: { value: "The handbook's guides." } });
    await save();
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Not applied by this server: the description. Try again after the upgrade.",
    );
    expect(description).toHaveValue("The handbook's guides.");
  });

  // Fails when a failed read of the card hides its request id or offers the fields.
  it("shows a failed read with its request id", async () => {
    api.listCollections.mockResolvedValue({ collections: [], next_cursor: null });
    catalog.readRepositorySetCard.mockRejectedValue(new ApiError({ status: 500, requestId: "req-set-card" }));
    const { section } = mount(ON);
    await userEvent.click(within(section()).getByRole("button", { name: SET_CARD_OPEN }));
    expect(await within(section()).findByText("request id req-set-card")).toBeInTheDocument();
    expect(within(section()).queryByLabelText("Description")).toBeNull();
  });

  // Fails when a set the catalogue does not list yet offers a field, or a save sends one:
  // its stored card is not served then, and a tag typed over the blank would replace the
  // stored tags.
  it("offers no field for a set not listed yet, and a save sends none", async () => {
    api.listCollections.mockResolvedValue({ collections: [], next_cursor: null });
    api.setCodeRepoDocuments.mockImplementation(async (_org: string, _ns: string, body: object) => ({
      org: "acme",
      ...ON,
      ...body,
      card: { ...STORED, card_lint: [] },
    }));
    catalog.readRepositorySetCard.mockResolvedValue(null);
    const { section, onSaved } = mount(ON);
    await userEvent.click(within(section()).getByRole("button", { name: SET_CARD_OPEN }));
    expect(await within(section()).findByText(SET_CARD_UNLISTED)).toBeInTheDocument();
    expect(within(section()).queryByLabelText("Description")).toBeNull();
    expect(within(section()).queryByLabelText("Tags")).toBeNull();
    fireEvent.change(within(section()).getByLabelText("Strip prefix"), { target: { value: "docs/" } });
    await save();
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    const body = api.setCodeRepoDocuments.mock.calls[0]?.[2] as Record<string, unknown>;
    expect(body).toMatchObject({ link_strip_prefix: "docs/" });
    expect(body).not.toHaveProperty("description");
    expect(body).not.toHaveProperty("tags");
    expect(within(section()).getByText(SET_CARD_UNLISTED)).toBeInTheDocument();
  });

  // Fails when a read that left the set's cards unread offers the fields: the server sends
  // the set with a blank card then, and a tag typed there would replace the stored tags.
  it("offers no field when the read left the cards unread", async () => {
    const actual = await vi.importActual<typeof import("../api/catalog")>("../api/catalog");
    catalog.readRepositorySetCard.mockImplementationOnce(actual.readRepositorySetCard);
    const page: KnowledgeCatalogOutput = {
      ...fixture.admin,
      repository_sets: [{ ...fixture.admin.repository_sets[0], name: "repo:r-1", description: null, tags: [] }],
      coverage: { legs: [{ leg: "catalog", state: "partial", reason: "cards_unread", namespaces: [TRUNK] }] },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(page)),
    );
    api.listCollections.mockResolvedValue({ collections: [], next_cursor: null });
    const { section } = mount(ON);
    await userEvent.click(within(section()).getByRole("button", { name: SET_CARD_OPEN }));
    expect(
      await within(section()).findByText("The document set's card could not be read. Try again."),
    ).toBeInTheDocument();
    expect(within(section()).queryByLabelText("Description")).toBeNull();
    expect(within(section()).queryByLabelText("Tags")).toBeNull();
  });
});
