/**
 * Each native kind's fields come from one module: Add a source draws its items and options
 * from `KIND_FIELDS`, and Edit items draws the controls the two share from the same kind
 * module, so a field the add form offers reads the same in the edit dialog.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getNamespace } from "../../api";
import { inspectKnowledgeSource, listKnowledgeSources } from "../../api/knowledgeSources";
import {
  LINEAR_DATA_SETS,
  NOTION_WORKSPACE_WORDS,
  SLACK_PRIVATE_WORDS,
  type KnowledgeSource,
  type KnowledgeSourceDetail,
} from "../../lib/knowledgeSources";
import { useStore } from "../../lib/state";
import { act, cleanup, fireEvent, render, screen, waitFor } from "../../test/rtl";
import { EditSourceItemsDialog } from "../EditSourceItemsDialog";
import { AddSourceDialog } from "../KnowledgeSourceDialog";
import { KIND_FIELDS, kindFieldsFor, type NativeKind } from "./index";
import { PULLS_LABEL } from "./github";
import { FOLLOW_CHANNELS_LABEL, PROPOSE_CHANNELS_LABEL } from "./slack";

vi.mock("../../api", async (load) => ({
  ...(await load<typeof import("../../api")>()),
  getNamespace: vi.fn(),
}));
vi.mock("../../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../../api/knowledgeSources")>()),
  inspectKnowledgeSource: vi.fn(),
  listKnowledgeSources: vi.fn(),
}));
vi.mock("../../lib/sharedReads", async (load) => ({
  ...(await load<typeof import("../../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const NS = { org: "acme", namespace: "research" };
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
const TEAM = { type: "team", id: "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10", include: ["issues"] };

/** A shared source of `kind` the namespace reads, as the list answers it. */
function listed(kind: NativeKind): KnowledgeSource {
  const base = {
    credential_mode: "shared",
    access: "namespace",
    config: {},
    created_by: "",
    created_at: "",
    sync: SYNC,
  };
  switch (kind) {
    case "github":
      return {
        ...base,
        name: "issues",
        kind,
        items: [{ type: "repository", id: "acme/api", owner: "acme", name: "api" }],
      } as KnowledgeSource;
    case "notion":
      return { ...base, name: "wiki", kind, items: [{ type: "workspace" }] } as KnowledgeSource;
    case "slack":
      return {
        ...base,
        name: "chat",
        kind,
        items: [{ type: "channel", id: "C0123DSGN" }],
        channels: [{ id: "C0123DSGN", name: "design", status: "ok", read_from: "2026-11-01T00:00:00+00:00" }],
        backfill_days: 0,
      } as KnowledgeSource;
    case "linear":
      return {
        ...base,
        name: "tracker",
        kind,
        items: [TEAM],
        teams: [{ id: TEAM.id, key: "ENG", name: "Engineering", status: "ok", private: false }],
      } as KnowledgeSource;
  }
}

/** The kinds that have fields of their own. */
const NATIVE_KINDS = Object.keys(KIND_FIELDS) as NativeKind[];

/** The kind's radio on Add a source, and what the form asks before it draws the kind's items. */
const PICK: Record<NativeKind, () => void> = {
  github: () => fireEvent.click(screen.getByRole("radio", { name: "GitHub issues" })),
  notion: () => {
    fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
    fireEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
    fireEvent.click(screen.getByRole("switch", { name: NOTION_WORKSPACE_WORDS.label }));
  },
  slack: () => fireEvent.click(screen.getByRole("radio", { name: "Slack channels" })),
  linear: () => {
    fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
    fireEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
    fireEvent.click(screen.getByRole("radio", { name: "Teams" }));
  },
};

/** The controls both forms draw from the kind's module, by role and accessible name. A
 *  github repository's pull request switch is one for the new source's repositories on the
 *  add form and one for each held repository in Edit items. */
const DATA_SETS = LINEAR_DATA_SETS.filter((o) => o.value !== "customer_requests").map((o) => o.label);
const SHARED: Record<NativeKind, { add: [string, string][]; edit: [string, string][] }> = {
  github: { add: [["switch", PULLS_LABEL]], edit: [["switch", `${PULLS_LABEL} of acme/api`]] },
  notion: {
    add: [
      ["textbox", NOTION_WORKSPACE_WORDS.dataSources],
      ["textbox", NOTION_WORKSPACE_WORDS.creators],
    ],
    edit: [
      ["textbox", NOTION_WORKSPACE_WORDS.dataSources],
      ["textbox", NOTION_WORKSPACE_WORDS.creators],
    ],
  },
  slack: {
    add: [
      ["switch", FOLLOW_CHANNELS_LABEL],
      ["switch", PROPOSE_CHANNELS_LABEL],
    ],
    edit: [
      ["switch", FOLLOW_CHANNELS_LABEL],
      ["switch", PROPOSE_CHANNELS_LABEL],
    ],
  },
  linear: {
    add: DATA_SETS.map((label) => ["checkbox", label]),
    edit: DATA_SETS.map((label) => ["checkbox", label]),
  },
};

/** Lets every read made so far answer and render, so an absence asserted after it holds. */
const settled = () => act(() => new Promise<void>((done) => setTimeout(done, 0)));

function classified(classification: "standard" | "restricted") {
  vi.mocked(getNamespace).mockResolvedValue({ namespace: NS.namespace, classification } as Awaited<
    ReturnType<typeof getNamespace>
  >);
}

function openAdd(kind: NativeKind, slackPrivateChannels = false) {
  render(
    <AddSourceDialog
      open
      onOpenChange={() => {}}
      {...NS}
      label="Research"
      noun="namespace"
      allowShared
      slackPrivateChannels={slackPrivateChannels}
      onAdded={vi.fn()}
    />,
  );
  PICK[kind]();
}

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] },
  });
  classified("standard");
  vi.mocked(inspectKnowledgeSource).mockResolvedValue({
    boards: [],
    proposed_boards: [],
    proposals_capped: 0,
  } as unknown as KnowledgeSourceDetail);
  vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [] });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

describe("the native kinds' fields", () => {
  // Fails when a native kind has no fields of its own, or another kind is given some.
  it("gives every native kind its items fields, and no other kind any", () => {
    for (const kind of NATIVE_KINDS) {
      expect(KIND_FIELDS[kind].ItemsFields, kind).toBeTypeOf("function");
      expect(kindFieldsFor(kind), kind).toBe(KIND_FIELDS[kind]);
    }
    for (const kind of ["gdrive", "recording", "mcp", "constructor", ""]) expect(kindFieldsFor(kind), kind).toBeNull();
  });

  // Fails when Add a source and Edit items stop drawing a kind's shared control from the
  // same module, so one of them names or offers it differently.
  it.each(NATIVE_KINDS)("Add a source and Edit items draw the same %s controls", async (kind) => {
    openAdd(kind);
    for (const [role, name] of SHARED[kind].add) expect(await screen.findByRole(role, { name }), name).toBeVisible();
    cleanup();
    render(<EditSourceItemsDialog {...NS} source={listed(kind)} canManage onClose={vi.fn()} onUpdated={vi.fn()} />);
    for (const [role, name] of SHARED[kind].edit) expect(await screen.findByRole(role, { name }), name).toBeVisible();
  });

  // Fails when either form offers customer requests on a standard namespace, or withholds
  // them on a restricted one.
  it.each(["standard", "restricted"] as const)(
    "offers customer requests on a %s namespace as both forms decide it",
    async (c) => {
      classified(c);
      const offered = c === "restricted";
      openAdd("linear");
      await waitFor(() => expect(getNamespace).toHaveBeenCalled());
      await settled();
      if (offered) expect(await screen.findByRole("checkbox", { name: "Customer requests" })).toBeVisible();
      else expect(screen.queryByRole("checkbox", { name: "Customer requests" })).toBeNull();
      cleanup();
      render(
        <EditSourceItemsDialog {...NS} source={listed("linear")} canManage onClose={vi.fn()} onUpdated={vi.fn()} />,
      );
      await waitFor(() => expect(getNamespace).toHaveBeenCalledTimes(2));
      await settled();
      if (offered) expect(await screen.findByRole("checkbox", { name: "Customer requests" })).toBeVisible();
      else expect(screen.queryByRole("checkbox", { name: "Customer requests" })).toBeNull();
    },
  );

  // Fails when Private channels is drawn, even disabled, where the namespace is not
  // restricted or the deployment does not allow them.
  it.each([
    ["restricted", "off"],
    ["standard", "on"],
  ] as const)("draws no Private channels on a %s namespace with the deployment's switch %s", async (c, on) => {
    classified(c);
    openAdd("slack", on === "on");
    await settled();
    // With the switch off the dialog reads no classification; on, the one read has answered.
    expect(getNamespace).toHaveBeenCalledTimes(on === "on" ? 1 : 0);
    expect(screen.queryByRole("checkbox", { name: SLACK_PRIVATE_WORDS.read })).toBeNull();
    expect(screen.queryByText(SLACK_PRIVATE_WORDS.legend)).toBeNull();
  });

  it("draws Private channels on a restricted namespace with the deployment's switch on", async () => {
    classified("restricted");
    openAdd("slack", true);
    expect(await screen.findByRole("checkbox", { name: SLACK_PRIVATE_WORDS.read })).toBeVisible();
  });
});
