import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../test/axe";
import { renderAsRoles } from "../test/renderAsRoles";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";

vi.mock("../api/catalog", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/catalog")>()),
  readCatalog: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  updateKnowledgeSource: vi.fn(),
}));
import { readCatalog, type KnowledgeCatalogOutput } from "../api/catalog";
import fixture from "../api/catalog.fixture.json";
import { updateKnowledgeSource, type KnowledgeSourceUpdateResult } from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { EMPTY as LIVE_EMPTY } from "../lib/liveSources";
import type { SourceAdding } from "./Catalogue";
import { SourcesTabs } from "./SourcesTabs";

const live = vi.hoisted(() => ({ list: vi.fn() }));
vi.mock("../api/live", async (actual) => ({
  ...(await actual<typeof import("../api/live")>()),
  listLiveSources: live.list,
}));

// The Catalogue's Composite reads read their own list: none here.
const composites = vi.hoisted(() => ({ list: vi.fn() }));
vi.mock("../api/composites", async (actual) => ({
  ...(await actual<typeof import("../api/composites")>()),
  listComposites: composites.list,
}));

const LIST = <p>The namespace's sources</p>;
const moved = vi.fn();
const tabNames = () => screen.getAllByRole("tab").map((t) => t.textContent);
const EMPTY_PAGE = { sources: [], repository_sets: [], pushed_sets: [], summary: [], next: null, ignored_args: [] };
const onChanged = vi.fn();
const tabs = (admin = false, adding: SourceAdding = null) => (
  <SourcesTabs
    list={LIST}
    org="acme"
    namespace="team"
    admin={admin}
    noun="namespace"
    adding={adding}
    onTabChange={moved}
    onChanged={onChanged}
  />
);

// In braces: a hook that returns a function has it called as its teardown.
beforeEach(() => {
  vi.mocked(readCatalog).mockResolvedValue({ pages: [EMPTY_PAGE], cut: false });
  live.list.mockResolvedValue({ sources: [] });
  composites.list.mockResolvedValue({ composites: [] });
});

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

describe("the Sources panel's tabs", () => {
  // Fails when a role is not shown a tab, the Catalogue tab among them for a viewer.
  it("every role sees Sources, Catalogue and Live, on Sources", async () => {
    history.replaceState(null, "", "/library?sources=open");
    await renderAsRoles(
      () => tabs(),
      ["viewer", "writer", "admin"],
      (role, view) => {
        expect(tabNames(), role).toEqual(["Sources", "Catalogue", "Live"]);
        expect(view.getByRole("tablist", { name: "Document sources" })).toBeInTheDocument();
        expect(view.getByRole("tab", { name: "Sources" })).toHaveAttribute("aria-selected", "true");
        expect(view.getByText("The namespace's sources")).toBeInTheDocument();
      },
    );
    expect(readCatalog).not.toHaveBeenCalled();
  });

  // Fails when the address does not open its tab, or a value this build does not know
  // opens anything but Sources.
  it.each([
    ["catalogue", "Catalogue", "No source in this namespace yet"],
    ["live", "Live", LIVE_EMPTY],
    ["cards", "Sources", "The namespace's sources"],
  ])("opens the tab the address names: %s", async (value, tab, text) => {
    history.replaceState(null, "", `/library?sources=open&sources_tab=${value}`);
    // In a landmark, as the Library draws it.
    const { baseElement } = render(<main>{tabs()}</main>);
    expect(screen.getByRole("tab", { name: tab })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when a tab is not written to the address, Sources leaves a key behind, the
  // Library's load reads the catalogue or Live, a switch back to the Catalogue does not
  // read it again, or Live reads another place than the panel's.
  it("writes the open tab to the address and reads the Catalogue and Live only while shown", async () => {
    const fetched = vi.fn();
    vi.stubGlobal("fetch", fetched);
    history.replaceState(null, "", "/library?namespace=team&sources=open");
    const user = userEvent.setup();
    render(tabs(true));
    expect(readCatalog).not.toHaveBeenCalled();
    await user.click(screen.getByRole("tab", { name: "Catalogue" }));
    expect(window.location.search).toBe("?namespace=team&sources=open&sources_tab=catalogue");
    expect(await screen.findByText("No source in this namespace yet")).toBeInTheDocument();
    expect(readCatalog).toHaveBeenCalledTimes(1);
    expect(vi.mocked(readCatalog).mock.calls[0][1]).toMatchObject({ lint: true });
    expect(live.list).not.toHaveBeenCalled();
    // The arrow keys move between tabs and open each.
    await user.keyboard("{ArrowRight}");
    expect(screen.getByRole("tab", { name: "Live" })).toHaveFocus();
    expect(await screen.findByText(LIVE_EMPTY)).toBeInTheDocument();
    expect(window.location.search).toBe("?namespace=team&sources=open&sources_tab=live");
    expect(live.list).toHaveBeenCalledTimes(1);
    expect(live.list.mock.calls[0][0]).toEqual({ org: "acme", namespace: "team" });
    await user.click(screen.getByRole("tab", { name: "Catalogue" }));
    expect(await screen.findByText("No source in this namespace yet")).toBeInTheDocument();
    expect(readCatalog).toHaveBeenCalledTimes(2);
    await user.click(screen.getByRole("tab", { name: "Sources" }));
    expect(window.location.search).toBe("?namespace=team&sources=open");
    expect(screen.getByText("The namespace's sources")).toBeInTheDocument();
    expect(fetched).not.toHaveBeenCalled();
    // The panel hears each tab that opens, so it reads what Sources shows only there (a
    // press may report its tab twice: on the press and on the focus it moves).
    const heard = moved.mock.calls.map(([tab]) => tab).filter((tab, i, all) => tab !== all[i - 1]);
    expect(heard).toEqual(["catalogue", "live", "catalogue", "sources"]);
  });

  // Fails when the empty Catalogue's Show Sources does not open the Sources tab, write it to
  // the address, or move the focus to its tab, since the button leaves with the Catalogue.
  it("opens the Sources tab from the empty Catalogue's Show Sources, with the focus on its tab", async () => {
    history.replaceState(null, "", "/library?sources=open&sources_tab=catalogue");
    const user = userEvent.setup();
    render(<main>{tabs(false, "offered")}</main>);
    await user.click(await screen.findByRole("button", { name: "Show Sources" }));
    expect(screen.getByRole("tab", { name: "Sources" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("The namespace's sources")).toBeInTheDocument();
    expect(window.location.search).toBe("?sources=open");
    await waitFor(() => expect(screen.getByRole("tab", { name: "Sources" })).toHaveFocus());
  });

  // Fails when a move applied on the Catalogue does not tell the page, whose Sources list
  // (SourcesList's reload) then shows the mode the move replaced.
  it("tells the page once a move of a card's mode advice is applied on the Catalogue", async () => {
    const admin: KnowledgeCatalogOutput = fixture.admin;
    const [advised, ...rest] = admin.sources;
    const settled = { ...admin, sources: [{ ...advised, mode_advice: null }, ...rest] };
    vi.mocked(readCatalog)
      .mockResolvedValueOnce({ pages: [admin], cut: false })
      .mockResolvedValue({ pages: [settled], cut: false });
    vi.mocked(updateKnowledgeSource).mockResolvedValue({ name: advised.name } as KnowledgeSourceUpdateResult);
    history.replaceState(null, "", "/library?sources=open&sources_tab=catalogue");
    const user = userEvent.setup();
    render(tabs(true));
    const card = await screen.findByRole("region", { name: advised.name });
    await user.click(within(card).getByRole("button", { name: "Apply" }));
    expect(onChanged).not.toHaveBeenCalled();
    await user.click(within(card).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(within(card).queryByRole("heading", { name: "Mode advice" })).toBeNull());
    expect(updateKnowledgeSource).toHaveBeenCalledTimes(1);
    expect(readCatalog).toHaveBeenCalledTimes(2);
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  // Fails when a server without the catalogue leaves its tab, or leaves the panel on it.
  it("drops the Catalogue tab when the server does not serve the catalogue", async () => {
    vi.mocked(readCatalog).mockRejectedValue(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    history.replaceState(null, "", "/library?sources=open&sources_tab=catalogue");
    render(tabs());
    expect(await screen.findByText("The namespace's sources")).toBeInTheDocument();
    expect(tabNames()).toEqual(["Sources", "Live"]);
    expect(screen.getByRole("tab", { name: "Sources" })).toHaveAttribute("aria-selected", "true");
    expect(window.location.search).toBe("?sources=open");
  });
});
