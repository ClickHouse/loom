/**
 * Proposing a slack source's channels by name on the dashboard: the add form's Propose
 * channels by name switch sends a propose item with no statement, and an empty list of
 * names to propose keeps the form from being checked; Edit items replaces the item and
 * removes it when the switch is turned off; Source details list the offers to the place's
 * administrator beside the channels waiting for their notice, each offer with a checkbox
 * and a confirmed one with the step left and none, and confirm both through one notice in
 * two groups, each found channel with the way to settle it that its origin calls for,
 * while a reader is shown no offer.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { addKnowledgeSource, inspectKnowledgeSource, updateKnowledgeSource } from "../api/knowledgeSources";
import { listTimeTitle } from "../lib/format";
import {
  OFFER_NOTE,
  PROPOSE_NEEDS_INCLUDE,
  SETTLE_UNOFFERED,
  SETTLE_WITHOUT_READING,
  sourceAddBody,
  type AccessRule,
  type KnowledgeSource,
  type KnowledgeSourceChannel,
  type KnowledgeSourceDetail,
  type SourceCaller,
  type SourceForm,
} from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations, unlabeledControls } from "../test/axe";
import { ConfirmChannelsDialog, PROPOSED_GROUP, WAITING_GROUP } from "./ConfirmChannelsDialog";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";
import { PROPOSE_LABELS } from "./FollowPatterns";
import { AddSourceDialog } from "./KnowledgeSourceDialog";
import { FOLLOW_CHANNELS_LABEL, PROPOSE_CHANNELS_LABEL } from "./SourceRegistrationFields";
import { SourceDetailsDialog } from "./SourceDetailsDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
  inspectKnowledgeSource: vi.fn(),
  listKnowledgeSources: vi.fn(),
  updateKnowledgeSource: vi.fn(),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const NS = { org: "acme", namespace: "eng" };
const TOKEN = "xoxb-1234567890-abcdefghij";
const NOTICE = "Loom now reads the public messages of this channel, so that people with access to Eng can search them.";
const RULE: AccessRule = { reader_policy: "collection_wide", reason: "", stores_copy: true, limits: [] };
const SINCE = "2026-12-01T09:00:00+00:00";
const HINT = "add the app to the channel: /invite @loom";
const SYNC = {
  requested_at: "",
  last_synced_at: "",
  status: "",
  documents_seen: 0,
  changed: 0,
  removed: 0,
  unconverted: 0,
  unconverted_reasons: {},
  skipped: 0,
  error: "",
};
const PROPOSE = { type: "propose", include: ["eng-*"], exclude: [] };
const ADMIN: SourceCaller = { subject: "ada", admin: true, writer: true, platformAdmin: false, closed: false };
const UPDATED = {
  name: "eng-slack",
  items: [],
  include: [],
  config: {},
  added: [],
  removed: [],
  probe: { documents: 0, more: false, sample: [] },
};

const channel = (n: number, follow: string, more: Partial<KnowledgeSourceChannel> = {}): KnowledgeSourceChannel => ({
  id: `C${String(n).padStart(8, "0")}`,
  name: `eng-${n}`,
  status: "ok",
  read_from: "",
  follow,
  ...more,
});
const pending = (n: number) => channel(n, "pending_notice", { pending_since: SINCE });
const proposed = (n: number) => channel(n, "proposed", { origin: "propose", proposed_since: SINCE });
const awaiting = (n: number) => channel(n, "awaiting_member", { origin: "propose", confirmed_at: SINCE, hint: HINT });
// An offer whose confirmation the notice outlived: it waits for its notice again.
const rewaiting = (n: number) =>
  channel(n, "pending_notice", { origin: "propose", proposed_since: SINCE, pending_since: SINCE });

const SOURCE: KnowledgeSource = {
  name: "eng-slack",
  kind: "slack",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  items: [PROPOSE],
  channels: [],
  backfill_days: 0,
  notice: NOTICE,
  mine_decisions: true,
  created_by: "ada",
  created_at: "",
  sync: SYNC,
};

const sentUpdates = () => vi.mocked(updateKnowledgeSource).mock.calls.map((call) => call[2]);

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

describe("adding a slack source that proposes channels by name", () => {
  function fillPropose(include: string) {
    render(<AddSourceDialog open onOpenChange={() => {}} {...NS} label="Eng" noun="namespace" onAdded={vi.fn()} />);
    fireEvent.click(screen.getByRole("radio", { name: "Slack channels" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "eng-slack" } });
    fireEvent.change(screen.getByLabelText(/^Bot token/), { target: { value: TOKEN } });
    fireEvent.click(screen.getByRole("switch", { name: PROPOSE_CHANNELS_LABEL }));
    fireEvent.change(screen.getByRole("textbox", { name: PROPOSE_LABELS.include }), { target: { value: include } });
  }

  it("sends the propose item and adds it with no statement, since nothing is joined or read", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      name: "eng-slack",
      kind: "slack",
      namespace: "eng",
      config: {},
      probe: { documents: 0, more: false, sample: [], channels: [] },
      channels: [],
      backfill_days: 30,
      notice: NOTICE,
      dry_run: dryRun,
      access_rule: RULE,
    }));
    fillPropose("eng-*");
    expect(screen.getByRole("textbox", { name: "Channels (optional)" })).toHaveValue("");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const add = screen.getByRole("button", { name: "Add source" });
    await waitFor(() => expect(add).toBeEnabled());
    expect(screen.queryByRole("checkbox", { name: /I've told the members/ })).toBeNull();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(add);
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    const call = vi.mocked(addKnowledgeSource).mock.calls[1];
    if (!call) throw new Error("no add call");
    expect(sourceAddBody(call[0].org, call[0].namespace, call[1] as SourceForm, call[2])).toMatchObject({
      items: [{ type: "propose", include: ["eng-*"], exclude: [] }],
      members_notified: false,
    });
  });

  it("keeps the form from a check until a name to propose is given", () => {
    fillPropose("");
    expect(screen.getByText(PROPOSE_NEEDS_INCLUDE)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: PROPOSE_LABELS.include }), { target: { value: "Eng Team" } });
    expect(screen.getByText("Include, line 1: use a-z, 0-9, -, _, * and ?.")).toBeInTheDocument();
    expect(addKnowledgeSource).not.toHaveBeenCalled();
  });
});

describe("editing a slack source's propose item", () => {
  function edit(source: KnowledgeSource) {
    const onUpdated = vi.fn();
    render(<EditSourceItemsDialog {...NS} source={source} canManage onClose={vi.fn()} onUpdated={onUpdated} />);
    return { onUpdated };
  }
  const named = { ...SOURCE, items: [{ type: "channel", id: "C0123ABCD", read_from: SINCE }, PROPOSE] };

  it("replaces a changed propose item", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
    const { onUpdated } = edit(named);
    const include = screen.getByRole("textbox", { name: PROPOSE_LABELS.include });
    expect(include).toHaveValue("eng-*");
    fireEvent.change(screen.getByRole("textbox", { name: PROPOSE_LABELS.exclude }), { target: { value: "eng-old" } });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(sentUpdates()).toEqual([{ add_items: [{ type: "propose", include: ["eng-*"], exclude: ["eng-old"] }] }]);
  });

  it("removes the propose item when the switch is turned off", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
    const { onUpdated } = edit(named);
    fireEvent.click(screen.getByRole("switch", { name: PROPOSE_CHANNELS_LABEL }));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(sentUpdates()).toEqual([{ remove_items: [{ type: "propose" }] }]);
  });

  it("offers no switch on a source of private channels, which proposes none", () => {
    edit({ ...named, items: named.items.slice(0, 1), kind_options: { private_channels: { access: "members" } } });
    expect(screen.getByRole("switch", { name: FOLLOW_CHANNELS_LABEL })).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: PROPOSE_CHANNELS_LABEL })).not.toBeInTheDocument();
  });

  it("names an emptied list of names to propose and saves nothing", () => {
    edit(named);
    fireEvent.change(screen.getByRole("textbox", { name: PROPOSE_LABELS.include }), { target: { value: "" } });
    expect(screen.getByText(new RegExp(PROPOSE_NEEDS_INCLUDE))).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });
});

describe("a slack source's offers in its details", () => {
  const detail = (channels: KnowledgeSourceChannel[], items = [PROPOSE]): KnowledgeSourceDetail => ({
    ...SOURCE,
    items,
    channels,
    propose: {
      include: ["eng-*"],
      exclude: [],
      listed_at: SINCE,
      read: "ok",
      proposed: channels.filter((c) => c.follow === "proposed").length,
      awaiting: channels.filter((c) => c.follow === "awaiting_member").length,
      skipped_count: 0,
    },
    documents: [],
  });

  function details(caller: SourceCaller = ADMIN) {
    render(
      <SourceDetailsDialog
        org="acme"
        namespace="eng"
        name="eng-slack"
        noun="namespace"
        caller={caller}
        onChanged={vi.fn()}
        onClose={() => {}}
      />,
    );
  }

  async function section() {
    const heading = await screen.findByRole("heading", { name: /^Channels waiting for their notice/ });
    return heading.closest("section") as HTMLElement;
  }

  it("lists the offers beside the waiting channels and confirms both in one notice", async () => {
    const follow = { type: "follow", include: ["ops-*"], exclude: [] };
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(
      detail([pending(1), pending(2), proposed(3), proposed(4), awaiting(5)], [follow, PROPOSE]),
    );
    vi.mocked(updateKnowledgeSource).mockImplementation(async (_id, _name, body) => ({
      ...UPDATED,
      confirmed: body.confirm_channels ?? [],
    }));
    details();
    const list = await section();
    // A list of both says how to settle each kind.
    const settle = within(list).getByText(/^Nothing of these channels is read/).textContent;
    expect(settle).toContain(SETTLE_WITHOUT_READING);
    expect(settle).toContain(`${OFFER_NOTE} ${SETTLE_UNOFFERED}`);
    expect(within(list).getAllByText(`Proposed since ${listTimeTitle(SINCE)}`)).toHaveLength(2);
    expect(within(list).getAllByText(`Waiting since ${listTimeTitle(SINCE)}`)).toHaveLength(2);
    expect(within(list).getByText(`Confirmed; ${HINT}`)).toBeInTheDocument();
    expect(within(list).queryByRole("checkbox", { name: "#eng-5 (C00000005)" })).toBeNull();
    expect(
      screen.getByText(/^Proposes public channels named eng-\*: 2 proposed, 1 waiting for the app\./),
    ).toBeTruthy();
    fireEvent.click(within(list).getByRole("checkbox", { name: "Select all (4)" }));
    expect(within(list).getByRole("status")).toHaveTextContent("4 selected");
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(within(list).getByRole("button", { name: "Confirm…" }));
    const dialog = await screen.findByRole("dialog", { name: "Confirm channels" });
    expect(within(dialog).getByRole("heading", { name: WAITING_GROUP })).toBeInTheDocument();
    expect(within(dialog).getByRole("heading", { name: PROPOSED_GROUP })).toBeInTheDocument();
    expect(within(dialog).getByText(`${SETTLE_WITHOUT_READING} ${SETTLE_UNOFFERED}`)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /^I've told the members/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm 4 channels" }));
    expect(await within(dialog).findByText("Batch 1 of 1: 4 confirmed.")).toBeInTheDocument();
    expect(sentUpdates()).toEqual([
      expect.objectContaining({
        confirm_channels: ["C00000001", "C00000002", "C00000003", "C00000004"],
        members_notified: true,
      }),
    ]);
  });

  it("lists a propose-only source's offer and its confirmed one", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail([proposed(1), awaiting(2)]));
    details();
    const list = await section();
    expect(within(list).getByRole("checkbox", { name: "Select all (1)" })).toBeInTheDocument();
    expect(within(list).getByText(`Confirmed; ${HINT}`)).toBeInTheDocument();
  });

  it("settles an offer back to its notice as an offer, not by removing the app", async () => {
    // Fails when the guidance goes by the follow state: the app is not in an offered
    // channel, and removing it never takes an offer off the list.
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail([rewaiting(1)]));
    details();
    const list = await section();
    const settle = within(list).getByText(/^Nothing of these channels is read/).textContent;
    expect(settle).toContain(`${OFFER_NOTE} ${SETTLE_UNOFFERED}`);
    expect(settle).not.toContain(SETTLE_WITHOUT_READING);
    fireEvent.click(within(list).getByRole("checkbox", { name: "Select all (1)" }));
    fireEvent.click(within(list).getByRole("button", { name: "Confirm…" }));
    const dialog = await screen.findByRole("dialog", { name: "Confirm channels" });
    expect(within(dialog).getByText(SETTLE_UNOFFERED)).toBeInTheDocument();
    expect(dialog.textContent).toContain(OFFER_NOTE);
    expect(dialog.textContent).not.toContain(SETTLE_WITHOUT_READING);
  });

  it("shows a reader no offer", async () => {
    // The server hides the offers from a reader below admin and counts none.
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail([]));
    details({ ...ADMIN, admin: false, writer: false });
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalled());
    expect(screen.queryByRole("heading", { name: /^Channels waiting for their notice/ })).toBeNull();
    expect(screen.queryByText(/proposed/i)).toBeNull();
  });
});

describe("confirming offers", () => {
  it("sends 150 offers in batches of 100 and 50", async () => {
    vi.mocked(updateKnowledgeSource).mockImplementation(async (_id, _name, body) => ({
      ...UPDATED,
      confirmed: body.confirm_channels ?? [],
    }));
    const offers = Array.from({ length: 150 }, (_, i) => proposed(i + 1));
    render(
      <ConfirmChannelsDialog
        org="acme"
        namespace="eng"
        source="eng-slack"
        notice={NOTICE}
        days={0}
        channels={offers}
        onChanged={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("heading", { name: PROPOSED_GROUP })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: WAITING_GROUP })).toBeNull();
    fireEvent.click(screen.getByRole("checkbox", { name: /^I've told the members/ }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm 150 channels" }));
    expect(await screen.findByText("Every chosen channel is confirmed.")).toBeInTheDocument();
    expect(sentUpdates().map((b) => b.confirm_channels?.length)).toEqual([100, 50]);
  });
});
