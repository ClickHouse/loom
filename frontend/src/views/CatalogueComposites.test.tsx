// The Catalogue tab's Composite reads over a fake `fetch`: what a viewer and a namespace
// admin see of a namespace's composite reads, what a caller the tab took as admin and the
// list did not sees, the loading, failed, empty and op-absent states, and the confirmations
// of Remove and Discard this version with what each sends.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CompositeEntry } from "../api/composites";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, within } from "../test/rtl";
import type { PlaceNoun } from "../lib/knowledgeSources";
import { adminRoleNeeded, CatalogueComposites, REMOVE_MESSAGE, SERVING_UNCHANGED } from "./CatalogueComposites";

// The dialogs have their own tests: here they only have to open.
vi.mock("../flows/CompositeApproveDialog", () => ({
  CompositeApproveDialog: ({ entry }: { entry: CompositeEntry }) => (
    <div role="dialog" aria-label={`Approve ${entry.name}`} />
  ),
}));
vi.mock("../flows/CompositeFromFileDialog", () => ({
  CompositeFromFileDialog: () => <div role="dialog" aria-label="Add a composite read from a file" />,
}));

const WAIT = { timeout: 5000 };
const APPROVED_DIGEST = "a".repeat(64);
const PENDING_DIGEST = "b".repeat(64);

const APPROVED: CompositeEntry = {
  name: "blocker_fixes",
  digest: APPROVED_DIGEST,
  state: "approved",
  description: "Blocker issues matching a topic.",
  params: [{ name: "topic", type: "string", required: true, default: null, description: "Words." }],
  parts: [
    { id: "blockers", kind: "search" },
    { id: "fixes", kind: "fetch" },
  ],
  waves: [["blockers"], ["fixes"]],
  example: { op: "eng/composite/blocker_fixes", params: { topic: "<topic>" } },
};
const detail = (id: string, kind: "search" | "fetch", op: string) => ({
  id,
  kind,
  op,
  namespace: "eng",
  request: { top_k: 20 },
  bindings: [],
});
const ADMIN_APPROVED: CompositeEntry = {
  ...APPROVED,
  parts: [detail("blockers", "search", "search.query"), detail("fixes", "fetch", "knowledge.get")],
  lint: [],
};
const PENDING: CompositeEntry = {
  ...ADMIN_APPROVED,
  digest: PENDING_DIGEST,
  state: "pending",
  description: "Blocker issues of a topic.",
};

let listed: () => Response;
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  if (path === "/v1/knowledge.composite.remove") return Response.json({ name: "blocker_fixes", removed: [] });
  if (path !== "/v1/knowledge.composite.list") throw new Error(`unexpected call: ${path}`);
  return listed();
});
const list = (composites: CompositeEntry[]) => () => Response.json({ composites });
/** The bodies sent to `path`, without the label the client puts on every call. */
const sent = (path: string) =>
  fetchMock.mock.calls
    .filter(([p]) => p === path)
    .map(([, init]) => {
      const { consumer: _label, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });

const onChanged = vi.fn();
const section = (admin: boolean, refresh: number, noun: PlaceNoun = "namespace") => (
  <main>
    <CatalogueComposites org="acme" namespace="eng" noun={noun} admin={admin} refresh={refresh} onChanged={onChanged} />
    <ConfirmViewport />
  </main>
);
const show = (admin: boolean, noun: PlaceNoun = "namespace") => render(section(admin, 0, noun));

beforeEach(() => vi.stubGlobal("fetch", fetchMock));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("the Composite reads section", () => {
  // Fails when a viewer is shown a control, asks for pending versions, or loses the
  // approved entry's parameters, parts or call.
  it("shows a viewer the approved entries without controls", async () => {
    listed = list([APPROVED]);
    const { baseElement } = show(false);
    const entry = await screen.findByRole("region", { name: /^blocker_fixes, Approved/ }, WAIT);
    expect(within(entry).getByText("Approved · version aaaaaaaaaaaa")).toBeInTheDocument();
    expect(within(entry).getByRole("table", { name: "Parameters of blocker_fixes" })).toHaveTextContent("topic");
    expect(within(entry).getByRole("list", { name: "Parts of blocker_fixes" })).toHaveTextContent(
      "blockers · searchfixes · fetch",
    );
    expect(within(entry).getByText(/"op":"live\.query"/)).toHaveTextContent("eng/composite/blocker_fixes");
    expect(screen.queryByRole("button")).toBeNull();
    expect(sent("/v1/knowledge.composite.list")).toEqual([{ org: "acme", namespace: "eng", include_pending: false }]);
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when a viewer's tab shows a section with nothing in it.
  it("leaves the section out for a viewer when nothing is approved", async () => {
    listed = list([]);
    show(false);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await vi.waitFor(() => expect(screen.queryByText("Loading composite reads")).toBeNull());
    expect(screen.queryByRole("region", { name: "Composite reads" })).toBeNull();
  });

  // Fails when an admin's empty section does not say how one is added, naming the op in
  // code, or names the wrong place.
  it.each(["namespace", "collection"] as const)(
    "tells an admin how a composite read is added when there is none (%s)",
    async (noun) => {
      listed = list([]);
      show(true, noun);
      const op = await screen.findByText("knowledge.composite.set", {}, WAIT);
      expect(op.tagName).toBe("CODE");
      expect(op.parentElement).toHaveTextContent(
        `No composite read in this ${noun} yet. Add one from a file, or call knowledge.composite.set.`,
      );
      expect(screen.getByRole("button", { name: "Add from file" })).toBeInTheDocument();
    },
  );

  // Fails when the section offers a change to a caller the tab took as admin and the list
  // did not, does not say why, names the wrong place, hides itself or tells that caller how
  // to add one when the list is empty, or says why to a caller both took as admin.
  it.each(["namespace", "collection"] as const)(
    "says why it withholds the changes when the list did not take the caller as admin (%s)",
    async (noun) => {
      const notAdmin = { field: "include_pending", requested: true, served: false, reason: "namespace_admin_only" };
      listed = () => Response.json({ composites: [APPROVED], applied: [notAdmin] });
      const { baseElement } = show(true, noun);
      expect(await screen.findByRole("region", { name: /^blocker_fixes, Approved/ }, WAIT)).toBeInTheDocument();
      expect(screen.getByText(adminRoleNeeded(noun))).toBeVisible();
      expect(screen.queryByRole("button")).toBeNull();
      expect(sent("/v1/knowledge.composite.list")).toEqual([{ org: "acme", namespace: "eng", include_pending: true }]);
      expect(await axeViolations(baseElement)).toEqual([]);
      cleanup();
      listed = () => Response.json({ composites: [], applied: [notAdmin] });
      show(true, noun);
      const region = await screen.findByRole("region", { name: "Composite reads" }, WAIT);
      expect(within(region).getByText(adminRoleNeeded(noun))).toBeVisible();
      expect(within(region).queryByText(/^No composite read/)).toBeNull();
      expect(within(region).queryByRole("button")).toBeNull();
      cleanup();
      listed = list([ADMIN_APPROVED]);
      show(true, noun);
      expect(await screen.findByRole("button", { name: "Add from file" }, WAIT)).toBeInTheDocument();
      expect(screen.queryByText(adminRoleNeeded(noun))).toBeNull();
    },
  );

  // Fails when a failed read shows an empty section, or Retry does not read again.
  it("shows a failed read with Retry", async () => {
    listed = () => Response.json({ detail: "boom" }, { status: 500, headers: { "X-Request-Id": "req-9" } });
    const user = userEvent.setup();
    show(true);
    expect(await screen.findByText(/req-9/, {}, WAIT)).toBeInTheDocument();
    listed = list([]);
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("knowledge.composite.set", {}, WAIT)).toBeInTheDocument();
  });

  // Fails when the tab's Refresh leaves a version set elsewhere since the list was read
  // off the section.
  it("reads again on each of the tab's reads", async () => {
    listed = list([APPROVED]);
    const { rerender } = show(false);
    await screen.findByRole("region", { name: /^blocker_fixes, Approved/ }, WAIT);
    listed = list([APPROVED, { ...APPROVED, name: "open_risks" }]);
    rerender(section(false, 1));
    expect(await screen.findByRole("region", { name: /^open_risks, Approved/ }, WAIT)).toBeInTheDocument();
    expect(sent("/v1/knowledge.composite.list")).toHaveLength(2);
  });

  // Fails when a server without the op shows an error in place of no section.
  it("hides the section on a server without the op", async () => {
    listed = () => Response.json({ detail: { code: "UNKNOWN_OP" } }, { status: 404 });
    show(true);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await vi.waitFor(() => expect(screen.queryByText("Loading composite reads")).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("region", { name: "Composite reads" })).toBeNull();
  });

  // Fails when Remove sends without asking, sends on Cancel, or sends a digest, which would
  // discard a version in place of retiring the name.
  it("asks before Remove and sends the name alone", async () => {
    listed = list([ADMIN_APPROVED]);
    const user = userEvent.setup();
    show(true);
    const entry = await screen.findByRole("region", { name: /^blocker_fixes, Approved/ }, WAIT);
    await user.click(within(entry).getByRole("button", { name: "Remove" }));
    const ask = await screen.findByRole("dialog", { name: "Remove blocker_fixes?" }, WAIT);
    expect(ask).toHaveTextContent(REMOVE_MESSAGE);
    await user.click(within(ask).getByRole("button", { name: "Cancel" }));
    expect(sent("/v1/knowledge.composite.remove")).toEqual([]);
    await user.click(within(entry).getByRole("button", { name: "Remove" }));
    const again = await screen.findByRole("dialog", { name: "Remove blocker_fixes?" }, WAIT);
    await user.click(within(again).getByRole("button", { name: "Remove" }));
    await vi.waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(sent("/v1/knowledge.composite.remove")).toEqual([{ org: "acme", namespace: "eng", name: "blocker_fixes" }]);
  });

  // Fails when a pending entry offers a whole-name Remove, hides what it changes, or its
  // Discard sends other than its own digest.
  it("offers a pending entry Approve and Discard this version, which sends its digest", async () => {
    listed = list([PENDING, ADMIN_APPROVED]);
    const user = userEvent.setup();
    show(true);
    const entry = await screen.findByRole("region", { name: /^blocker_fixes, Pending approval/ }, WAIT);
    expect(within(entry).getByText("Pending approval · version bbbbbbbbbbbb")).toBeInTheDocument();
    expect(within(entry).getByRole("list", { name: "Changes from the serving version" })).toHaveTextContent(
      "Description changed",
    );
    expect(within(entry).getByText("blockers · search · search.query · eng")).toBeInTheDocument();
    expect(within(entry).queryByRole("button", { name: "Remove" })).toBeNull();
    await user.click(within(entry).getByRole("button", { name: "Approve" }));
    expect(await screen.findByRole("dialog", { name: "Approve blocker_fixes" }, WAIT)).toBeInTheDocument();

    await user.click(within(entry).getByRole("button", { name: "Discard this version" }));
    const ask = await screen.findByRole("dialog", { name: "Discard version bbbbbbbbbbbb of blocker_fixes?" }, WAIT);
    expect(ask).toHaveTextContent(SERVING_UNCHANGED);
    await user.click(within(ask).getByRole("button", { name: "Discard" }));
    await vi.waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(sent("/v1/knowledge.composite.remove")).toEqual([
      { org: "acme", namespace: "eng", name: "blocker_fixes", digest: PENDING_DIGEST },
    ]);
  });
});
