/** The Answers tab of a namespace's and a collection's settings: the default answer set as a
 *  checklist of the namespaces its admin reads (list_mine and collection.list), a stored
 *  member in neither list marked, bounded by the server's limit, saved through
 *  `namespace.register` or `collection.settings_set`, shown only to whoever manages the
 *  subject, its collections read once the tab is shown, and locked for one who does not
 *  administer it or whom `namespace.get` served the set filtered. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import type { CollectionEntry, MyNamespaceEntry, NamespaceInfo } from "../../api";
import { ANSWERS_TAB_TOO_MANY } from "../../lib/answerSetWords";
import { COLLECTIONS_LISTED } from "../../lib/collections";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import { invalidateShared } from "../../lib/sharedReads";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ROLE_NAMESPACE, renderAsRoles, roleState } from "../../test/renderAsRoles";
import { act, fireEvent, render, screen, within } from "../../test/rtl";
import { CollectionSettingsDialog } from "../CollectionSettingsDialog";
import { NamespaceSettingsDialog } from "../NamespaceSettingsDialog";
import { SettingRows } from "./SettingRows";
import type { SettingsSubject } from "./tabs";

const NAMESPACE: SettingsSubject = { kind: "namespace", org: "dev", namespace: ROLE_NAMESPACE };
const COLLECTION: SettingsSubject = { kind: "collection", org: "dev", collection: "col-plans", address: "col-plans" };

const INFO: NamespaceInfo = {
  namespace: ROLE_NAMESPACE,
  owner_email: "owner@example.com",
  description: "",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  visibility: "private",
  assistant_default_namespaces: ["docs-public", "docs-restricted"],
  assistant_max_namespaces: 16,
  // Served to an admin alone, as the whole default set is.
  attribution_opt_out: [],
  created_at: "",
  updated_at: "",
};

const row = (namespace: string, extra: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  kind: "memory",
  description: "",
  joined_at: null,
  is_new: false,
  ...extra,
});

// What namespace.get answers, what collection.list answers (its rows, or a function), and
// what a settings call answers next: a body, or a failure as [status, detail].
let stored: Partial<NamespaceInfo>;
let collections: CollectionEntry[] | (() => Promise<Response>);
let answers: (Record<string, unknown> | [number, Record<string, unknown>])[];
const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers });
const READS = ["/v1/namespace.get", "/v1/collection.list"];
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  if (path === "/v1/namespace.get") return json({ found: true, ...stored });
  if (path === "/v1/collection.list")
    return typeof collections === "function" ? collections() : json({ collections, next_cursor: null });
  if (path !== "/v1/namespace.register" && path !== "/v1/collection.settings_set")
    return json({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
  const next = answers.shift() ?? { registered: true, namespace: ROLE_NAMESPACE };
  return Array.isArray(next)
    ? json({ detail: next[1] }, next[0], { "X-Request-Id": "req-7" })
    : json({ namespace: ROLE_NAMESPACE, ...next });
});
const posted = () =>
  fetchMock.mock.calls
    .filter(([path]) => !READS.includes(path))
    .map(([path, init]) => [path, JSON.parse(init.body) as Record<string, unknown>] as const);
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

async function tab(subject: SettingsSubject = NAMESPACE, info: Partial<NamespaceInfo> = INFO, admin = true) {
  stored = info;
  const reread = vi.fn(async (): Promise<NamespaceInfo | null> => stored as NamespaceInfo);
  const view = render(
    <SettingRows
      tab="answers"
      subject={subject}
      info={info as NamespaceInfo}
      admin={admin}
      locked={false}
      reread={reread}
      hold={(r) => r()}
    />,
  );
  await settle();
  return { reread, view };
}

const field = () => screen.getByRole("group", { name: "Default answer set" });
const box = (name: string) => within(field()).getByRole("checkbox", { name });
const save = () => screen.getByRole("button", { name: "Save changes" });

beforeEach(() => {
  vi.clearAllMocks();
  answers = [];
  collections = [];
  // The collections are a shared read: each test reads its own.
  invalidateShared();
  const admin = roleState("admin");
  useStore.setState({
    ...admin,
    myNamespaces: [
      ...admin.myNamespaces,
      row("docs-public"),
      row("col-ab12", { kind: "collection", title: "Release notes" }),
      row("scratch"),
    ],
    membershipSettled: true,
  });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("the Answers tab", () => {
  it("lists what the admin reads, checks the stored set and marks a member their namespaces do not list", async () => {
    const { view } = await tab();
    expect(field()).toHaveTextContent(
      "Namespaces an answer here reads when the question names none. Each reader sees only the ones they can read.",
    );
    expect(box("docs-public")).toBeChecked();
    expect(box("docs-restricted (not in your namespaces)")).toBeChecked();
    expect(box("Release notes")).not.toBeChecked();
    expect(box("scratch")).not.toBeChecked();
    // The subject itself is never an option: an answer here always reads it.
    expect(within(field()).queryByRole("checkbox", { name: ROLE_NAMESPACE })).toBeNull();
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
    expect(await axeViolations(view.container)).toEqual([]);
  });

  it.each([
    ["a namespace", NAMESPACE, "Up to 3 namespaces, this namespace included."],
    ["a collection", COLLECTION, "Up to 3 namespaces, this collection included."],
  ] as const)("disables every unchecked option at the limit, %s counted", async (_what, subject, line) => {
    await tab(subject, { ...INFO, assistant_default_namespaces: [], assistant_max_namespaces: 3 });
    await userEvent.click(box("docs-public"));
    await userEvent.click(box("scratch"));
    expect(box("Release notes")).toBeDisabled();
    expect(field()).toHaveTextContent(line);
    await userEvent.click(box("scratch"));
    expect(box("Release notes")).toBeEnabled();
  });

  it("says the namespaces are loading until the list is in, and that it failed once membership settled without it", async () => {
    useStore.setState({ myNamespaces: null, membershipSettled: false });
    const { view } = await tab();
    expect(field()).toHaveTextContent("Loading namespaces…");
    expect(within(field()).queryAllByRole("checkbox")).toEqual([]);
    act(() => useStore.setState({ membershipSettled: true }));
    expect(field()).toHaveTextContent("Couldn't load the namespaces you read; reload the page to try again.");
    expect(field()).not.toHaveTextContent("Loading namespaces…");
    expect(within(field()).queryAllByRole("checkbox")).toEqual([]);
    expect(await axeViolations(view.container)).toEqual([]);
  });

  it("lists a collection the admin reads only through a group, by its title, and does not mark it", async () => {
    // Shared with a group the admin is in: collection.list serves it, list_mine does not.
    collections = [{ namespace: "col-hb", parent: "", personal: false, role: "viewer", title: "Handbook" }];
    await tab(NAMESPACE, { ...INFO, assistant_default_namespaces: ["col-hb"] });
    expect(box("Handbook")).toBeChecked();
    expect(within(field()).getByRole("group", { name: "Collections" })).toHaveTextContent("Handbook");
    expect(field()).not.toHaveTextContent("not in your namespaces");
  });

  it("mounts a group's checked names and its first 100 others, and the filter reaches the rest", async () => {
    collections = Array.from({ length: 150 }, (_, i) => ({
      namespace: `col-${String(i).padStart(3, "0")}`,
      parent: "",
      personal: false,
      role: "viewer",
      title: "",
    }));
    await tab(NAMESPACE, { ...INFO, assistant_default_namespaces: ["col-149"] });
    // 151 collections with Release notes: col-000 to col-099, and col-149, checked.
    const group = within(field()).getByRole("group", { name: "Collections" });
    expect(within(group).getAllByRole("checkbox")).toHaveLength(101);
    expect(box("col-149")).toBeChecked();
    expect(group).toHaveTextContent("50 more not shown. Filter to find them.");
    expect(within(group).queryByRole("checkbox", { name: "col-120" })).toBeNull();
    await userEvent.type(screen.getByRole("textbox", { name: "Filter namespaces" }), "col-120");
    expect(box("col-120")).not.toBeChecked();
    expect(field()).not.toHaveTextContent("more not shown");
  });

  it("says a list cut at the Library's bound is cut, and leaves a stored collection past it unmarked", async () => {
    // Every page names a next one: the stored collection may sit past the last page read.
    collections = async () => json({ collections: [], next_cursor: "more" });
    await tab(NAMESPACE, { ...INFO, assistant_default_namespaces: ["col-past", "elsewhere"] });
    expect(field()).toHaveTextContent(ANSWERS_TAB_TOO_MANY(COLLECTIONS_LISTED));
    expect(box("col-past")).toBeChecked();
    expect(box("elsewhere (not in your namespaces)")).toBeChecked();
  });

  it("says the namespaces are loading while the collections are read, and that they failed after", async () => {
    let fail = () => {};
    collections = () => new Promise<Response>((resolve) => (fail = () => resolve(json({ detail: {} }, 500))));
    await tab();
    expect(field()).toHaveTextContent("Loading namespaces…");
    expect(within(field()).queryAllByRole("checkbox")).toEqual([]);
    await act(async () => fail());
    await settle();
    expect(field()).toHaveTextContent("Couldn't load the namespaces you read; reload the page to try again.");
    expect(within(field()).queryAllByRole("checkbox")).toEqual([]);
  });

  it.each([
    [NAMESPACE, "/v1/namespace.register"],
    [COLLECTION, "/v1/collection.settings_set"],
  ] as const)("saves the set for %j through %s", async (subject, path) => {
    await tab(subject);
    await userEvent.click(box("docs-public"));
    await userEvent.click(box("Release notes"));
    await userEvent.click(save());
    await settle();
    const [sentTo, body] = posted()[0]!;
    expect(sentTo).toBe(path);
    expect(body.assistant_default_namespaces).toEqual(["docs-restricted", "col-ab12"]);
  });

  it("leaves nothing to save once a box is checked back", async () => {
    await tab();
    await userEvent.click(box("docs-public"));
    expect(save()).toBeInTheDocument();
    await userEvent.click(box("docs-public"));
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
  });

  it("warns that a server a release behind did not apply the set, and keeps the change", async () => {
    await tab();
    await userEvent.click(box("scratch"));
    answers = [{ registered: true, ignored_args: ["assistant_default_namespaces"] }];
    await userEvent.click(save());
    await settle();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Not applied by this server: Default answer set. Try again after the upgrade.",
    );
    expect(box("scratch")).toBeChecked();
    expect(save()).toBeInTheDocument();
  });

  it("words a rollout refusal as the upgrade, and a set over the limit with the limit", async () => {
    await tab();
    await userEvent.click(box("scratch"));
    answers = [
      [503, { code: "OVERLOADED", message: "rollout", reason: "rollout_incomplete", retry_after_s: 30 }],
      [422, { code: "VALIDATION_FAILED", message: "too many", reason: "namespaces_over_limit", count: 4, limit: 3 }],
    ];
    await userEvent.click(save());
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
    await userEvent.click(save());
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(
      /^Up to 3 namespaces, this namespace included\. Request id req-7\.$/,
    );
  });

  it("keeps the row read-only on a server that does not serve it", async () => {
    const { assistant_default_namespaces: _absent, assistant_max_namespaces: _limit, ...older } = INFO;
    await tab(NAMESPACE, older);
    expect(box("docs-public")).toBeDisabled();
    expect(screen.getByText("This server does not serve this setting yet.")).toBeInTheDocument();
  });

  // Fails when a set `namespace.get` served filtered to what the caller reads can be saved:
  // the save would drop every member the caller was not shown.
  it.each([
    ["namespace", "the dashboard reads no admin role", NAMESPACE, false, true],
    ["namespace", "namespace.get serves no opt-out list", NAMESPACE, true, false],
    ["collection", "namespace.get serves no opt-out list", COLLECTION, true, false],
  ] as const)("locks the %s's set when %s, so no save drops a member", async (kind, _why, subject, admin, served) => {
    // Served as a non-admin is: only the members the caller reads, here one their list lacks.
    await tab(
      subject,
      {
        ...INFO,
        assistant_default_namespaces: ["docs-public", "elsewhere"],
        attribution_opt_out: served ? [] : null,
      },
      admin,
    );
    expect(field()).toHaveTextContent(`Only an admin of the ${kind} changes this set.`);
    for (const option of within(field()).getAllByRole("checkbox")) expect(option).toBeDisabled();
    fireEvent.click(box("docs-public"));
    fireEvent.click(box("elsewhere (not in your namespaces)"));
    expect(box("docs-public")).toBeChecked();
    expect(box("elsewhere (not in your namespaces)")).toBeChecked();
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
    expect(posted()).toEqual([]);
  });

  // The collection's dialog opens for its admin alone, so what namespace.get served decides.
  it.each([
    ["locks the set when namespace.get serves no opt-out list", true],
    ["leaves the set open when namespace.get serves the opt-out list", false],
  ] as const)("the collection's dialog %s", async (_what, locked) => {
    stored = {
      ...INFO,
      namespace: "col-plans",
      assistant_default_namespaces: ["docs-public"],
      attribution_opt_out: locked ? null : [],
    };
    const collection = { namespace: "col-plans", parent: "", personal: false, role: "admin" as const };
    render(<CollectionSettingsDialog org="dev" collection={collection} open onOpenChange={() => {}} />);
    await settle();
    // The collections are read once the tab is shown, not as the dialog opens.
    expect(fetchMock.mock.calls.some(([path]) => path === "/v1/collection.list")).toBe(false);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Answers" }));
    await settle();
    expect(screen.queryByText("Only an admin of the collection changes this set.") !== null).toBe(locked);
    expect(box("docs-public")).toHaveProperty("disabled", locked);
    expect(box("scratch")).toHaveProperty("disabled", locked);
  });

  it("shows the tab to whoever manages the namespace, and no tab below that", async () => {
    stored = INFO;
    const open = () => <NamespaceSettingsDialog open onOpenChange={() => {}} org="dev" namespace={ROLE_NAMESPACE} />;
    await renderAsRoles(open, ["admin"], async (_role, view) => {
      await settle();
      // The collections are read once the tab is shown, not as the dialog opens.
      expect(fetchMock.mock.calls.some(([path]) => path === "/v1/collection.list")).toBe(false);
      fireEvent.mouseDown(view.getByRole("tab", { name: "Answers" }));
      const panel = view.getByRole("tabpanel", { name: "Answers" });
      expect(within(panel).getByRole("group", { name: "Default answer set" })).toBeInTheDocument();
      await settle();
      expect(within(panel).getByRole("checkbox", { name: "docs-public (not in your namespaces)" })).toBeChecked();
    });
    await renderAsRoles(open, ["viewer"], async (_role, view) => {
      await settle();
      expect(view.queryByRole("tab", { name: "Answers" })).toBeNull();
      expect(view.queryByRole("group", { name: "Default answer set" })).toBeNull();
    });
  });

  it("locks the set for the owner completing a namespace's registration", async () => {
    stored = { ...INFO, assistant_default_namespaces: [], completes_registration: true, attribution_opt_out: null };
    const open = () => <NamespaceSettingsDialog open onOpenChange={() => {}} org="dev" namespace={ROLE_NAMESPACE} />;
    await renderAsRoles(open, ["writer"], async (_role, view) => {
      await settle();
      fireEvent.mouseDown(view.getByRole("tab", { name: "Answers" }));
      const panel = view.getByRole("tabpanel", { name: "Answers" });
      expect(panel).toHaveTextContent("Only an admin of the namespace changes this set.");
    });
  });
});
