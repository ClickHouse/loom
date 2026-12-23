import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../api";
import type { CleanUpGroup, CleanUpRow } from "../api/cleanUp";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { ToastViewport } from "../components/Toast";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { CleanUp } from "./CleanUp";

// Memories → Clean up over the real clients and a fake `fetch`, so a test reads the body
// the server would get: what each group says before, with and without rows, what the two
// actions ask, send and say, and where a link to one memory lands.

const VERSION = "1790000000000000123";
const UNTIL = "You can restore them until 6 January from Memories > Recently deleted.";

const memory = (key: string, over: Partial<CleanUpRow> = {}): CleanUpRow => ({
  memory_key: key,
  memory_id: `id-${key}`,
  version_text: VERSION,
  agent: "claude",
  user_id: "-",
  session_id: "-",
  reason: "Misled 3 times, used once",
  last_served_on: "2026-11-03",
  source_ref: "",
  ...over,
});

interface Answer {
  rows?: CleanUpRow[];
  total?: number;
  next_cursor?: string;
  may_expire?: boolean;
  why_not?: string;
  receipts_since?: string;
  degraded?: string[];
}

/** What `memory.clean_up` answers for each group, by its cursor ("" for the first page). */
let report: Record<CleanUpGroup, Record<string, Answer>>;
/** The details the next `memory.apply` calls refuse a key with. */
let refusals: Record<string, string>;
/** While set, a read waits for it. */
let held: Promise<void> | null;
const reads: Array<{ group: CleanUpGroup; cursor?: string; limit: number }> = [];
interface Applied {
  agent: string;
  user_id: string;
  session_id: string;
  target: { rows: Array<{ memory_key: string; version: string }> };
  reason: string;
}
const applied: Applied[] = [];

const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  const answer = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
  const body = JSON.parse(init.body);
  if (path === "/v1/memory.clean_up") {
    reads.push(body);
    if (held) await held;
    const page = report[body.group as CleanUpGroup][body.cursor ?? ""];
    const rows = page.rows ?? [];
    return answer({
      may_expire: true,
      why_not: "",
      ...page,
      rows,
      groups: [{ group: body.group, total: page.total ?? rows.length }],
    });
  }
  if (path === "/v1/memory.apply") {
    applied.push(body);
    // An answer comes a task later, as from a server: the closed dialog has given the focus back.
    await new Promise((resolve) => setTimeout(resolve, 0));
    const rows = (body as Applied).target.rows.map(({ memory_key }) =>
      refusals[memory_key]
        ? { memory_key, status: "refused", detail: refusals[memory_key] }
        : { memory_key, status: "applied", detail: "" },
    );
    return answer({ rows });
  }
  throw new Error(`unexpected call: ${path}`);
});

function seed(role: MyNamespaceEntry["role"]) {
  useStore.setState({
    authed: true,
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada@example.com", org: "acme", roles: ["USER"], namespaces: ["team"] },
    myNamespaces: [
      {
        namespace: "team",
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
    view: "clean-up",
  });
}

const page = () =>
  render(
    <>
      <main id="main">
        <CleanUp />
      </main>
      <ConfirmViewport />
      <ToastViewport />
    </>,
  );

/** A group's section, by its heading. */
const group = (name: string) => within(screen.getByRole("region", { name }));
const rowNames = (name: string) =>
  group(name)
    .queryAllByRole("checkbox", { name: /^Select [^a]/ })
    .map((c) => c.getAttribute("aria-label"));
const selectAll = (name: string) => group(name).getByRole("checkbox", { name: /^Select all/ });

describe("Clean up", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-23T12:00:00Z"));
    vi.stubGlobal("fetch", fetchMock);
    resetNamespaceRoleCache();
    window.history.replaceState(null, "", "/clean-up");
    reads.length = 0;
    applied.length = 0;
    refusals = {};
    held = null;
    report = {
      misleading: { "": { rows: [memory("deploy/window"), memory("db/port"), memory("ci/runner")] } },
      unused: { "": {} },
      not_served: { "": {} },
    };
    seed("writer");
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.useRealTimers();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("stands each heading over a skeleton, then says None for a group with no rows", async () => {
    let answerReads = () => {};
    held = new Promise((resolve) => {
      answerReads = resolve;
    });
    page();
    expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual([
      "Misleading",
      "No use reported",
      "Not served",
    ]);
    await waitFor(() => expect(reads).toHaveLength(3));
    expect(screen.queryByText("None")).toBeNull();
    expect(screen.queryByText("Nothing to clean up.")).toBeNull();
    await act(async () => answerReads());
    await waitFor(() => expect(screen.getAllByText("None")).toHaveLength(2));
    expect(screen.queryByText("Nothing to clean up.")).toBeNull();
    expect(screen.getByText("To keep a memory, open it and press Verify.")).toBeInTheDocument();
  });

  it("says there is nothing to clean up once every group is read and empty", async () => {
    report.misleading[""] = {};
    page();
    expect(await screen.findByText("Nothing to clean up.")).toBeInTheDocument();
    expect(screen.getAllByText("None")).toHaveLength(3);
  });

  it("selects nothing on open, and shows each row's reason, last day served and source", async () => {
    report.misleading[""].rows = [
      memory("deploy/window", { source_ref: "conversation:t-1" }),
      memory("db/port", { source_ref: "learning:9", last_served_on: "" }),
    ];
    const { container } = page();
    const open = await screen.findByRole("button", { name: "deploy/window" });
    expect(open).toHaveAccessibleDescription("Misled 3 times, used once");
    expect(screen.getAllByText("Last served 3 November")).toHaveLength(1);
    expect(screen.getByRole("link", { name: "Open conversation:t-1" })).toHaveAttribute(
      "href",
      "/conversations?namespace=team&thread=t-1",
    );
    // A source with no page to open is text.
    expect(screen.getByText("learning:9").closest("a")).toBeNull();
    for (const box of group("Misleading").getAllByRole("checkbox")) expect(box).not.toBeChecked();
    const expire = group("Misleading").getByRole("button", { name: "Expire memories" });
    expect(expire).toHaveAttribute("aria-disabled", "true");
    expect(expire).toHaveAccessibleDescription("Select memories first.");
    expect(selectAll("Misleading")).toHaveAccessibleName("Select all 2 shown");
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(open);
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy/window",
      inspectedAgent: "claude",
      inspectedScope: { namespace: "team", exact: true },
    });
  });

  it("expires the selected rows with one call for each writer, at the versions listed", async () => {
    report.misleading[""].rows = [
      memory("deploy/window"),
      memory("db/port", { user_id: "ada", session_id: "s-1" }),
      memory("ci/runner"),
      memory("left/alone"),
    ];
    page();
    await screen.findByRole("button", { name: "deploy/window" });
    await userEvent.click(selectAll("Misleading"));
    await userEvent.click(group("Misleading").getByRole("checkbox", { name: "Select left/alone" }));
    await userEvent.click(group("Misleading").getByRole("button", { name: "Expire 3 memories" }));

    // Cancel sends nothing, keeps the selection and gives the focus back.
    let dialog = await screen.findByRole("dialog", { name: "Expire 3 memories?" });
    expect(dialog).toHaveTextContent(`They leave search and recall now. ${UNTIL}`);
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    const expire = group("Misleading").getByRole("button", { name: "Expire 3 memories" });
    await waitFor(() => expect(expire).toHaveFocus());
    expect(applied).toEqual([]);

    await userEvent.click(expire);
    dialog = await screen.findByRole("dialog", { name: "Expire 3 memories?" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Expire" }));
    expect(await screen.findByText(`Expired 3 memories. ${UNTIL}`)).toHaveAttribute("role", "status");
    const change = {
      org: "acme",
      namespace: "team",
      action: "expire",
      expire: { ttl_seconds: 1, on_expire: "tombstone" },
      reason: "Misleading",
      dry_run: false,
      consumer: "loom-ui",
    };
    expect(applied).toEqual([
      {
        ...change,
        agent: "claude",
        user_id: "-",
        session_id: "-",
        target: {
          rows: [
            { memory_key: "deploy/window", version: VERSION },
            { memory_key: "ci/runner", version: VERSION },
          ],
        },
      },
      {
        ...change,
        agent: "claude",
        user_id: "ada",
        session_id: "s-1",
        target: { rows: [{ memory_key: "db/port", version: VERSION }] },
      },
    ]);
    // The rows leave and the count follows without a read; the heading has the focus.
    expect(rowNames("Misleading")).toEqual(["Select left/alone"]);
    expect(group("Misleading").getByText("1 misleading")).toBeInTheDocument();
    expect(reads).toHaveLength(3);
    expect(screen.getByRole("heading", { name: "Misleading" })).toHaveFocus();
  });

  it("lowers a row once: it stays, deselected, and select-all skips it", async () => {
    page();
    await screen.findByRole("button", { name: "deploy/window" });
    await userEvent.click(group("Misleading").getByRole("checkbox", { name: "Select deploy/window" }));
    await userEvent.click(group("Misleading").getByRole("button", { name: "Lower confidence" }));
    const dialog = await screen.findByRole("dialog", { name: "Lower the confidence of 1 memory?" });
    expect(dialog).toHaveTextContent("It stays in search and ranks lower. It stays on this list.");
    await userEvent.click(within(dialog).getByRole("button", { name: "Lower confidence" }));
    expect(await screen.findByText("Lowered the confidence of 1 memory.")).toBeInTheDocument();
    expect(applied[0]).toMatchObject({ action: "demote", demote: { confidence_factor: 0.5 }, reason: "Misleading" });

    const lowered = group("Misleading").getByRole("checkbox", { name: "Select deploy/window" });
    expect(lowered).not.toBeChecked();
    expect(lowered).toBeDisabled();
    expect(lowered).toHaveAccessibleDescription("Misled 3 times, used once · Confidence lowered");
    await userEvent.click(selectAll("Misleading"));
    expect(lowered).not.toBeChecked();
    expect(group("Misleading").getByRole("button", { name: "Expire 2 memories" })).toBeInTheDocument();
  });

  it("counts the rows that had changed, says why another was refused, and reads the group again", async () => {
    refusals = {
      "db/port": "PRECONDITION_FAILED: the memory was written since",
      "ci/runner": "LOCKED: the memory is locked",
    };
    page();
    await screen.findByRole("button", { name: "deploy/window" });
    await userEvent.click(selectAll("Misleading"));
    await userEvent.click(group("Misleading").getByRole("button", { name: "Expire 3 memories" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Expire" }));
    expect(
      await screen.findByText(
        "Expired 1 memory. You can restore it until 6 January from Memories > Recently deleted. 1 had changed and was left. 1 not changed: LOCKED: the memory is locked",
      ),
    ).toBeInTheDocument();
    await waitFor(() => expect(reads).toHaveLength(4));
    // The server lists an expired row for a moment more: it stays away.
    expect(rowNames("Misleading")).toEqual(["Select db/port", "Select ci/runner"]);
  });

  it("moves the focus to the first new row of the next page", async () => {
    report.misleading[""] = { rows: [memory("deploy/window")], total: 3, next_cursor: "c1" };
    report.misleading.c1 = { rows: [memory("db/port"), memory("ci/runner")], total: 3 };
    page();
    await screen.findByRole("button", { name: "deploy/window" });
    expect(group("Misleading").getByText("3 misleading")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "db/port" })).toHaveFocus());
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    // The rows are one tab stop: the arrows move and Space selects.
    await userEvent.keyboard("{ArrowDown} ");
    expect(group("Misleading").getByRole("checkbox", { name: "Select ci/runner" })).toBeChecked();
  });

  it("opens at a linked memory on a later page, then drops it from the address", async () => {
    report.misleading[""] = { rows: [memory("deploy/window")], total: 3, next_cursor: "c1" };
    const namesake = memory("db/port", { memory_id: "id-other", agent: "codex" });
    report.misleading.c1 = { rows: [namesake, memory("db/port")], total: 3 };
    window.history.replaceState(null, "", "/clean-up?key=db%2Fport&id=id-db%2Fport&namespace=team");
    page();
    const rows = await screen.findAllByRole("button", { name: "db/port" });
    await waitFor(() => expect(rows[1]).toHaveFocus());
    expect(rows[1].closest(".list-row")).toHaveAttribute("data-active");
    expect(rows[0].closest(".list-row")).not.toHaveAttribute("data-active");
    expect(window.location.search).toBe("?namespace=team");
  });

  it("says when a linked memory is no longer listed", async () => {
    window.history.replaceState(null, "", "/clean-up?key=old%2Fkey");
    page();
    expect(await screen.findByText("old/key is no longer on this list.")).toHaveAttribute("role", "status");
    expect(window.location.search).toBe("");
  });

  it("shows a viewer the rows with the actions unavailable", async () => {
    seed("viewer");
    page();
    await screen.findByRole("button", { name: "deploy/window" });
    expect(screen.queryByRole("checkbox")).toBeNull();
    for (const name of ["Expire memories", "Lower confidence"])
      expect(screen.getByRole("button", { name })).toHaveAccessibleDescription(
        "Needs writer on team. An admin of it can grant that.",
      );
  });

  it("gives the server's reason in place of Expire where memories are removed by age", async () => {
    const why = "This namespace removes memories by age.";
    report.misleading[""] = { ...report.misleading[""], may_expire: false, why_not: why };
    page();
    await screen.findByRole("button", { name: "deploy/window" });
    expect(group("Misleading").getByText(why)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Expire/ })).toBeNull();
    expect(group("Misleading").getByRole("button", { name: "Lower confidence" })).toBeInTheDocument();
  });

  it("says which group could not be read, and which has too few kept reads", async () => {
    report.unused[""] = { receipts_since: "2026-11-03" };
    report.not_served[""] = { degraded: ["memory.clean_up: not_served_unread"] };
    page();
    expect(
      await screen.findByText("This needs 90 days of kept reads. Loom has kept reads since 3 November."),
    ).toBeInTheDocument();
    expect(await group("Not served").findByRole("alert")).toHaveTextContent("Could not be read. Try again.");
    expect(screen.queryByText("None")).toBeNull();
    report.not_served[""] = {};
    await userEvent.click(group("Not served").getByRole("button", { name: "Retry" }));
    expect(await group("Not served").findByText("None")).toBeInTheDocument();
  });
});
