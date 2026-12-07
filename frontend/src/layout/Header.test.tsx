import { act, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type MyNamespaceEntry, signOut } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useNewDialogs } from "../lib/newDialogs";
import { INVITE_LINK, keptInviteLink } from "../lib/inviteLink";
import { Header } from "./Header";

// The header says what the role lets you do. A viewer on a claim-only namespace gets a
// disabled "+ New" that names the reason, not a live one the server would refuse. The
// phone header carries a search button that reveals the palette input.

const listMine = vi.fn();
const auth = vi.hoisted(() => ({ off: null as boolean | null }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    isAuthDisabled: () => auth.off ?? actual.isAuthDisabled(),
    listMine: (...args: unknown[]) => listMine(...args),
    listMemories: vi.fn(async () => ({ entries: [], truncated: false, total: 0 })),
    listProfile: vi.fn(async () => ({ entries: [] })),
    browseNamespaces: vi.fn(async () => []),
    listGrants: vi.fn(async () => ({ rows: [] })),
    listPendingApprovals: vi.fn(async () => ({ rows: [] })),
    signOut: vi.fn(() => true),
  };
});

const identity = { org: "dev", namespace: "reporter-public", agent: "dashboard" };
const jwtOnly: MyNamespaceEntry[] = [
  {
    namespace: "reporter-public",
    role: "jwt",
    status: "active",
    visibility: "public",
    description: "",
    joined_at: null,
    is_new: false,
    kind: "memory",
  },
];

/** The window's width the media queries read: 900 px (from md, below lg) unless a test
 *  sets it. */
let viewport = 900;
beforeEach(() => {
  resetNamespaceRoleCache();
  listMine.mockReset();
  useStore.setState({ identity, view: "memories", myNamespaces: null });
  useNewDialogs.setState({ memory: false, document: false });
  viewport = 900;
  auth.off = null;
  vi.stubGlobal("matchMedia", (query: string) => {
    const min = /min-width: (\d+)px/.exec(query);
    return {
      matches: min ? viewport >= Number(min[1]) : false,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    };
  });
});

describe("Header", () => {
  it("disables New for a viewer token on a claim-only namespace, and says why", async () => {
    listMine.mockResolvedValue(jwtOnly);
    useStore.setState({ whoami: { authenticated: true, subject: "v@example.com", org: "dev", roles: ["VIEWER"] } });
    render(<Header />);
    // The live button is replaced by the disabled one once list_mine resolves.
    // aria-disabled, not disabled: the trigger stays focusable so its tooltip can say why.
    await waitFor(() => expect(screen.getByRole("button", { name: "New" })).toHaveAttribute("aria-disabled", "true"));
    expect(screen.getByRole("button", { name: "New" })).toHaveAccessibleDescription(
      /^Needs writer on .+\. An admin of it can grant that\.$/,
    );
  });

  it("keeps New live for a writer token on the same namespace", async () => {
    listMine.mockResolvedValue(jwtOnly);
    useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
    render(<Header />);
    await waitFor(() => expect(listMine).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: "New" })).toBeEnabled();
  });

  it("keeps New live for a `*` writer token that list_mine holds no row for", async () => {
    listMine.mockResolvedValue([]);
    useStore.setState({
      whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"], namespaces: ["*"] },
    });
    render(<Header />);
    await waitFor(() => expect(listMine).toHaveBeenCalled());
    await act(async () => {});
    const add = screen.getByRole("button", { name: "New" });
    expect(add).toBeEnabled();
    expect(add).not.toHaveAttribute("aria-disabled");
  });

  it("names the icon-only New in a tooltip below lg", async () => {
    listMine.mockResolvedValue(jwtOnly);
    useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
    render(<Header />);
    await waitFor(() => expect(listMine).toHaveBeenCalled());
    await userEvent.setup().hover(screen.getByRole("button", { name: "New" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("New");
    // the tooltip only repeats the name: it is not read again as the description
    expect(screen.getByRole("button", { name: "New" })).not.toHaveAttribute("aria-describedby");
  });

  it("keeps New's focus when the window crosses lg and its tooltip comes or goes", async () => {
    let width = 1400;
    const listeners = new Set<() => void>();
    vi.stubGlobal("matchMedia", (query: string) => ({
      get matches() {
        const min = /min-width: (\d+)px/.exec(query);
        return min ? width >= Number(min[1]) : false;
      },
      addEventListener: (_: string, f: () => void) => listeners.add(f),
      removeEventListener: (_: string, f: () => void) => listeners.delete(f),
    }));
    try {
      listMine.mockResolvedValue(jwtOnly);
      useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
      render(<Header />);
      await waitFor(() => expect(screen.getByRole("button", { name: "New" })).toBeEnabled());
      const button = screen.getByRole("button", { name: "New" });
      act(() => button.focus());
      for (const w of [900, 1400]) {
        width = w;
        act(() => {
          for (const f of listeners) f();
        });
        expect(screen.getByRole("button", { name: "New" })).toBe(button);
        expect(button).toHaveFocus();
      }
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("reads the 8540 store slice first and skips the list_mine read", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "v@example.com", org: "dev", roles: ["VIEWER"] },
      myNamespaces: jwtOnly,
    });
    render(<Header />);
    await waitFor(() => expect(screen.getByRole("button", { name: "New" })).toHaveAttribute("aria-disabled", "true"));
    // PendingApprovalsBell reads list_mine on its own; the role hook must not add a call.
    expect(listMine.mock.calls.length).toBeLessThanOrEqual(1);
  });

  it("never locks New while the role is unknown", async () => {
    listMine.mockRejectedValue(new Error("offline"));
    useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
    render(<Header />);
    await waitFor(() => expect(listMine).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: "New" })).toBeEnabled();
  });

  // The placeholder drawn before the search's body loads makes the body's checks, the
  // token's claims included, so it does not change when the body arrives.
  it("offers asking in the search's placeholder only where the search will, not with auth off", () => {
    viewport = 1440;
    auth.off = false;
    listMine.mockResolvedValue(jwtOnly);
    const { unmount } = render(<Header />);
    expect(screen.getByLabelText("Search Loom")).toHaveAttribute("placeholder", "Search or ask a question");
    unmount();
    auth.off = true;
    const again = render(<Header />);
    expect(screen.getByLabelText("Search Loom")).toHaveAttribute("placeholder", "Search profile, memories, library…");
    again.unmount();
    // An org-wide token keeps the assistant from answering, so the search won't offer it.
    auth.off = false;
    const b64 = (o: object) => btoa(JSON.stringify(o)).replace(/=+$/, "");
    localStorage.setItem("loom_token_v1", `${b64({ alg: "HS256" })}.${b64({ org: "*", sub: "ada" })}.sig`);
    try {
      render(<Header />);
      expect(screen.getByLabelText("Search Loom")).toHaveAttribute("placeholder", "Search profile, memories, library…");
    } finally {
      localStorage.removeItem("loom_token_v1");
    }
  });

  it("has a Search button that reveals the palette input", async () => {
    listMine.mockResolvedValue(jwtOnly);
    useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
    render(<Header />);
    const search = screen.getByRole("button", { name: "Search" });
    expect(search).toHaveAttribute("aria-expanded", "false");
    await userEvent.setup().click(search);
    expect(search).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByLabelText("Search Loom")).toHaveFocus();
  });

  it("leaves New out below md: the phone's More sheet has it", async () => {
    viewport = 390;
    listMine.mockResolvedValue(jwtOnly);
    useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
    render(<Header />);
    await waitFor(() => expect(listMine).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "New" })).toBeNull();
    // The sheet opens the dialog the header mounts.
    act(() => useNewDialogs.setState({ memory: true }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("holds the Ask AI button right after the search field, before the actions", () => {
    listMine.mockResolvedValue(jwtOnly);
    render(<Header />);
    const ask = screen.getByRole("button", { name: "Ask AI" });
    expect(ask).toHaveAttribute("data-focus-key", "assistant-launcher");
    const search = screen.getByLabelText("Search Loom");
    const controls = [...document.querySelectorAll("header input, header button")];
    expect(controls.indexOf(ask)).toBe(controls.indexOf(search) + 1);
  });
});

// A dialog is mounted while it is open — closed, AddMemoryDialog/AddDocumentDialog ran
// their hooks and element trees on every page's boot (42 ms of main thread at 4x CPU).
it("mounts no dialog while closed, and one when New → Document is chosen", async () => {
  listMine.mockResolvedValue(jwtOnly);
  useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
  render(<Header />);
  await waitFor(() => expect(screen.getByRole("button", { name: "New" })).toBeEnabled());
  expect(screen.queryByRole("dialog")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "New" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: /Document/ }));
  expect(await screen.findByRole("dialog")).toBeInTheDocument();
});

// The header's Add adds to the header's namespace: a Library that moves to a collection
// (Back) closes it, and offers no Document while it shows one.
it("closes its Add document when the Library moves to a collection, and offers none there", async () => {
  listMine.mockResolvedValue(jwtOnly);
  useStore.setState({
    libraryElsewhere: false,
    whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] },
  });
  render(<Header />);
  await waitFor(() => expect(screen.getByRole("button", { name: "New" })).toBeEnabled());
  await userEvent.click(screen.getByRole("button", { name: "New" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: /Document/ }));
  expect(await screen.findByRole("dialog")).toBeInTheDocument();
  act(() => useStore.setState({ libraryElsewhere: true }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await userEvent.click(screen.getByRole("button", { name: "New" }));
  expect(await screen.findByRole("menuitem", { name: /Memory/ })).toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: /Document/ })).toBeNull();
  useStore.setState({ libraryElsewhere: false });
});

// The New menu is a real menu: arrow keys move between items, Escape closes it and puts
// focus back on the trigger.
it("moves through New's items with the arrow keys and returns focus on Escape", async () => {
  listMine.mockResolvedValue(jwtOnly);
  useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
  const user = userEvent.setup();
  render(<Header />);
  const trigger = screen.getByRole("button", { name: "New" });
  await waitFor(() => expect(trigger).toBeEnabled());
  trigger.focus();
  await user.keyboard("{Enter}");
  expect(trigger).toHaveAttribute("aria-expanded", "true");
  const memory = await screen.findByRole("menuitem", { name: "Memory" });
  await waitFor(() => expect(memory).toHaveFocus());
  await user.keyboard("{ArrowDown}");
  expect(screen.getByRole("menuitem", { name: "Document" })).toHaveFocus();
  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  expect(trigger).toHaveFocus();
});

// The account menu says who is signed in through its name: the block at its top holds no
// menu item, so in menu mode a screen reader never reads it.
it("names the account menu after the signed-in subject and org", async () => {
  listMine.mockResolvedValue(jwtOnly);
  useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
  render(<Header />);
  await userEvent.click(screen.getByRole("button", { name: "Account: w@example.com" }));
  const menu = await screen.findByRole("menu", { name: "Signed in as w@example.com, org dev" });
  expect(screen.getByText("Signed in as").closest("[aria-hidden='true']")).not.toBeNull();
  expect(menu).toContainElement(screen.getByRole("menuitem", { name: "Settings" }));
});

// A header menu's trigger keeps the menu's open state, which its open style reads, also
// under a tooltip (New's, below lg): the tooltip's own state never takes its place.
it("keeps each header menu's trigger in the menu's open state while it is open", async () => {
  listMine.mockResolvedValue(jwtOnly);
  useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
  render(<Header />);
  await waitFor(() => expect(listMine).toHaveBeenCalled());
  for (const name of ["Account: w@example.com", "New"]) {
    const trigger = screen.getByRole("button", { name });
    await userEvent.click(trigger);
    await screen.findByRole("menu");
    expect(trigger).toHaveAttribute("data-state", "open");
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(trigger).toHaveAttribute("data-state", "closed"));
  }
});

// The dashboard has no keyboard shortcuts: the header has no shortcuts button and its
// search shows no key chip, and Ctrl K, ⌘K and ? do nothing.
it("has no shortcuts button or key chip, and takes no Ctrl K, ⌘K or ?", async () => {
  listMine.mockResolvedValue(jwtOnly);
  useStore.setState({ whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"] } });
  const { container } = render(<Header />);
  await screen.findByRole("button", { name: "Account: w@example.com" });
  expect(screen.queryByRole("button", { name: /keyboard shortcuts/i })).toBeNull();
  expect(container.querySelector("kbd")).toBeNull();
  expect(container.querySelector("[aria-keyshortcuts]")).toBeNull();
  await userEvent.keyboard("{Control>}k{/Control}{Meta>}k{/Meta}?");
  expect(screen.getByLabelText("Search Loom")).not.toHaveFocus();
  expect(screen.queryByRole("dialog")).toBeNull();
});

describe("Sign out", () => {
  afterEach(() => sessionStorage.removeItem(INVITE_LINK));

  // `false`: another account's token is stored here, which the reload signs in.
  it.each([
    ["dev", true, null],
    ["dev", false, null],
    ["acme", true, { secret: "s3cret", org: "acme", namespace: "team" }],
  ])("leaves no invitation link kept for its org; a link to %s, signed out %s, is then %o", async (org, out, left) => {
    sessionStorage.setItem(INVITE_LINK, JSON.stringify({ secret: "s3cret", org, namespace: "team" }));
    useStore.setState({ whoami: { authenticated: true, subject: "ann", org: "dev", roles: [] } });
    listMine.mockResolvedValue(jwtOnly);
    vi.mocked(signOut).mockReturnValueOnce(out);
    const user = userEvent.setup();
    render(<Header />);
    await user.click(screen.getByRole("button", { name: "Account: ann" }));
    await user.click(await screen.findByRole("menuitem", { name: /Sign out/ }));
    expect(keptInviteLink()).toEqual(left);
  });
});
