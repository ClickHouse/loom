/**
 * Each native kind's fields come from one module: Add a source draws its items and options
 * from `KIND_FIELDS`, and Edit items draws the fields the two share from the same kind
 * module. The census derives each kind's labelled fields from the add form and finds every
 * one in Edit items, but for those `ADD_ONLY` names with the reason Edit items has none.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getNamespace } from "../../api";
import { inspectKnowledgeSource, listKnowledgeSources } from "../../api/knowledgeSources";
import {
  emptySourceForm,
  NOTION_WORKSPACE_WORDS,
  PRIVATE_TEAMS_WORDS,
  SLACK_PRIVATE_WORDS,
  type KnowledgeSource,
  type KnowledgeSourceDetail,
  type SourceForm,
} from "../../lib/knowledgeSources";
import { useStore } from "../../lib/state";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { EditSourceItemsDialog } from "../EditSourceItemsDialog";
import { AddSourceDialog } from "../KnowledgeSourceDialog";
import { KIND_FIELDS, kindFieldsFor, type NativeKind } from "./index";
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
        items: [
          { type: "channel", id: "C0123DSGN" },
          { type: "follow", include: ["eng-*"], exclude: [] },
          { type: "propose", include: ["help-*"], exclude: [] },
        ],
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
        kind_options: { archived: "keep" },
      } as KnowledgeSource;
  }
}

/** The kinds that have fields of their own. */
const NATIVE_KINDS = Object.keys(KIND_FIELDS) as NativeKind[];

/** What Add a source asks of each kind before it draws the kind's fields: as the form holds
 *  it, and as a person picks it in the dialog. Each turns on what draws more fields. */
const ASKED: Record<NativeKind, { form: Partial<SourceForm>; pick: () => void }> = {
  github: {
    form: {},
    pick: () => fireEvent.click(screen.getByRole("radio", { name: "GitHub issues" })),
  },
  notion: {
    form: { credentialMode: "shared", notionWorkspace: true },
    pick: () => {
      fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
      fireEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
      fireEvent.click(screen.getByRole("switch", { name: NOTION_WORKSPACE_WORDS.label }));
    },
  },
  slack: {
    form: { follow: true, propose: true },
    pick: () => {
      fireEvent.click(screen.getByRole("radio", { name: "Slack channels" }));
      fireEvent.click(screen.getByRole("switch", { name: FOLLOW_CHANNELS_LABEL }));
      fireEvent.click(screen.getByRole("switch", { name: PROPOSE_CHANNELS_LABEL }));
    },
  },
  linear: {
    form: { credentialMode: "shared", linearScope: "teams" },
    pick: () => {
      fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
      fireEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
      fireEvent.click(screen.getByRole("radio", { name: "Teams" }));
    },
  },
};

const PRIVATE_TEAMS_FIXED =
  "Who reads a source's private teams is fixed when it is added: Edit items shows it as text.";
/** The fields Add a source draws for a kind that Edit items does not, each with why. */
const ADD_ONLY: Record<NativeKind, Record<string, string>> = {
  github: {
    "textbox: Repositories (owner/name or repository links, one per line)":
      "Edit items lists the held repositories and adds others under Repositories to add.",
  },
  notion: {},
  slack: {
    "textbox: Channels (optional)": "Edit items lists the held channels and adds others under Channel links to add.",
    "textbox: Contact for removal requests (optional)": "The contact goes into the notice; Loom does not store it.",
  },
  linear: {
    "textbox: Teams (keys such as ENG, or team ids, one per line)":
      "Edit items changes the held teams' data sets and adds no team.",
    [`radio: ${PRIVATE_TEAMS_WORDS.leaveOut}`]: PRIVATE_TEAMS_FIXED,
    [`radio: ${PRIVATE_TEAMS_WORDS.namespace}`]: PRIVATE_TEAMS_FIXED,
  },
};

/** The roles of the controls a person fills in or sets. */
const FIELD_ROLES = ["textbox", "spinbutton", "switch", "checkbox", "radio"] as const;

/** Each control under `container` a person fills in or sets, as `role: accessible name`.
 *  The name matcher is handed each control's name as the role query computes it. */
function labelledFields(container: HTMLElement): string[] {
  return FIELD_ROLES.flatMap((role) => {
    const names: string[] = [];
    within(container).queryAllByRole(role, {
      name: (name) => {
        names.push(`${role}: ${name}`);
        return true;
      },
    });
    return names;
  });
}

/** The labelled fields Add a source draws for `kind` from its module, on a standard
 *  namespace whose deployment offers no member access. */
function kindFields(kind: NativeKind): string[] {
  const { ItemsFields, OptionsFields } = KIND_FIELDS[kind];
  const props = {
    form: { ...emptySourceForm(), kind, ...ASKED[kind].form },
    set: () => {},
    noun: "namespace" as const,
    restricted: false,
    teamMembers: false,
  };
  const { container, unmount } = render(
    <>
      <ItemsFields {...props} />
      {OptionsFields && <OptionsFields {...props} />}
    </>,
  );
  const fields = labelledFields(container);
  unmount();
  return fields;
}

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
  ASKED[kind].pick();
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

  // Fails when Add a source draws a field for a kind that Edit items lacks, and ADD_ONLY
  // gives no reason; or when ADD_ONLY names a field the add form no longer draws.
  it.each(NATIVE_KINDS)("Edit items offers every %s field Add a source does but those it leaves out", async (kind) => {
    const fields = kindFields(kind);
    expect(Object.keys(ADD_ONLY[kind]).filter((f) => !fields.includes(f))).toEqual([]);
    openAdd(kind);
    await settled();
    const added = labelledFields(screen.getByRole("dialog"));
    expect(fields.filter((f) => !added.includes(f))).toEqual([]);
    cleanup();
    render(<EditSourceItemsDialog {...NS} source={listed(kind)} canManage onClose={vi.fn()} onUpdated={vi.fn()} />);
    await settled();
    const edit = labelledFields(screen.getByRole("dialog"));
    expect(fields.filter((f) => !Object.hasOwn(ADD_ONLY[kind], f) && !edit.includes(f))).toEqual([]);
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
