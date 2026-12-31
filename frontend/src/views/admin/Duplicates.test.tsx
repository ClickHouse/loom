import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast } from "../../components/Toast";
import { useStore } from "../../lib/state";
import { readPlace } from "../../lib/place";
import { errorLine } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";
import { SENSITIVE_READ_BY_KEY } from "../../lib/format";
import { unlabeledControls } from "../../test/axe";
import { DuplicatesPanel, keptAndCopies } from "./Duplicates";
import { mergeResultWords } from "./NearDuplicateMerges";

vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    listMemoryDuplicates: vi.fn(async () => ({
      clusters: [
        {
          canonical_id: "c1",
          canonical_key: "home_city",
          canonical_agent: "claude-code",
          dup_count: 1,
          duplicates: [{ memory_id: "d1", memory_key: "user_city", agent: "cursor" }],
        },
      ],
    })),
    listDocumentDuplicates: vi.fn(async () => ({
      doc_clusters: [
        {
          content_sha256: "h",
          doc_count: 2,
          docs: [
            { doc_id: "1", source_uri: "a.md", title: "Runbook", ingested_at: "" },
            { doc_id: "2", source_uri: "b.md", title: "", ingested_at: "" },
          ],
        },
      ],
    })),
    listMemoryAgents: vi.fn(async () => ["claude-code", "-"]),
    getMemoryById: vi.fn(async (_org: string, memoryId: string) => ({
      found: true,
      memory_id: memoryId,
      namespace: "team",
      memory_key: memoryId === "c1" ? "home_city" : "user_city",
      agent: memoryId === "c1" ? "claude-code" : "cursor",
      session_id: "previous",
      user_id: "one",
      value: memoryId === "c1" ? "Lives in Berlin" : "The user lives in Berlin, Germany",
      version: 1,
      pinned: false,
      created_at: null,
      sensitivity: "",
    })),
    resolveMemoryDuplicate: vi.fn(async (_scope, _group, _id, decision) => ({
      canonical_tombstoned: decision === "keep_duplicate",
      duplicate_tombstoned: decision === "keep_canonical",
    })),
    retireDocumentDuplicate: vi.fn(async () => ({})),
    collapseMemoryDuplicates: vi.fn(async (_id: unknown, dry: boolean) => ({
      mirror_stale: 2,
      restamped: dry ? 0 : 2,
      truncated: false,
    })),
    repairOrphanDuplicates: vi.fn(async () => ({ candidates: 0, reactivated: 0 })),
    consolidateMemories: vi.fn(),
    consolidateApply: vi.fn(),
  };
});
// The health answer: none, unless a case says so.
const health = vi.hoisted(() => ({
  read: vi.fn(async (): Promise<Record<string, unknown> | null> => null),
}));
vi.mock("../../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../lib/sharedReads")>()),
  sharedHealth: health.read,
}));
// Every key has 6 memories resting on it.
vi.mock("../../api/upstream", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/upstream")>()),
  countDependents: vi.fn(async () => 6),
}));

const scope = { org: "acme", namespace: "team" };
/** What a compared memory shows when the read does not place it in this namespace. */
const UNREADABLE = "Its text cannot be read here.";
/** Signed in as a writer on team, who reads what rests on a memory. */
const signInAsWriter = () =>
  useStore.setState({
    whoami: { authenticated: true, subject: "w@example.com", org: "acme", roles: ["USER"], namespaces: ["team"] },
    myNamespaces: [
      {
        namespace: "team",
        role: "writer",
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
  });

beforeEach(() => useStore.setState({ identity: { ...scope, agent: "loom-ui" } }));
afterEach(() => {
  cleanup();
  useStore.getState().inspect(null);
  vi.clearAllMocks();
  useStore.setState({ whoami: null, myNamespaces: null });
});

describe("DuplicatesPanel", () => {
  const datedGroup = {
    bulk_revision: "before",
    canonical_id: "c",
    canonical_agent: "bot",
    canonical_key: "original",
    canonical_created_at: "2026-01-01",
    dup_count: 2,
    duplicates: [
      { memory_id: "new", memory_key: "latest", agent: "bot", created_at: "2026-01-03" },
      { memory_id: "old", memory_key: "middle", agent: "bot", created_at: "2026-01-02" },
    ],
  };
  it("closes an old comparison when either version changes during a list refresh", async () => {
    const pair = (revision: string) => ({
      canonical_id: "c1",
      canonical_key: "home_city",
      canonical_agent: "claude-code",
      dup_count: 1,
      duplicates: [{ memory_id: "d1", memory_key: "user_city", agent: "cursor", pair_revision: revision }],
    });
    vi.mocked(api.listMemoryDuplicates)
      .mockResolvedValueOnce({ clusters: [pair("first"), datedGroup] })
      .mockResolvedValueOnce({ clusters: [pair("changed")] });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "user_city" }));
    expect(await screen.findByText("Lives in Berlin")).toBeVisible();
    expect(api.getMemoryById).toHaveBeenCalledTimes(2);
    await userEvent.click(screen.getByRole("button", { name: "Keep both: latest" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "latest" })).toBeNull());
    const updated = screen.getByRole("button", { name: "user_city" });
    expect(updated).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Lives in Berlin")).toBeNull();
    await userEvent.click(updated);
    expect(await screen.findByText("Lives in Berlin")).toBeVisible();
    expect(api.getMemoryById).toHaveBeenCalledTimes(4);
  });

  it("shows a comparison without decisions while a revision is unavailable", async () => {
    const waiting = {
      ...datedGroup,
      bulk_revision: "",
      duplicates: datedGroup.duplicates.map((d) => ({ ...d, pair_revision: "" })),
    };
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({ clusters: [waiting] });
    render(<DuplicatesPanel />);
    expect(await screen.findByRole("button", { name: "latest" })).toBeVisible();
    expect(screen.getByText(/reload the queue before deciding/i)).toBeVisible();
    expect(screen.queryByRole("button", { name: /keep both:|actions for latest|review all duplicate/i })).toBeNull();
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
  });

  it.each([
    { ambiguous_ids: ["c"], duplicates: datedGroup.duplicates },
    { ambiguous_ids: [], duplicates: [datedGroup.duplicates[0], { ...datedGroup.duplicates[0], agent: "restored" }] },
    { ambiguous_ids: [], duplicates: [{ ...datedGroup.duplicates[0], memory_id: "c" }] },
  ])(
    "explains a shared memory ID and offers no decisions or comparison for it (%#)",
    async ({ ambiguous_ids, duplicates }) => {
      const group = { ...datedGroup, ambiguous_ids, duplicates, dup_count: duplicates.length };
      vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({ clusters: [group] });
      render(<DuplicatesPanel />);
      expect(await screen.findByText(/same memory ID/i)).toBeVisible();
      expect(screen.getByText(/check the writer, user and session/i)).toBeVisible();
      expect(screen.queryByText(/repair orphaned duplicates brings/i)).toBeNull();
      expect(
        screen.queryByRole("button", { name: /review all duplicate|keep both:|actions for latest|^latest/i }),
      ).toBeNull();
      expect(api.getMemoryById).not.toHaveBeenCalled();
      expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
    },
  );

  it("rechecks the list when an ID starts naming two records after comparison", async () => {
    const changed = { ...datedGroup, ambiguous_ids: ["new"], bulk_revision: "" };
    vi.mocked(api.listMemoryDuplicates)
      .mockResolvedValueOnce({ clusters: [datedGroup] })
      .mockResolvedValueOnce({ clusters: [changed] });
    vi.mocked(api.resolveMemoryDuplicate).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "DEDUP_AMBIGUOUS_ID" }),
    );
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Keep both: latest" }));
    expect(await screen.findByText(/same memory ID/i)).toBeVisible();
    expect(screen.getByText("ID new")).toBeVisible();
    expect(screen.getByRole("button", { name: "Open Memories" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Keep both: latest" })).toBeNull();
    expect(api.resolveMemoryDuplicate).toHaveBeenCalledTimes(1);
    expect(api.listMemoryDuplicates).toHaveBeenCalledTimes(2);
  });

  it("names every repeated key in the list by ID before a reviewer chooses a copy", async () => {
    const copies = datedGroup.duplicates.map((d, i) => ({
      ...d,
      memory_id: "key-" + i,
      memory_key: i ? "turn  time" : "turn time",
      agent: "ops",
    }));
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({ clusters: [{ ...datedGroup, duplicates: copies }] });
    render(<DuplicatesPanel />);
    for (const copy of copies) {
      const label = "turn time (ID " + copy.memory_id + ")";
      expect(await screen.findByRole("button", { name: label })).toBeVisible();
      expect(screen.getByRole("button", { name: "Keep both: " + label })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Actions for " + label })).toBeEnabled();
    }
    expect(api.getMemoryById).not.toHaveBeenCalled();
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
  });

  it("names every keep and delete in the preview when a duplicate repeats a key or has none", async () => {
    const same = {
      ...datedGroup,
      canonical_id: "id-1",
      canonical_agent: "",
      duplicates: [
        { ...datedGroup.duplicates[0], memory_id: "id-2", memory_key: "original", agent: "" },
        { ...datedGroup.duplicates[1], memory_id: "id-3", memory_key: "", agent: "" },
      ],
    };
    const other = { ...datedGroup, canonical_id: "id-4" };
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({ clusters: [same, other] });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Review all duplicate memories" }));
    const dialog = within(await screen.findByRole("dialog"));
    const items = () =>
      within(dialog.getByRole("list", { name: "Copies of original (ID id-1)" })).getAllByRole("listitem");
    expect(items()[0]).toHaveTextContent(/Keep original .*ID id-1.*Unnamed writer/);
    expect(items()[1]).toHaveTextContent(/Delete original .*ID id-2.*Unnamed writer/);
    expect(items()[2]).toHaveTextContent(/Delete ID id-3 .*Unnamed writer/);
    expect(dialog.getByRole("checkbox", { name: "Include group for original (ID id-4)" })).toBeChecked();
    await userEvent.click(dialog.getByRole("radio", { name: "Keep newest in each group" }));
    expect(items()[0]).toHaveTextContent(/Keep original .*ID id-2/);
    expect(items()[1]).toHaveTextContent(/Delete original .*ID id-1/);
    await userEvent.click(dialog.getByRole("checkbox", { name: "Include group for original (ID id-1)" }));
    expect(items()[0]).toHaveTextContent(/Skip original .*ID id-2/);
    await userEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
  });

  it("focuses the first new copy when showing the final groups removes the button", async () => {
    const clusters = Array.from({ length: 7 }, (_, i) => ({
      ...datedGroup,
      canonical_id: `c-${i}`,
      dup_count: 1,
      duplicates: [{ ...datedGroup.duplicates[0], memory_id: `d-${i}`, memory_key: `copy-${i}` }],
    }));
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({ clusters });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: /Show more groups/ }));
    expect(screen.getByRole("button", { name: "copy-5" })).toHaveFocus();
  });

  it("names the loaded groups at the limit and lists the exact keep and delete rows", async () => {
    const clusters = Array.from({ length: api.DUPLICATE_LIST_LIMIT }, (_, i) => ({
      ...datedGroup,
      canonical_id: `c${i}`,
      canonical_key: `original-${i}`,
      bulk_revision: i < 2 ? "unchanged" : "",
      duplicates: datedGroup.duplicates.map((d) => ({ ...d, memory_id: `${i}-${d.memory_id}` })),
    }));
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({ clusters });
    render(<DuplicatesPanel />);
    const button = await screen.findByRole("button", { name: `Review the ${clusters.length} largest groups` });
    expect(screen.getByText(/The Duplicates tab counts copies of memories across all groups/)).toHaveTextContent(
      `${clusters.length * 2} copies in ${clusters.length} loaded groups. The Duplicates tab counts copies of memories across all groups. Originals, documents and suggested merges are separate.`,
    );
    expect(screen.queryByRole("button", { name: "Review all duplicate memories" })).toBeNull();
    await userEvent.click(button);
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText(/2 groups selected/)).toHaveTextContent(
      "2 groups selected. Keep 2 memories and delete 4 copies.",
    );
    const first = within(dialog.getByRole("list", { name: "Copies of original-0" }));
    const rows = first.getAllByRole("listitem");
    expect(rows).toHaveLength(3);
    expect(rows[0]).toHaveTextContent(/^Keep original-0/);
    expect(rows[1]).toHaveTextContent(/^Delete latest/);
    expect(rows[2]).toHaveTextContent(/^Delete middle/);
    await userEvent.click(dialog.getByRole("checkbox", { name: "Include group for original-0" }));
    expect(dialog.getByText(/1 group selected/)).toHaveTextContent(
      "1 group selected. Keep 1 memory and delete 2 copies.",
    );
    expect(first.queryByText(/^Delete/)).toBeNull();
    expect(dialog.getByRole("button", { name: "Delete 2 copies" })).toBeEnabled();
    await userEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
  });

  it("deletes only the checked groups in a multi-group preview", async () => {
    const other = {
      ...datedGroup,
      canonical_id: "other",
      canonical_key: "second",
      duplicates: datedGroup.duplicates.map((d) => ({ ...d, memory_id: `other-${d.memory_id}` })),
    };
    const clusters = [datedGroup, other];
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({ clusters }).mockResolvedValueOnce({ clusters });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Review all duplicate memories" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Include group for second" }));
    await userEvent.click(screen.getByRole("button", { name: "Delete 2 copies" }));
    await waitFor(() => expect(api.resolveMemoryDuplicate).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.resolveMemoryDuplicate).mock.calls.map(([, group]) => group.canonical_id)).toEqual(["c", "c"]);
  });

  it("deletes the older copies before replacing a group’s original with its newest memory", async () => {
    vi.mocked(api.listMemoryDuplicates)
      .mockResolvedValueOnce({ clusters: [datedGroup] })
      .mockResolvedValueOnce({ clusters: [{ ...datedGroup, duplicates: [...datedGroup.duplicates].reverse() }] });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Review all duplicate memories" }));
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("radio", { name: "Keep newest in each group" }));
    expect(await screen.findByText("Keep latest")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Delete 2 copies" }));
    await waitFor(() => expect(api.resolveMemoryDuplicate).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.resolveMemoryDuplicate).mock.calls.map(([, , id, decision]) => [id, decision])).toEqual([
      ["old", "keep_canonical"],
      ["new", "keep_duplicate"],
    ]);
  });

  it("shows the first write times when copies arrive seconds apart", async () => {
    const group = {
      ...datedGroup,
      canonical_created_at: "2026-01-01 10:45:01",
      duplicates: [
        { ...datedGroup.duplicates[0], created_at: "2026-01-01 10:45:03.500" },
        { ...datedGroup.duplicates[1], created_at: "2026-01-01 10:45:03" },
      ],
    };
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({ clusters: [group] });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Review all duplicate memories" }));
    await userEvent.click(screen.getByRole("radio", { name: "Keep newest in each group" }));
    expect(screen.getByText("Keep latest")).toBeVisible();
    expect(screen.getByText("2026-01-01 10:45:03.500 UTC")).toBeVisible();
    expect(screen.getByText("2026-01-01 10:45:03 UTC")).toBeVisible();
    expect(screen.getByText("2026-01-01 10:45:01 UTC")).toBeVisible();
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
  });

  // Fails if an original the server kept, for it changed meanwhile, counts as a deleted copy.
  it("counts an original that changed meanwhile apart from the deleted copies", async () => {
    vi.mocked(api.listMemoryDuplicates)
      .mockResolvedValueOnce({ clusters: [datedGroup] })
      .mockResolvedValueOnce({ clusters: [datedGroup] });
    vi.mocked(api.resolveMemoryDuplicate)
      .mockResolvedValueOnce({ canonical_tombstoned: false, duplicate_tombstoned: true })
      .mockResolvedValueOnce({ canonical_tombstoned: false, duplicate_tombstoned: false });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Review all duplicate memories" }));
    await userEvent.click(screen.getByRole("radio", { name: "Keep newest in each group" }));
    await userEvent.click(screen.getByRole("button", { name: "Delete 2 copies" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("1 copy deleted · 1 changed or gone meanwhile", "error"));
  });

  it("stops before deleting the original when a sibling cannot be removed", async () => {
    vi.mocked(api.listMemoryDuplicates)
      .mockResolvedValueOnce({ clusters: [datedGroup] })
      .mockResolvedValueOnce({ clusters: [{ ...datedGroup, duplicates: [...datedGroup.duplicates].reverse() }] });
    vi.mocked(api.resolveMemoryDuplicate).mockRejectedValueOnce(new Error("changed"));
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Review all duplicate memories" }));
    await userEvent.click(screen.getByRole("radio", { name: "Keep newest in each group" }));
    await userEvent.click(screen.getByRole("button", { name: "Delete 2 copies" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(expect.stringContaining("1 group left for review"), "error"),
    );
    expect(api.resolveMemoryDuplicate).toHaveBeenCalledTimes(1);
  });

  it.each([{ dup_count: 3 }, { bulk_revision: "edited" }, { bulk_revision: "" }])(
    "skips a group that changed during review (%o)",
    async (change) => {
      vi.mocked(api.listMemoryDuplicates)
        .mockResolvedValueOnce({ clusters: [datedGroup] })
        .mockResolvedValueOnce({ clusters: [{ ...datedGroup, ...change }] });
      render(<DuplicatesPanel />);
      await userEvent.click(await screen.findByRole("button", { name: "Review all duplicate memories" }));
      await userEvent.click(screen.getByRole("button", { name: "Delete 2 copies" }));
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(expect.stringContaining("1 group left for review"), "error"),
      );
      expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
    },
  );

  it("keeps the original by default and excludes tied groups from newest", async () => {
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({
      clusters: [{ ...datedGroup, canonical_created_at: "2026-01-03" }],
    });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Review all duplicate memories" }));
    expect(screen.getByRole("radio", { name: "Keep the original in each group" })).toBeChecked();
    expect(screen.getByText(/Check which copy to keep/)).toBeVisible();
    expect(screen.getByText("Keep original")).toBeVisible();
    await userEvent.click(screen.getByRole("radio", { name: "Keep newest in each group" }));
    expect(screen.getByText("Several memories share the latest write time.")).toBeVisible();
    expect(screen.getByText(/no clear newest memory/)).toHaveTextContent("Keep the original in each group");
    expect(screen.queryByText("Select at least one group.")).toBeNull();
    expect(screen.getByText("original", { selector: "strong" })).toBeVisible();
    expect(screen.getByRole("button", { name: "No copies selected" })).toBeDisabled();
    expect(screen.queryByRole("checkbox", { name: "Include group for original" })).toBeNull();
    await userEvent.click(screen.getByRole("radio", { name: "Keep the original in each group" }));
    expect(screen.getByText("Keep original")).toBeVisible();
    expect(screen.getByRole("button", { name: "Delete 2 copies" })).toBeEnabled();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
  });

  it("names groups skipped for a missing date and applies only the dated selection", async () => {
    const undated = {
      ...datedGroup,
      canonical_id: "u",
      canonical_key: "undated",
      canonical_created_at: "",
      duplicates: datedGroup.duplicates.map((d) => ({ ...d, memory_id: `u-${d.memory_id}` })),
    };
    const clusters = [undated, datedGroup];
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({ clusters }).mockResolvedValueOnce({ clusters });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Review all duplicate memories" }));
    await userEvent.click(screen.getByRole("radio", { name: "Keep newest in each group" }));
    expect(screen.getByText("undated", { selector: "strong" })).toBeVisible();
    expect(screen.getByText("At least one memory has no usable write time.")).toBeVisible();
    expect(screen.getByText("Keep latest (ID new)")).toBeVisible();
    expect(screen.queryByRole("checkbox", { name: "Include group for undated" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Delete 2 copies" }));
    await waitFor(() => expect(api.resolveMemoryDuplicate).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.resolveMemoryDuplicate).mock.calls.map(([, group]) => group.canonical_id)).toEqual(["c", "c"]);
  });

  it("opens either duplicate document by its own address without retiring a copy", async () => {
    const openDocument = useStore.getState().openDocument;
    const open = vi.fn();
    useStore.setState({ openDocument: open });
    try {
      render(<DuplicatesPanel />);
      await userEvent.click(await screen.findByRole("button", { name: "Open document Runbook (a.md)" }));
      expect(screen.getByText(/Loom ignores differences in spacing/)).toHaveTextContent("check the formatting");
      await userEvent.click(screen.getByRole("button", { name: "Open document b.md" }));
      expect(open.mock.calls).toEqual([["a.md"], ["b.md"]]);
      expect(api.retireDocumentDuplicate).not.toHaveBeenCalled();
    } finally {
      useStore.setState({ openDocument });
    }
  });

  it("does not report an empty memory list while refreshing after a document decision", async () => {
    let finish: (value: { clusters: never[] }) => void = () => {};
    vi.mocked(api.listMemoryDuplicates)
      .mockResolvedValueOnce({ clusters: [] })
      .mockImplementationOnce(() => new Promise((resolve) => (finish = resolve)));
    render(<DuplicatesPanel />);
    const empty = "No duplicate memory groups to review.";
    expect(await screen.findByText(empty)).toBeVisible();
    await userEvent.click(await screen.findByRole("button", { name: "Retire copy: b.md" }));
    await waitFor(() => expect(screen.queryByText(empty)).toBeNull());
    finish({ clusters: [] });
    expect(await screen.findByText(empty)).toBeVisible();
  });

  it("keeps documents available while duplicate memories catch up and retries the memory list", async () => {
    vi.mocked(api.listMemoryDuplicates).mockRejectedValueOnce(
      new ApiError({
        status: 503,
        code: "PROJECTION_BEHIND",
        message: "Earlier writes are still being published. Try again shortly.",
      }),
    );
    render(<DuplicatesPanel />);
    expect(await screen.findByText(/Earlier writes are still being published/)).toBeVisible();
    expect(screen.queryByText("No duplicate memory groups to review.")).toBeNull();
    expect(await screen.findByText("Runbook")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: /Retry/ }));
    expect(await screen.findByRole("button", { name: "user_city" })).toBeVisible();
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
  });

  it("lets an overdue duplicate read time out even while the tab is open", async () => {
    const deadline = new AbortController();
    const timeout = vi.spyOn(api, "boundedSignal").mockReturnValue(deadline.signal);
    try {
      vi.mocked(api.listMemoryDuplicates).mockImplementationOnce(
        (_scope, opts) =>
          new Promise((_resolve, reject) => {
            opts?.signal?.addEventListener("abort", () => reject(new Error("Read timed out")));
          }),
      );
      render(<DuplicatesPanel />);
      await waitFor(() => expect(api.listMemoryDuplicates).toHaveBeenCalled());
      act(() => deadline.abort());
      await userEvent.click(await screen.findByRole("button", { name: /Retry/ }));
      expect(await screen.findByRole("button", { name: "user_city" })).toBeVisible();
    } finally {
      timeout.mockRestore();
    }
  });

  it.each([true, false])("explains excluded groups when one ID is shared (eligible %s)", async (eligible) => {
    const blocked = {
      ...datedGroup,
      canonical_id: "restored",
      ambiguous_ids: ["restored"],
      bulk_revision: "",
      canonical_key: "restored key",
      duplicates: [{ ...datedGroup.duplicates[0], memory_id: "copy", memory_key: "other" }],
      dup_count: 1,
    };
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({
      clusters: [blocked, eligible ? datedGroup : { ...datedGroup, bulk_revision: "" }],
    });
    render(<DuplicatesPanel />);
    expect(await screen.findByText(/same memory ID/i)).toBeVisible();
    if (eligible) {
      await userEvent.click(screen.getByRole("button", { name: "Review all duplicate memories" }));
      expect(screen.getByText(/1 group excluded from bulk cleanup/i)).toBeVisible();
    } else {
      expect(screen.getByText(/no group is ready for bulk cleanup/i)).toBeVisible();
    }
    expect(screen.queryByText(/left for individual review|these groups need individual review/i)).toBeNull();
  });

  it("leaves protected and incomplete groups out of bulk review", async () => {
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({
      clusters: [
        { ...datedGroup, bulk_revision: "" },
        { ...datedGroup, canonical_id: "other", dup_count: 9 },
      ],
    });
    render(<DuplicatesPanel />);
    expect(await screen.findByText("original (ID c)")).toBeVisible();
    expect(screen.getByText("original (ID other)")).toBeVisible();
    expect(screen.getByText(/11 copies in 2 loaded groups/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Review all duplicate memories" })).toBeNull();
  });

  it("settles a memory pair with the canonical named again", async () => {
    render(<DuplicatesPanel />);
    expect(await screen.findByText(/1 copy in 1 loaded group\./)).toBeVisible();
    await userEvent.click(await screen.findByRole("button", { name: "Keep both: user_city" }));
    await waitFor(() =>
      expect(api.resolveMemoryDuplicate).toHaveBeenCalledWith(
        scope,
        expect.objectContaining({ canonical_key: "home_city" }),
        "d1",
        "keep_both",
      ),
    );
  });

  // Fails if a pair shows only its keys, reads the texts before a person asks for them, or
  // reads them by anything but each row's id with a high row's value left out. The key is
  // the disclosure: the row keeps one inline action beside its menu.
  it("shows the text of both memories of a pair when the comparison opens", async () => {
    const { container } = render(<DuplicatesPanel />);
    const compare = await screen.findByRole("button", { name: "user_city" });
    expect(compare).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Lives in Berlin")).toBeNull();
    expect(api.getMemoryById).not.toHaveBeenCalled();

    await userEvent.click(compare);
    expect(compare).toHaveAttribute("aria-expanded", "true");
    const texts = document.getElementById(compare.getAttribute("aria-controls") ?? "") as HTMLElement;
    expect(await within(texts).findByText("Lives in Berlin")).toBeVisible();
    expect(await within(texts).findByText("The user lives in Berlin, Germany")).toBeVisible();
    expect(within(texts).getByText("Original")).toBeInTheDocument();
    expect(within(texts).getByText("Duplicate")).toBeInTheDocument();
    expect(within(texts).getByText("Writer claude-code")).toBeVisible();
    expect(within(texts).getByText("ID c1")).toBeVisible();
    expect(within(texts).getByText("Writer cursor")).toBeVisible();
    expect(within(texts).getByText("ID d1")).toBeVisible();
    expect(vi.mocked(api.getMemoryById).mock.calls.map(([org, id, opts]) => [org, id, opts?.omit_high_value])).toEqual([
      ["acme", "c1", true],
      ["acme", "d1", true],
    ]);
    expect(unlabeledControls(container)).toEqual([]);
    const row = compare.closest("li") as HTMLElement;
    expect(
      within(row)
        .getAllByRole("button")
        .map((b) => b.getAttribute("aria-label") ?? b.textContent),
    ).toEqual([
      "user_city",
      "Keep both: user_city",
      "Actions for user_city",
      "Open memory home_city",
      "Open memory user_city",
    ]);
    await userEvent.click(within(texts).getByRole("button", { name: "Open memory user_city" }));
    await waitFor(() =>
      expect(useStore.getState().inspectedScope).toEqual({
        memoryId: "d1",
        namespace: "team",
        exact: true,
        listedOriginal: { memoryId: "c1", memoryKey: "home_city", agent: "claude-code" },
      }),
    );
    const inspectedScope = useStore.getState().inspectedScope;
    expect(readPlace({ loomPlace: { inspectedScope } })?.inspectedScope).toEqual(inspectedScope);
    expect(useStore.getState().inspectedAgent).toBe("cursor");
    expect(useStore.getState().inspectedOwner).toEqual({ user_id: "one", session_id: "previous" });
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();

    await userEvent.click(compare);
    expect(compare).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Lives in Berlin")).toBeNull();
  });

  const restored = (original: boolean, agent: string) => ({
    found: true,
    namespace: "team",
    memory_id: original ? "c1" : "d1",
    memory_key: original ? "home_city" : "user_city",
    agent,
    user_id: "one",
    session_id: "previous",
    value: "A different writer's text",
    version: 1,
    pinned: false,
    created_at: null,
  });

  it.each(["claude-code", ""])(
    "withholds both texts after a restore changes the listed writers, original writer %j",
    async (agent) => {
      vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({
        clusters: [
          {
            canonical_id: "c1",
            canonical_key: "home_city",
            canonical_agent: agent,
            dup_count: 1,
            duplicates: [{ memory_id: "d1", memory_key: "user_city", agent: "cursor" }],
          },
        ],
      });
      vi.mocked(api.getMemoryById)
        .mockResolvedValueOnce(restored(true, "other"))
        .mockResolvedValueOnce(restored(false, ""));
      render(<DuplicatesPanel />);
      await userEvent.click(await screen.findByRole("button", { name: "user_city" }));
      await waitFor(() => expect(screen.getAllByText(UNREADABLE)).toHaveLength(2));
      expect(screen.queryByText("A different writer's text")).toBeNull();
    },
  );

  it.each([true, false])("checks the listed writer again on Open after a restore, original %s", async (original) => {
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "user_city" }));
    await screen.findByText("Lives in Berlin");
    await screen.findByText("The user lives in Berlin, Germany");
    vi.mocked(api.getMemoryById).mockResolvedValueOnce(restored(original, "other"));
    await userEvent.click(
      screen.getByRole("button", { name: original ? "Open memory home_city" : "Open memory user_city" }),
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.stringMatching(/writer.*changed/i), "error"));
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
  });

  // Fails if a sensitive row's text is shown, if an id that reads nothing is said to be
  // deleted (the read also answers nothing for an id two namespaces hold), or if a row of
  // another namespace is shown as this pair's.
  it("keeps a sensitive row's text hidden and shows no text the read does not place here", async () => {
    vi.mocked(api.getMemoryById)
      .mockResolvedValueOnce({
        found: true,
        memory_id: "c1",
        namespace: "team",
        memory_key: "home_city",
        agent: "claude-code",
        value: null,
        version: 1,
        pinned: false,
        created_at: null,
        sensitivity: "high",
      })
      .mockResolvedValueOnce({
        found: false,
        memory_id: "d1",
        namespace: "",
        memory_key: "",
        value: null,
        version: null,
        pinned: false,
        created_at: null,
      });
    render(<DuplicatesPanel />);
    const compare = await screen.findByRole("button", { name: "user_city" });
    await userEvent.click(compare);
    expect(await screen.findByText(SENSITIVE_READ_BY_KEY)).toBeVisible();
    expect(await screen.findByText(UNREADABLE)).toBeVisible();

    const elsewhere = (memoryId: string) => ({
      found: true,
      memory_id: memoryId,
      namespace: "other-team",
      memory_key: "home_city",
      value: "Lives in Paris",
      version: 1,
      pinned: false,
      created_at: null,
    });
    vi.mocked(api.getMemoryById).mockResolvedValueOnce(elsewhere("c1")).mockResolvedValueOnce(elsewhere("d1"));
    await userEvent.click(compare);
    await userEvent.click(compare);
    await waitFor(() => expect(screen.getAllByText(UNREADABLE)).toHaveLength(2));
    expect(screen.queryByText("Lives in Paris")).toBeNull();
  });

  // Fails if a pending read shows no loading state, a failed read hides why or offers no
  // Retry, or Retry does not read again.
  it("says a text is being read, and why a read failed, with a Retry that reads again", async () => {
    const away = new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store is away" });
    let fail: () => void = () => {};
    // The canonical's first read waits, then fails; the duplicate's and the retry answer.
    vi.mocked(api.getMemoryById).mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          fail = () => reject(away);
        }),
    );
    render(<DuplicatesPanel />);
    const key = await screen.findByRole("button", { name: "user_city" });
    await userEvent.click(key);
    expect(await screen.findByText("Reading home_city")).toBeVisible();
    expect(await screen.findByText("The user lives in Berlin, Germany")).toBeVisible();
    await act(async () => fail());
    const failure = await screen.findByText(/^Couldn't read its text: /);
    expect(failure).toHaveTextContent(`Couldn't read its text: ${errorLine(away, { read: true })}`);
    expect(failure).toHaveAttribute("role", "alert");
    expect(screen.queryByText("Reading home_city")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry reading home_city" }));
    // Retry leaves with the failure: the focus waits on the row's key, not on the page.
    expect(key).toHaveFocus();
    expect(await screen.findByText("Lives in Berlin")).toBeVisible();
    expect(screen.queryByText(/^Couldn't read its text: /)).toBeNull();
    expect(vi.mocked(api.getMemoryById).mock.calls.map(([, id]) => id)).toEqual(["c1", "d1", "c1"]);
  });

  // Fails if either delete of a pair sends anything before a confirmation, or the confirm's
  // title or message changes: the message promises a restore from Recently deleted.
  it("deletes a memory of the pair only after a confirmation that names it", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Actions for user_city" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete original…" }));
    const restorable = "Restore the deleted memory within 14 days from Memories → Recently deleted.";
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Delete the original?",
      message: "Delete home_city (claude-code, ID c1). Keep user_city (cursor, ID d1). " + restorable,
      confirmLabel: "Delete",
      danger: true,
    });
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Actions for user_city" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete this copy…" }));
    expect(confirmAction).toHaveBeenLastCalledWith({
      title: "Delete this copy?",
      message: "Delete user_city (cursor, ID d1). Keep home_city (claude-code, ID c1). " + restorable,
      confirmLabel: "Delete",
      danger: true,
    });
    await waitFor(() =>
      expect(api.resolveMemoryDuplicate).toHaveBeenCalledWith(scope, expect.anything(), "d1", "keep_canonical"),
    );
  });

  it("names both IDs before deleting a duplicate with the same key and writer", async () => {
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({
      clusters: [
        {
          canonical_id: "first-id",
          canonical_key: "city",
          canonical_agent: "desk",
          dup_count: 1,
          duplicates: [{ memory_id: "second-id", memory_key: "city", agent: "desk" }],
        },
      ],
    });
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "city (ID second-id)" }));
    expect(screen.getAllByText("Writer desk")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Open memory city · first-id" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Open memory city · second-id" })).toBeVisible();
    await userEvent.click(await screen.findByRole("button", { name: "Actions for city (ID second-id)" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete this copy…" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message: expect.stringContaining("Delete city (desk, ID second-id). Keep city (desk, ID first-id)."),
      }),
    );
    expect(api.resolveMemoryDuplicate).not.toHaveBeenCalled();
  });

  // Fails if the page says a memory was deleted that the server kept.
  it("says so when the original it was to delete changed meanwhile and stays", async () => {
    vi.mocked(api.resolveMemoryDuplicate).mockResolvedValueOnce({
      canonical_tombstoned: false,
      duplicate_tombstoned: false,
    });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Actions for user_city" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete original…" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("home_city changed or was deleted meanwhile; this did not delete it", "error"),
    );
    expect(toast).not.toHaveBeenCalledWith("Resolved", "ok");
  });

  it("the delete confirm says how many memories rest on the memory it deletes", async () => {
    signInAsWriter();
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Actions for user_city" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete original…" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Delete the original?",
        message: expect.stringContaining("6 memories rest on this and will be flagged."),
      }),
    );
  });

  it("retires a document copy in favour of the first, after a confirmation", async () => {
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Retire copy: b.md" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Retire b.md?" }));
    await waitFor(() => expect(api.retireDocumentDuplicate).toHaveBeenCalledWith(scope, "a.md", "b.md"));
  });

  it("marks the stale search rows of duplicates only after a dry run and a confirmation", async () => {
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Hide duplicates from search" }));
    await waitFor(() => expect(api.collapseMemoryDuplicates).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.collapseMemoryDuplicates).mock.calls.map((c) => c[1])).toEqual([true, false]);
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: expect.stringContaining("Mark 2 search rows") }),
    );
    expect(toast).toHaveBeenCalledWith("Marked 2 search rows.", "ok");
  });

  it("asks nothing when search already skips the pairs, and says a cut read covers only the first pairs", async () => {
    vi.mocked(api.collapseMemoryDuplicates).mockResolvedValueOnce({
      mirror_stale: 0,
      restamped: 0,
      truncated: false,
    });
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Hide duplicates from search" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Search already skips every duplicate.", "info"));
    expect(confirmAction).not.toHaveBeenCalled();

    vi.mocked(api.collapseMemoryDuplicates).mockResolvedValueOnce({ mirror_stale: 0, restamped: 0, truncated: true });
    await userEvent.click(screen.getByRole("button", { name: "Hide duplicates from search" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("No search row needs marking among the first 5,000 duplicate pairs.", "info"),
    );

    vi.mocked(api.collapseMemoryDuplicates)
      .mockResolvedValueOnce({ mirror_stale: 1, restamped: 0, truncated: true })
      .mockResolvedValueOnce({ mirror_stale: 1, restamped: 1, truncated: true });
    await userEvent.click(screen.getByRole("button", { name: "Hide duplicates from search" }));
    await waitFor(() =>
      expect(confirmAction).toHaveBeenCalledWith(
        expect.objectContaining({ title: expect.stringContaining("among the first 5,000 duplicate pairs") }),
      ),
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Marked 1 search row.", "ok"));
  });

  it.each(["", "🌿".repeat(257)])(
    "shows a live original by ID when its key cannot confirm a decision",
    async (canonical_key) => {
      vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({
        clusters: [{ ...datedGroup, canonical_id: "record-7", canonical_agent: "", canonical_key, bulk_revision: "" }],
      });
      render(<DuplicatesPanel />);
      const key = await screen.findByRole("button", { name: "latest" });
      expect(screen.getByText(/Compare only/)).toHaveTextContent(/1 to 256 characters/);
      expect(screen.queryByText(/deleted memory/)).toBeNull();
      expect(screen.queryByRole("button", { name: /^Keep both: latest/ })).toBeNull();
      expect(screen.queryByRole("button", { name: "Actions for latest" })).toBeNull();
      await userEvent.click(key);
      const label = canonical_key || "record-7";
      expect(screen.getByRole("button", { name: "Open memory " + label })).toBeVisible();
      expect(api.getMemoryById).toHaveBeenCalledWith(
        scope.org,
        "record-7",
        expect.objectContaining({ omit_high_value: true }),
      );
    },
  );
  it("keeps the actions for 256 characters and labels a copy with no key by ID", async () => {
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({
      clusters: [
        {
          ...datedGroup,
          canonical_key: "🌿".repeat(256),
          duplicates: [{ memory_id: "blank-3", memory_key: "", agent: "" }],
          dup_count: 1,
        },
      ],
    });
    render(<DuplicatesPanel />);
    expect(await screen.findByRole("button", { name: "ID blank-3" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Keep both: ID blank-3" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Actions for ID blank-3" })).toBeEnabled();
  });

  it.each(["gone", ""])("offers a comparison only for an available canonical (%s)", async (canonical_id) => {
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({
      clusters: [
        {
          canonical_id,
          canonical_key: "",
          canonical_agent: "",
          dup_count: 1,
          duplicates: [{ memory_id: "o1", memory_key: "old_city", agent: "a" }],
        },
      ],
    });
    render(<DuplicatesPanel />);
    expect(await screen.findByText(/1 duplicate of an? (deleted|unavailable) memory/)).toBeVisible();
    expect(screen.queryByText(/Open a copy/)).toBeNull();
  });

  it("offers no decision on a cluster whose canonical is gone, and warns of the siblings a keep orphans", async () => {
    vi.mocked(api.listMemoryDuplicates).mockResolvedValueOnce({
      clusters: [
        {
          canonical_id: "gone",
          canonical_key: "",
          canonical_agent: "",
          dup_count: 1,
          duplicates: [{ memory_id: "o1", memory_key: "old_city", agent: "a" }],
        },
        {
          canonical_id: "c2",
          canonical_key: "home",
          canonical_agent: "a",
          dup_count: 2,
          duplicates: [
            { memory_id: "x1", memory_key: "home_1", agent: "a" },
            { memory_id: "x2", memory_key: "home_2", agent: "a" },
          ],
        },
      ],
    });
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<DuplicatesPanel />);
    expect(await screen.findByText(/1 duplicate of a deleted memory/)).toBeInTheDocument();
    expect(screen.getByText(/Open a copy/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Keep both: old_city" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Actions for home_1" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete original…" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ message: expect.stringContaining("The other copy loses its link to the original") }),
    );
  });

  it("keeps the oldest document and lists each other address once", () => {
    const d = (doc_id: string, source_uri: string, ingested_at: string) => ({
      doc_id,
      source_uri,
      title: "",
      ingested_at,
    });
    const { keep, copies } = keptAndCopies([
      d("3", "c.md", "2026-03"),
      d("1", "a.md", "2026-01"),
      d("2", "a.md", "2026-02"),
      d("4", "c.md", "2026-04"),
    ]);
    expect(keep.doc_id).toBe("1");
    expect(copies.map((c) => c.doc_id)).toEqual(["3"]);
  });

  it("says when the agents could not be read", async () => {
    vi.mocked(api.listMemoryAgents).mockRejectedValueOnce(new Error("boom"));
    render(<DuplicatesPanel />);
    expect(await screen.findByText("Couldn't load the agents")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getByLabelText("Agent")).toBeEnabled());
    expect(api.listMemoryAgents).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("Couldn't load the agents")).toBeNull();
  });

  it("distinguishes an overdue agent list from an empty one and keeps the user on retry", async () => {
    const deadline = new AbortController();
    const timeout = vi.spyOn(api, "boundedSignal").mockReturnValueOnce(deadline.signal);
    try {
      vi.mocked(api.listMemoryAgents)
        .mockImplementationOnce(
          (_scope, opts) =>
            new Promise((_resolve, reject) => {
              opts?.signal?.addEventListener("abort", () => reject(new Error("Read timed out")));
            }),
        )
        .mockResolvedValueOnce(["-"]);
      render(<DuplicatesPanel view="merges" />);
      expect(await screen.findByText("Loading agents…")).toBeVisible();
      expect(screen.queryByText("No named agents found")).toBeNull();
      expect(screen.getByLabelText("Agent")).toBeDisabled();
      await userEvent.type(screen.getByLabelText("User"), "u-42");
      act(() => deadline.abort());
      await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
      expect(await screen.findByText("No named agents found")).toBeVisible();
      expect(screen.getByText(/A merge needs memories from a named agent/)).toBeVisible();
      expect(screen.getByLabelText("User")).toHaveValue("u-42");
      expect(screen.getByRole("button", { name: "Preview merges" })).toBeDisabled();
      expect(api.listMemoryAgents).toHaveBeenCalledTimes(2);
      expect(api.consolidateMemories).not.toHaveBeenCalled();
    } finally {
      timeout.mockRestore();
    }
  });

  it("holds a decided pair's buttons until the list is read again", async () => {
    render(<DuplicatesPanel />);
    const keep = await screen.findByRole("button", { name: "Keep both: user_city" });
    let answer: (v: { clusters: never[] }) => void = () => {};
    vi.mocked(api.listMemoryDuplicates).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    await userEvent.click(keep);
    await waitFor(() => expect(api.resolveMemoryDuplicate).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: "Keep both: user_city" })).toBeDisabled();
    answer({ clusters: [] });
    expect(await screen.findByText("No duplicate memory groups to review.")).toBeInTheDocument();
  });

  it("shows the memory pairs when the document read fails", async () => {
    vi.mocked(api.listDocumentDuplicates).mockRejectedValueOnce(new Error("boom"));
    render(<DuplicatesPanel />);
    expect(await screen.findByRole("button", { name: "Keep both: user_city" })).toBeInTheDocument();
    expect(await screen.findByText("Couldn't load duplicate documents")).toBeInTheDocument();
  });

  it("asks nothing when the dry run finds nothing to repair", async () => {
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Repair orphaned duplicates" }));
    await waitFor(() => expect(api.repairOrphanDuplicates).toHaveBeenCalledTimes(1));
    expect(confirmAction).not.toHaveBeenCalled();
  });
});

const hash = (i: number) => i.toString(16).padStart(64, "0");

/** Cluster `i` of a preview: `city/<i>/a` and `city/<i>/b`, the second cut by the server. */
function cluster(i: number): api.ConsolidationCluster {
  return {
    cluster_hash: hash(i),
    canonical_key: `city/${i}`,
    canonical_value: `Lives in city ${i}.`,
    merged_keys: [`city/${i}/a`, `city/${i}/b`],
    cluster_size: 2,
    members: [
      {
        memory_key: `city/${i}/a`,
        memory_id: `id-${i}-a`,
        content_sha256: "a".repeat(64),
        value: `home is city ${i}`,
        value_truncated: false,
      },
      {
        memory_key: `city/${i}/b`,
        memory_id: `id-${i}-b`,
        content_sha256: "b".repeat(64),
        value: `moved to city ${i} in`,
        value_truncated: true,
      },
    ],
  };
}

function previewOf(count: number, counts: Partial<api.ConsolidationPreview> = {}): api.ConsolidationPreview {
  return {
    consolidated: Array.from({ length: count }, (_, i) => cluster(i + 1)),
    examined: 40,
    clusters_found: count,
    clusters_failed: 0,
    clusters_refused_lossy: 0,
    ...counts,
  };
}

function answerOf(c: api.ConsolidationCluster, status = "applied", reason = ""): api.ConsolidationApplyResult {
  const done = status === "applied" || status === "already_applied";
  return {
    cluster_hash: c.cluster_hash ?? "",
    status,
    reason,
    canonical_key: done ? c.canonical_key : "",
    retired_keys: status === "applied" ? c.merged_keys : [],
  };
}

const notReached = (c: api.ConsolidationCluster) => answerOf(c, "skipped", "not_reached");

/** The hashes of each `memory.consolidate_apply` sent, in order. */
const sent = () =>
  vi.mocked(api.consolidateApply).mock.calls.map(([, , clusters]) => clusters.map((c) => c.cluster_hash));

/** Picks the agent `claude-code` in the merge section. */
async function pickAgent() {
  await userEvent.click(screen.getByLabelText("Agent"));
  // Click UI's Select items carry no option role.
  const item = await waitFor(() => {
    const el = document.querySelector<HTMLElement>('[cui-select-item][data-value="claude-code"]');
    expect(el).not.toBeNull();
    return el as HTMLElement;
  });
  expect(document.querySelector('[cui-select-item][data-value="-"]')).toBeNull();
  await userEvent.click(item);
}

/** The tab with `preview` on screen for the agent `claude-code` and, when `user` is typed, that user. */
async function previewed(preview: api.ConsolidationPreview, user = "") {
  vi.mocked(api.consolidateMemories).mockResolvedValue(preview);
  render(<DuplicatesPanel />);
  const button = await screen.findByRole("button", { name: "Preview merges" });
  expect(button).toBeDisabled();
  await pickAgent();
  if (user) await userEvent.type(screen.getByLabelText("User"), user);
  await userEvent.click(button);
  await waitFor(() =>
    expect(api.consolidateMemories).toHaveBeenCalledWith(
      scope,
      "claude-code",
      user.trim(),
      expect.objectContaining({ signal: expect.anything() }),
    ),
  );
}

/** The note under the agent and the user, for a preview of no user's memories or of `user`'s. */
const note = (whose: string) =>
  `The preview checks up to 200 of this agent’s newest memories that belong to ${whose}. It skips memories from the last hour, open conflicts and memories kept with Allow both. Each group uses one model call. Nothing is saved.`;

/** Why a preview is unavailable while the server runs no LLM job. */
const NO_PREVIEW = "A preview needs the server's LLM, and LOOM_LLM_PROVIDER=none runs no server-side LLM job.";

const box = (key: string) => screen.findByRole("checkbox", { name: `Merge into ${key}` });
const mergeButton = (n: number) => screen.findByRole("button", { name: `Merge selected (${n})` });

describe("Near-duplicates to merge", () => {
  beforeEach(() => {
    vi.mocked(confirmAction).mockReset().mockResolvedValue(true);
    vi.mocked(api.consolidateMemories).mockReset();
    vi.mocked(api.consolidateApply)
      .mockReset()
      .mockImplementation(async (_scope, _agent, clusters) => ({ clusters: clusters.map((c) => answerOf(c)) }));
  });

  it("offers no preview while the server runs no LLM job, and says why", async () => {
    health.read.mockResolvedValueOnce({ llm_jobs_enabled: false });
    render(<DuplicatesPanel />);
    // Said under the controls; the button's description says it too.
    expect(await screen.findByText(NO_PREVIEW, { selector: "p" })).toBeInTheDocument();
    const button = screen.getByRole("button", { name: "Preview merges" });
    // Focusable, so its reason is reachable, and described by it.
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).not.toBeDisabled();
    expect(button).toHaveAccessibleDescription(NO_PREVIEW);
    await pickAgent();
    await userEvent.click(button);
    expect(api.consolidateMemories).not.toHaveBeenCalled();
  });

  it.each([
    ["runs LLM jobs", { llm_jobs_enabled: true }],
    ["does not say", { status: "ok" }],
  ])("offers the preview when the health answer %s", async (_, answer) => {
    health.read.mockResolvedValueOnce(answer);
    await previewed(previewOf(1));
    expect(await screen.findByText("Lives in city 1.")).toBeInTheDocument();
    expect(screen.queryByText(NO_PREVIEW)).toBeNull();
  });

  it.each([
    ["another agent", "", "other", "-"],
    ["another user", "one", "claude-code", "two"],
    ["new user", "", "claude-code", "one"],
    ["no user", "one", "claude-code", ""],
    ["unknown user", "", "claude-code", undefined],
  ] as const)(
    "leaves a merge source closed after a restore changes the selected writer (%s)",
    async (_, selected, agent, userId) => {
      await previewed(previewOf(1), selected);
      const source = await screen.findByRole("button", { name: "Open memory city/1/b" });
      vi.mocked(api.getMemoryById).mockResolvedValueOnce({
        found: true,
        namespace: "team",
        memory_id: "id-1-b",
        memory_key: "city/1/b",
        agent,
        session_id: "s",
        user_id: userId,
        value: "Another city",
        version: 1,
        pinned: false,
        created_at: null,
      });
      await userEvent.click(source);
      await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.stringMatching(/writer.*changed/i), "error"));
      expect(useStore.getState().inspectedMemoryKey).toBeNull();
      expect(api.consolidateApply).not.toHaveBeenCalled();
    },
  );

  it.each([
    [" one ", "one"],
    ["", "-"],
    [" ", ""],
  ])("opens the exact source of a shortened preview before selecting any merge (%s)", async (user, userId) => {
    await previewed(previewOf(1), user);
    const source = await screen.findByRole("button", { name: "Open memory city/1/b" });
    expect(api.getMemoryById).not.toHaveBeenCalled();
    vi.mocked(api.getMemoryById).mockResolvedValueOnce({
      found: true,
      memory_id: "id-1-b",
      namespace: "team",
      memory_key: "city/1/b",
      agent: "claude-code",
      session_id: "source",
      user_id: userId,
      value: "moved to city 1 in winter",
      version: 1,
      pinned: false,
      created_at: null,
    });
    await userEvent.click(source);
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("city/1/b"));
    expect(api.getMemoryById).toHaveBeenCalledWith(
      "acme",
      "id-1-b",
      expect.objectContaining({ omit_high_value: true }),
    );
    expect(useStore.getState().inspectedScope).toEqual({ memoryId: "id-1-b", namespace: "team", exact: true });
    expect(useStore.getState().inspectedOwner).toEqual({ user_id: userId || "-", session_id: "source" });
    expect(await box("city/1")).not.toBeChecked();
    expect(api.consolidateApply).not.toHaveBeenCalled();
  });

  it("a preview shows each member's text and the merged text", async () => {
    await previewed(previewOf(2));
    expect(await screen.findByText("Lives in city 1.")).toBeInTheDocument();
    expect(screen.getByText("home is city 1")).toBeInTheDocument();
    // A text the server cut ends with an ellipsis.
    expect(screen.getByText("moved to city 2 in…")).toBeInTheDocument();
    expect(screen.getByText("city/2/b")).toBeInTheDocument();
    expect(screen.getAllByText("Merges 2 memories")).toHaveLength(2);
    // A preview writes nothing.
    expect(api.consolidateApply).not.toHaveBeenCalled();
    expect(confirmAction).not.toHaveBeenCalled();
  });

  it("the merge confirm says how many memories rest on the memories it deletes", async () => {
    signInAsWriter();
    await previewed(previewOf(2));
    // city/2/a and city/2/b, 6 each.
    await userEvent.click(await box("city/2"));
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(await mergeButton(1));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ message: expect.stringContaining("12 memories rest on the memories this deletes.") }),
    );
  });

  it("nothing is ticked at first and Merge selected is disabled", async () => {
    await previewed(previewOf(2));
    expect(await box("city/1")).not.toBeChecked();
    expect(await box("city/2")).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select all" })).not.toBeChecked();
    expect(screen.getByText("0 of 2 selected")).toBeInTheDocument();
    expect(await mergeButton(0)).toBeDisabled();
  });

  it("merges only the ticked clusters", async () => {
    await previewed(previewOf(2));
    await userEvent.click(await box("city/2"));
    // A declined confirmation sends nothing.
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(await mergeButton(1));
    // It deletes the merged memories, so it asks as a deletion does.
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Merge 1 cluster?", danger: true, confirmLabel: "Merge" }),
    );
    expect(api.consolidateApply).not.toHaveBeenCalled();

    const reads = vi.mocked(api.listMemoryDuplicates).mock.calls.length;
    await userEvent.click(await mergeButton(1));
    await waitFor(() => expect(api.consolidateApply).toHaveBeenCalledTimes(1));
    expect(api.consolidateApply).toHaveBeenCalledWith(
      scope,
      "claude-code",
      [cluster(2)],
      "",
      expect.objectContaining({ signal: expect.anything() }),
    );
    expect(await screen.findByText("Merged into city/2; 2 memories deleted.")).toBeInTheDocument();
    // A merged cluster has no checkbox; the other keeps its own, still not ticked.
    expect(screen.queryByRole("checkbox", { name: "Merge into city/2" })).toBeNull();
    expect(await box("city/1")).not.toBeChecked();
    expect(toast).toHaveBeenCalledWith("Merged 1 of 1 cluster; 0 skipped, 0 failed.", "ok");
    // The tab's other lists are read again.
    await waitFor(() => expect(vi.mocked(api.listMemoryDuplicates).mock.calls.length).toBeGreaterThan(reads));
  });

  it("keeps the remaining memory available when only the summary and one retirement committed", async () => {
    vi.mocked(api.consolidateApply).mockImplementation(async (_s, _a, clusters) => ({
      clusters: clusters.map((c) => ({
        ...answerOf(c, "applied", "members_left_live"),
        retired_keys: ["city/1/a"],
      })),
    }));
    await previewed(previewOf(1));
    await userEvent.click(await box("city/1"));
    await userEvent.click(await mergeButton(1));
    expect(await screen.findByText(/Summary saved at city\/1\. 1 memory deleted\./)).toBeInTheDocument();
    expect(toast).toHaveBeenCalledWith("1 summary needs review. Some sources stayed in place.", "info");
    expect(screen.queryByRole("button", { name: "Open memory city/1/a" })).toBeNull();
    expect(screen.getByRole("button", { name: "Open memory city/1/b" })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "Merge into city/1" })).toBeNull();
    expect(api.consolidateApply).toHaveBeenCalledTimes(1);
  });

  it.each(["route", ""])("keeps exact links when one session of key %j was retired", async (key) => {
    const c = cluster(1);
    c.members = c.members?.map((m) => ({ ...m, memory_key: key }));
    c.merged_keys = [key, key];
    vi.mocked(api.consolidateApply).mockResolvedValue({
      clusters: [{ ...answerOf(c, "applied", "members_left_live"), retired_keys: [key] }],
    });
    await previewed(previewOf(1, { consolidated: [c] }), "one");
    await userEvent.click(await box("city/1"));
    await userEvent.click(await mergeButton(1));
    expect(await screen.findByText(/Summary saved at city\/1\. 1 memory deleted\./)).toBeInTheDocument();
    expect(screen.getByText(/Some copies share a key/)).toBeVisible();
    const gone = screen.getByRole("button", { name: /^Open memory .*id-1-a$/ });
    const link = screen.getByRole("button", { name: /^Open memory .*id-1-b$/ });
    const current = {
      found: true,
      memory_id: "id-1-b",
      namespace: "team",
      memory_key: key,
      agent: "claude-code",
      session_id: "second",
      user_id: "one",
      value: "moved to city 1 in autumn",
      version: 2,
      pinned: false,
      created_at: null,
    };
    vi.mocked(api.getMemoryById)
      .mockResolvedValueOnce({ ...current, found: false, memory_id: "id-1-a" })
      .mockResolvedValueOnce(current);
    await userEvent.click(gone);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This copy is no longer available. Check the other sources in this group.",
        "info",
      ),
    );
    await userEvent.click(link);
    await waitFor(() =>
      expect(useStore.getState().inspectedScope).toEqual({ memoryId: "id-1-b", namespace: "team", exact: true }),
    );
    expect(useStore.getState().inspectedOwner).toEqual({ user_id: "one", session_id: "second" });
    expect(api.consolidateApply).toHaveBeenCalledTimes(1);
  });

  it("shows a changed cluster as skipped and offers a new preview", async () => {
    vi.mocked(api.consolidateApply).mockImplementation(async (_s, _a, clusters) => ({
      clusters: clusters.map((c) => answerOf(c, "skipped", "changed")),
    }));
    await previewed(previewOf(1));
    await userEvent.click(await box("city/1"));
    await userEvent.click(await mergeButton(1));
    expect(
      await screen.findByText("This group changed or needs review. Check the sources and preview again."),
    ).toBeInTheDocument();
    expect(toast).toHaveBeenCalledWith("Merged 0 of 1 cluster; 1 skipped, 0 failed.", "info");
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    await waitFor(() => expect(api.consolidateMemories).toHaveBeenCalledTimes(2));
    // The new preview starts with nothing ticked and no result.
    expect(await box("city/1")).not.toBeChecked();
    expect(screen.queryByText("This group changed or needs review. Check the sources and preview again.")).toBeNull();
  });

  it("sends the clusters a call did not reach again until none is left", async () => {
    // Each call reaches its first cluster only.
    vi.mocked(api.consolidateApply).mockImplementation(async (_s, _a, clusters) => ({
      clusters: clusters.map((c, i) => (i === 0 ? answerOf(c) : notReached(c))),
    }));
    await previewed(previewOf(3));
    await userEvent.click(screen.getByRole("checkbox", { name: "Select all" }));
    await userEvent.click(await mergeButton(3));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Merged 3 of 3 clusters; 0 skipped, 0 failed.", "ok"));
    expect(sent()).toEqual([[hash(1), hash(2), hash(3)], [hash(2), hash(3)], [hash(3)]]);
    expect(screen.queryByText("Not reached in this call.")).toBeNull();
  });

  it("a cluster not reached stays ticked", async () => {
    // The first call reaches one cluster; the next reaches none, which ends the run.
    vi.mocked(api.consolidateApply)
      .mockImplementationOnce(async (_s, _a, clusters) => ({
        clusters: clusters.map((c, i) => (i === 0 ? answerOf(c) : notReached(c))),
      }))
      .mockImplementation(async (_s, _a, clusters) => ({ clusters: clusters.map(notReached) }));
    await previewed(previewOf(2));
    await userEvent.click(screen.getByRole("checkbox", { name: "Select all" }));
    await userEvent.click(await mergeButton(2));
    expect(await screen.findByText("Not reached in this call.")).toBeInTheDocument();
    expect(sent()).toEqual([[hash(1), hash(2)], [hash(2)]]);
    expect(await box("city/2")).toBeChecked();
    expect(await mergeButton(1)).toBeEnabled();
    expect(toast).toHaveBeenCalledWith("Merged 1 of 2 clusters; 1 skipped, 0 failed.", "info");
  });

  it.each([
    [0, "No eligible memories from claude-code in this preview. Check the selected agent and user."],
    [1, "Only one eligible memory from claude-code. A merge needs at least two."],
    [40, "No near-duplicates found among 40 eligible memories from claude-code."],
  ] as const)("explains an empty preview after examining %i memories", async (examined, message) => {
    await previewed(previewOf(0, { examined }));
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Merge selected/ })).toBeNull();
  });

  it("a call that reaches none of its clusters leaves the later ones unsent, and says so", async () => {
    // Fails when a cluster that was never sent is counted as failed.
    vi.mocked(api.consolidateApply).mockImplementation(async (_s, _a, clusters) => ({
      clusters: clusters.map(notReached),
    }));
    await previewed(previewOf(51));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Select all" }));
    await userEvent.click(await mergeButton(51));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Merged 0 of 51 clusters; 50 skipped, 0 failed, 1 not sent.", "info"),
    );
    expect(api.consolidateApply).toHaveBeenCalledTimes(1);
    // The cluster that was not sent has no result and stays ticked.
    expect(screen.getAllByText("Not reached in this call.")).toHaveLength(50);
    expect(await box("city/51")).toBeChecked();
  }, 30_000);

  it("the panel is held while the confirmation is asked", async () => {
    // Fails when a preview can start, or another agent be picked, under the confirmation.
    let answer: (ok: boolean) => void = () => {};
    vi.mocked(confirmAction).mockImplementationOnce(() => new Promise<boolean>((r) => (answer = r)));
    await previewed(previewOf(1));
    await userEvent.click(await box("city/1"));
    await userEvent.click(await mergeButton(1));
    await waitFor(() => expect(confirmAction).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: "Preview merges" })).toBeDisabled();
    expect(screen.getByLabelText("Agent")).toBeDisabled();
    expect(await mergeButton(1)).toBeDisabled();
    await act(async () => answer(false));
    expect(await mergeButton(1)).toBeEnabled();
    expect(api.consolidateApply).not.toHaveBeenCalled();
  });

  it("does not act on a confirmation after the merge panel closes", async () => {
    let answer: (ok: boolean) => void = () => {};
    vi.mocked(confirmAction).mockImplementationOnce(() => new Promise<boolean>((r) => (answer = r)));
    await previewed(previewOf(1));
    await userEvent.click(await box("city/1"));
    await userEvent.click(await mergeButton(1));
    await waitFor(() => expect(confirmAction).toHaveBeenCalled());
    cleanup();
    await act(async () => answer(true));
    expect(api.consolidateApply).not.toHaveBeenCalled();
  });

  it("stops the remaining batches when the merge panel closes", async () => {
    let answer: (r: { clusters: api.ConsolidationApplyResult[] }) => void = () => {};
    vi.mocked(api.consolidateApply).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    await previewed(previewOf(2));
    await userEvent.click(screen.getByRole("checkbox", { name: "Select all" }));
    await userEvent.click(await mergeButton(2));
    await waitFor(() => expect(api.consolidateApply).toHaveBeenCalledTimes(1));
    const signal = vi.mocked(api.consolidateApply).mock.calls[0][4]?.signal;
    expect(signal?.aborted).toBe(false);
    cleanup();
    expect(signal?.aborted).toBe(true);
    await act(async () => answer({ clusters: [answerOf(cluster(1)), notReached(cluster(2))] }));
    expect(api.consolidateApply).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
  });

  it("a merge whose preview is gone sends nothing more", async () => {
    // The first call leaves one cluster to send again. Another namespace is opened before
    // it answers: fails when that cluster is sent, or the run is reported, after the switch.
    let answer: (r: { clusters: api.ConsolidationApplyResult[] }) => void = () => {};
    vi.mocked(api.consolidateApply).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    await previewed(previewOf(2));
    await userEvent.click(screen.getByRole("checkbox", { name: "Select all" }));
    await userEvent.click(await mergeButton(2));
    await waitFor(() => expect(api.consolidateApply).toHaveBeenCalledTimes(1));
    act(() => useStore.setState({ identity: { org: "acme", namespace: "other", agent: "loom-ui" } }));
    await waitFor(() => expect(screen.queryByText("Lives in city 1.")).toBeNull());
    await act(async () => answer({ clusters: [answerOf(cluster(1)), notReached(cluster(2))] }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Preview merges" })).toBeInTheDocument());
    expect(api.consolidateApply).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("a preview with no hashes offers no merge", async () => {
    // A replica a release behind answers neither a hash nor the members.
    const older = previewOf(2);
    older.consolidated = older.consolidated.map(({ cluster_hash: _h, members: _m, ...rest }) => rest);
    await previewed(older);
    expect(
      await screen.findByText(
        "This preview carries no merge hashes, so nothing can be merged from it. Preview again in a moment.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Lives in city 2.")).toBeInTheDocument();
    expect(screen.getByText("city/2/b")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: /Merge selected/ })).toBeNull();
  });

  it.each([
    {
      counts: { clusters_found: 4, clusters_failed: 3, clusters_refused_lossy: 1 },
      said: ["3 clusters left as they were: the merge could not be made (1 because it lost a detail)."],
    },
    {
      counts: { clusters_found: 2, clusters_failed: 1 },
      said: ["1 cluster left as it was: the merge could not be made."],
    },
    // One left out before the model was asked, one whose summary a required suite refused
    // (counted as failed too) and one the merge guard refused: each cluster is named once.
    {
      counts: { clusters_found: 4, clusters_failed: 2, clusters_refused_lossy: 1, clusters_checks_required: 2 },
      said: [
        "1 cluster left as it was: the merge could not be made (1 because it lost a detail).",
        "2 clusters left alone because a required regression suite covers a key.",
      ],
    },
  ])("the count of refused merges is shown ($counts.clusters_found found)", async ({ counts, said }) => {
    await previewed(previewOf(1, counts));
    expect(await box("city/1")).toBeInTheDocument();
    for (const line of said) expect(screen.getByText(line)).toBeInTheDocument();
  });

  it("a refused or failed merge keeps the selection and shows the server's reason", async () => {
    vi.mocked(api.consolidateApply).mockRejectedValueOnce(
      new api.ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "writer role required on team" }),
    );
    await previewed(previewOf(2));
    await userEvent.click(screen.getByRole("checkbox", { name: "Select all" }));
    await userEvent.click(await mergeButton(2));
    expect(await screen.findByRole("alert")).toHaveTextContent(/The merge stopped: .*writer role required on team/);
    expect(await box("city/1")).toBeChecked();
    expect(await box("city/2")).toBeChecked();
    expect(await mergeButton(2)).toBeEnabled();
    expect(toast).not.toHaveBeenCalled();

    // A declined confirmation sends nothing, so the failure's reason stays.
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(await mergeButton(2));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(2));
    expect(await mergeButton(2)).toBeEnabled();
    expect(screen.getByRole("alert")).toHaveTextContent(/writer role required on team/);
    expect(api.consolidateApply).toHaveBeenCalledTimes(1);

    // A cluster the server could not write keeps its reason on its card.
    vi.mocked(api.consolidateApply).mockImplementationOnce(async (_s, _a, clusters) => ({
      clusters: [answerOf(clusters[0]), answerOf(clusters[1], "failed", "key_taken")],
    }));
    await userEvent.click(await mergeButton(2));
    expect(await screen.findByText("Not merged: no key was free for the merged memory.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(toast).toHaveBeenCalledWith("Merged 1 of 2 clusters; 0 skipped, 1 failed.", "info");
  });

  it("a 503 from a merge already running says to try again", async () => {
    vi.mocked(api.consolidateApply).mockRejectedValueOnce(
      new api.ApiError({
        status: 503,
        code: "OVERLOADED",
        message: "another merge of these memories is being applied; retry shortly",
      }),
    );
    await previewed(previewOf(1));
    await userEvent.click(await box("city/1"));
    await userEvent.click(await mergeButton(1));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Another merge of this agent's memories is running. Try again in a moment.",
    );
    expect(await box("city/1")).toBeChecked();
    expect(api.consolidateApply).toHaveBeenCalledTimes(1);
  });

  it("a preview that fails shows the server's reason and lists nothing", async () => {
    vi.mocked(api.consolidateMemories).mockRejectedValue(
      new api.ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "writer role required on team" }),
    );
    render(<DuplicatesPanel />);
    await userEvent.click(await screen.findByLabelText("Agent"));
    await userEvent.click(
      await waitFor(
        () => document.querySelector<HTMLElement>('[cui-select-item][data-value="claude-code"]') as HTMLElement,
      ),
    );
    await userEvent.click(screen.getByRole("button", { name: "Preview merges" }));
    expect(await screen.findByText("Couldn't load the merge preview")).toBeInTheDocument();
    expect(screen.getByText(/writer role required on team/)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.consolidateMemories).toHaveBeenCalledTimes(2));
  });

  it("a preview of 120 clusters with Select all sends three requests in order, and a failed second request leaves the third unsent", async () => {
    await previewed(previewOf(120));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Select all" }));
    expect(screen.getByText("120 of 120 selected")).toBeInTheDocument();
    vi.mocked(api.consolidateApply)
      .mockImplementationOnce(async (_s, _a, clusters) => ({ clusters: clusters.map((c) => answerOf(c)) }))
      .mockRejectedValueOnce(new Error("boom"));
    await userEvent.click(await mergeButton(120));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Merge 120 clusters?" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    const range = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, i) => hash(from + i));
    expect(sent()).toEqual([range(1, 50), range(51, 100)]);
    // The failed request's clusters and the unsent ones stay ticked.
    expect(screen.getByText("70 of 70 selected")).toBeInTheDocument();
    await userEvent.click(await mergeButton(70));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Merged 70 of 70 clusters; 0 skipped, 0 failed.", "ok"));
    expect(sent()).toEqual([range(1, 50), range(51, 100), range(51, 100), range(101, 120)]);
    expect(screen.queryByRole("checkbox", { name: /Merge into/ })).toBeNull();
  }, 60_000);

  // Fails when the note says "no user" of a preview that reads a user's memories.
  it("the note says whose memories a preview reads", async () => {
    render(<DuplicatesPanel />);
    expect(await screen.findByText(note("no user"))).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("User"), "u-42");
    expect(screen.getByText(note("u-42"))).toBeInTheDocument();
    expect(screen.queryByText(note("no user"))).toBeNull();
  });

  // Fails when the tab previews or merges the memories of no user while a user is named,
  // or merges under another user than the one previewed.
  it("a preview and its merge carry the user", async () => {
    await previewed(previewOf(1), "u-42");
    await userEvent.click(await box("city/1"));
    await userEvent.click(await mergeButton(1));
    await waitFor(() => expect(api.consolidateApply).toHaveBeenCalledTimes(1));
    expect(api.consolidateApply).toHaveBeenCalledWith(
      scope,
      "claude-code",
      [cluster(1)],
      "u-42",
      expect.objectContaining({ signal: expect.anything() }),
    );
    expect(api.consolidateMemories).toHaveBeenCalledTimes(1);
  });

  // Fails when a space typed before or after the id reads another user's memories, or none.
  it("a typed user is sent without its outer spaces", async () => {
    await previewed(previewOf(1), " u-42 ");
    expect(screen.getByText(note("u-42"))).toBeInTheDocument();
    await userEvent.click(await box("city/1"));
    await userEvent.click(await mergeButton(1));
    await waitFor(() => expect(api.consolidateApply).toHaveBeenCalledTimes(1));
    expect(api.consolidateApply).toHaveBeenCalledWith(
      scope,
      "claude-code",
      [cluster(1)],
      "u-42",
      expect.objectContaining({ signal: expect.anything() }),
    );
  });

  // Fails when a preview made for one user stays on screen, mergeable, under another's name.
  it("changing the user discards the preview and its selection", async () => {
    await previewed(previewOf(1), "u-42");
    await userEvent.click(await box("city/1"));
    await userEvent.type(screen.getByLabelText("User"), "0");
    await waitFor(() => expect(screen.queryByText("Lives in city 1.")).toBeNull());
    expect(screen.queryByRole("button", { name: /Merge selected/ })).toBeNull();
    expect(screen.getByLabelText("User")).toHaveValue("u-420");
    expect(vi.mocked(api.consolidateMemories).mock.calls[0][3]?.signal?.aborted).toBe(true);
    expect(api.consolidateApply).not.toHaveBeenCalled();
  });

  // Fails when a user typed for one namespace is sent with a preview of the next.
  it("opening another namespace clears the user", async () => {
    render(<DuplicatesPanel />);
    await userEvent.type(await screen.findByLabelText("User"), "u-42");
    expect(screen.getByText(note("u-42"))).toBeInTheDocument();
    act(() => useStore.setState({ identity: { org: "acme", namespace: "other", agent: "loom-ui" } }));
    await waitFor(() => expect(screen.getByLabelText("User")).toHaveValue(""));
    expect(screen.getByText(note("no user"))).toBeInTheDocument();
  });

  it("the User field has a name", async () => {
    const { container } = render(<DuplicatesPanel />);
    const field = await screen.findByLabelText("User");
    expect(field).toHaveAttribute("placeholder", "No user");
    expect(unlabeledControls(container)).toEqual([]);
  });

  it("picking another agent discards the preview and its selection", async () => {
    vi.mocked(api.listMemoryAgents).mockResolvedValueOnce(["claude-code", "cursor"]);
    await previewed(previewOf(1));
    await userEvent.click(await box("city/1"));
    await userEvent.click(screen.getByLabelText("Agent"));
    await userEvent.click(
      await waitFor(() => document.querySelector<HTMLElement>('[cui-select-item][data-value="cursor"]') as HTMLElement),
    );
    await waitFor(() => expect(screen.queryByText("Lives in city 1.")).toBeNull());
    expect(screen.queryByRole("button", { name: /Merge selected/ })).toBeNull();
  });

  it.each([
    [answerOf(cluster(1)), "Merged into city/1; 2 memories deleted."],
    [
      { ...answerOf(cluster(1), "applied", "members_left_live"), retired_keys: ["city/1/a"] },
      "Summary saved at city/1. 1 memory deleted. Check the remaining sources against the summary before trying again.",
    ],
    [
      { ...answerOf(cluster(1), "applied", "members_left_live"), retired_keys: [] },
      "Summary saved at city/1. No memories deleted. Check the remaining sources against the summary before trying again.",
    ],
    [answerOf(cluster(1), "already_applied"), "Already merged."],
    [answerOf(cluster(1), "skipped", "unsafe_merge"), "Not merged: the merged text lost a detail."],
    [
      answerOf(cluster(1), "skipped", "checks_required"),
      "Not merged: a required regression suite covers one of its keys.",
    ],
    [answerOf(cluster(1), "failed", "blacklisted"), "Not merged: the merged text matches a blocked pattern."],
    [answerOf(cluster(1), "failed", "embed_failed"), "Not merged: the merged text could not be embedded."],
    [answerOf(cluster(1), "failed", "summary_gone"), "Not merged: summary_gone."],
    [answerOf(cluster(1), "postponed"), "Not merged (postponed)."],
  ])("a card says what its cluster's answer means (%#)", (answer, words) => {
    expect(mergeResultWords(answer)).toBe(words);
  });
});
