/**
 * A tracker source's teams in the edit dialog: each team, or the workspace, lists its own
 * data sets; Save sends a changed one again with its whole `include`, and customer
 * requests are offered only once `namespace.get` answers the place restricted.
 */
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getNamespace } from "../api";
import { listKnowledgeSources, parseKnowledgeSourceLinks, updateKnowledgeSource } from "../api/knowledgeSources";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { unlabeledControls } from "../test/axe";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";

vi.mock("../api", async (load) => ({
  ...(await load<typeof import("../api")>()),
  getNamespace: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../api/knowledgeSources")>()),
  listKnowledgeSources: vi.fn(),
  parseKnowledgeSourceLinks: vi.fn(),
  updateKnowledgeSource: vi.fn(),
}));

const NS = { org: "acme", namespace: "eng" };
const ENG = { type: "team", id: "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10" };
const OPS = { type: "team", id: "1c7f2b63-4d2f-4b68-8e2c-6a3b0f8d5e21", include: ["issues", "customer_requests"] };
const SOURCE: KnowledgeSource = {
  name: "tracker",
  kind: "linear",
  credential_mode: "shared",
  access: "namespace",
  items: [ENG, OPS],
  include: ["issues", "projects", "project_updates", "documents", "customer_requests"],
  config: {},
  created_by: "",
  created_at: "",
  teams: [
    { id: ENG.id, key: "ENG", name: "Engineering", status: "ok", private: false },
    { id: OPS.id, key: "OPS", name: "Operations", status: "ok", private: false },
  ],
  sync: {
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
  },
};

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] },
  });
  vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({ links: [] });
  vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [SOURCE] });
  vi.mocked(updateKnowledgeSource).mockResolvedValue({
    name: "tracker",
    items: [ENG, OPS],
    include: [],
    config: {},
    added: [],
    removed: [],
    probe: { documents: 0, more: false, sample: [] },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

function classified(classification: "standard" | "restricted") {
  vi.mocked(getNamespace).mockResolvedValue({ namespace: NS.namespace, classification } as Awaited<
    ReturnType<typeof getNamespace>
  >);
}

function open() {
  render(<EditSourceItemsDialog {...NS} source={SOURCE} canManage onClose={vi.fn()} onUpdated={vi.fn()} />);
}

const sets = (team: string) => within(screen.getByRole("group", { name: `Data sets of Team ${team}` }));

describe("EditSourceItemsDialog for a tracker source of teams", () => {
  it("sends a team whose data sets changed again with its whole include", async () => {
    classified("restricted");
    open();
    await waitFor(() =>
      expect(sets("Operations (OPS)").getByRole("checkbox", { name: "Customer requests" })).toBeChecked(),
    );
    expect(sets("Engineering (ENG)").getByRole("checkbox", { name: "Projects" })).toBeChecked();
    await userEvent.click(sets("Engineering (ENG)").getByRole("checkbox", { name: "Projects" }));
    expect(unlabeledControls(document.body)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(await screen.findByText(/data sets changed for 1 item/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "tracker", {
      add_items: [{ ...ENG, include: ["issues", "project_updates", "documents"] }],
    });
  });

  it("offers no customer requests on a standard place and leaves them out of what it sends", async () => {
    classified("standard");
    open();
    await waitFor(() => expect(getNamespace).toHaveBeenCalled());
    expect(sets("Operations (OPS)").queryByRole("checkbox", { name: "Customer requests" })).toBeNull();
    await userEvent.click(sets("Operations (OPS)").getByRole("checkbox", { name: "Projects" }));
    await userEvent.click(screen.getByRole("button", { name: "Review changes" }));
    await userEvent.click(await screen.findByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "tracker", {
      add_items: [{ ...OPS, include: ["issues", "projects"] }],
    });
  });

  it("refuses a team left with no data set", async () => {
    classified("restricted");
    open();
    const eng = sets("Engineering (ENG)");
    for (const name of ["Issues and their comments", "Projects", "Project updates", "Project documents"])
      await userEvent.click(eng.getByRole("checkbox", { name }));
    expect(screen.getByText("Each team or workspace reads at least one data set.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
  });
});
