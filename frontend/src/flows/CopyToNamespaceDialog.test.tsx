import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { copyMemoryTo, getNamespace, type NamespaceInfo, type MyNamespaceEntry, type WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { CopyToNamespaceDialog } from "./CopyToNamespaceDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getNamespace: vi.fn(async () => null),
  copyMemoryTo: vi.fn(),
}));

// A copy goes to another memory namespace you write: never a repository, a tracker or a
// collection.

const entry = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
  ...over,
});

// The destinations come from the stored list_mine rows, as Propose to namespace's do.
const MINE = [
  entry("team"),
  entry("ops"),
  entry("docs", { role: "viewer" }),
  entry("col-r", { kind: "collection", title: "Research" }),
  entry("code-x", { kind: "code" }),
  entry("issues", { kind: "tracker" }),
];
const person: WhoAmI = { authenticated: true, subject: "o@example.com", org: "dev", roles: ["USER"], namespaces: [] };

beforeEach(() => {
  useStore.setState({
    whoami: person,
    myNamespaces: MINE,
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("CopyToNamespaceDialog", () => {
  // Fails when Copy offers what Propose to namespace does not: a namespace the person cannot
  // write, a collection, a repository, a tracker or the memory's own namespace.
  it("offers the namespaces Propose to namespace offers", async () => {
    render(
      <CopyToNamespaceDialog
        open
        onOpenChange={() => {}}
        onPropose={() => {}}
        source={{ org: "dev", namespace: "team", agent: "loom-ui" }}
        memoryKey="k"
        searchable
        textExpires={false}
      />,
    );
    const select = await screen.findByLabelText(/Destination namespace/);
    await waitFor(() => expect(select).not.toHaveAttribute("data-disabled"));
    const key = screen.getByLabelText(/Key in destination/);
    await userEvent.type(key, "billing/howto/retry-invoice");
    expect(key).not.toHaveAttribute("aria-invalid");
    await userEvent.click(select);
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await within(options).findByText("ops · writer");
    expect([...options.querySelectorAll("[cui-select-item]")].map((o) => o.textContent)).toEqual(["ops · writer"]);
  });

  it("offers a proposal for the chosen destination without sending a live copy", async () => {
    vi.mocked(getNamespace).mockResolvedValueOnce({
      writer_proposals: "required",
      writer_proposals_exempt: false,
    } as NamespaceInfo);
    const offer = vi.fn();
    render(
      <CopyToNamespaceDialog
        open
        onOpenChange={() => {}}
        onPropose={offer}
        source={{ org: "dev", namespace: "team", agent: "loom-ui" }}
        memoryKey="billing/howto/retry"
        searchable
        textExpires={false}
      />,
    );
    await userEvent.click(await screen.findByLabelText(/Destination namespace/));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText("ops · writer"));
    expect(await screen.findByText(/ops requires admin review/)).toBeVisible();
    expect(screen.queryByLabelText(/Key in destination/)).toBeNull();
    expect(screen.queryByText(/skips review|search for the copy immediately/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Open proposal form" }));
    expect(offer).toHaveBeenCalledWith("ops");
    expect(copyMemoryTo).not.toHaveBeenCalled();
  });

  // Fails when the dialog does not say the copy skips review, or names no reviewed way.
  it("says the copy is live in the other namespace with no review", () => {
    render(
      <CopyToNamespaceDialog
        open
        onOpenChange={() => {}}
        onPropose={() => {}}
        source={{ org: "dev", namespace: "team", agent: "loom-ui" }}
        memoryKey="k"
        searchable
        textExpires={false}
      />,
    );
    expect(screen.getByRole("dialog", { name: "Copy live to namespace" })).toHaveTextContent(
      "Copy k from team. The original stays here. A live copy links back to it and skips review. " +
        "Agents can search for the copy immediately. For admin review first, choose Propose to namespace.",
    );
  });

  // Fails when the dialog promises search for a copy no search returns: a 'high' one or an
  // episodic one has no search document, and neither has its copy.
  it("promises no search for a memory no search returns", () => {
    render(
      <CopyToNamespaceDialog
        open
        onOpenChange={() => {}}
        onPropose={() => {}}
        source={{ org: "dev", namespace: "team", agent: "loom-ui" }}
        memoryKey="k"
        searchable={false}
        textExpires={false}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: "Copy live to namespace" });
    expect(dialog).toHaveTextContent("This copy will stay out of search.");
    expect(dialog).not.toHaveTextContent("searchable");
  });

  // Fails when the dialog leaves out that a copy of a memory whose expiry removes its text
  // carries that expiry, for a live copy or where the destination takes a proposal, or says
  // it of any other memory.
  it("says the copy's text goes with its source's when the source's expiry removes its text", async () => {
    const said = "The copy's text is removed when this memory's expiry passes.";
    const dialog = (textExpires: boolean) => (
      <CopyToNamespaceDialog
        open
        onOpenChange={() => {}}
        onPropose={() => {}}
        source={{ org: "dev", namespace: "team", agent: "loom-ui" }}
        memoryKey="k"
        searchable
        textExpires={textExpires}
      />
    );
    const plain = render(dialog(false));
    expect(screen.getByRole("dialog", { name: "Copy live to namespace" })).not.toHaveTextContent(said);
    plain.unmount();

    vi.mocked(getNamespace).mockResolvedValueOnce({
      writer_proposals: "required",
      writer_proposals_exempt: false,
    } as NamespaceInfo);
    render(dialog(true));
    const live = screen.getByRole("dialog", { name: "Copy live to namespace" });
    expect(live).toHaveTextContent(`choose Propose to namespace. ${said}`);
    await userEvent.click(await screen.findByLabelText(/Destination namespace/));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText("ops · writer"));
    expect(await screen.findByText(/ops requires admin review/)).toBeVisible();
    expect(live).toHaveTextContent(`Copy k from team. The original stays here. ${said}`);
  });
});
