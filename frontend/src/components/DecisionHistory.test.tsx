import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DecisionVersion } from "../api/admin";
import { MINED_ACTORS, changedByWords } from "../lib/decisionWords";
import { actorName } from "../lib/grantSubject";
import {
  DecisionHistory,
  NO_MEMORY_VERSION,
  NO_VERSIONS,
  ONE_VERSION,
  SOURCE_REMOVED,
  VERSIONS_FAILED,
  type DecisionVersionsRead,
} from "./DecisionHistory";

// A decision's versions by said time, inside the drawer's History section.

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const version = (over: Partial<DecisionVersion>): DecisionVersion => ({
  version_id: "v1",
  said_at: "2026-11-03 14:12:00",
  current: false,
  superseded: true,
  statement: "Drop the session cache",
  changed_by: "worker:knowledge-source-sync",
  lineage: [
    {
      origin: "meeting",
      source_title: "Cache review",
      speaker: "Ana",
      said_at: "2026-11-03 14:12:00",
      link: "https://example.com/rec/1",
      offset_ms: 754_000,
      address: "meet-1",
      stance: "states",
    },
  ],
  memory_versions: ["1730000000000000001"],
  source_gone: false,
  ...over,
});

const OLD = version({});
const NOW = version({
  version_id: "v2",
  said_at: "2026-11-05 10:00:00",
  current: true,
  superseded: false,
  statement: "Keep the session cache at 80 MB",
  changed_by: "human:ana@acme.com",
  memory_versions: ["1730000000000000002"],
});

function show(read: DecisionVersionsRead, more: { lineageFolded?: number; shown?: string[] } = {}) {
  const onRetry = vi.fn();
  const onOpen = vi.fn();
  render(
    <DecisionHistory
      read={read}
      lineageFolded={more.lineageFolded}
      onRetry={onRetry}
      memoryVersionShown={(v) => (more.shown ?? []).includes(v)}
      onOpenMemoryVersion={onOpen}
    />,
  );
  return { onRetry, onOpen };
}

describe("DecisionHistory", () => {
  it("lists the versions in said order, each with its state, writer, statement and sources", () => {
    show([OLD, NOW]);
    expect(screen.getByRole("heading", { name: "Versions by said time" })).toBeInTheDocument();
    const [first, second] = screen.getAllByRole("listitem").filter((li) => li.parentElement?.tagName === "OL");
    expect(first).toHaveTextContent("Superseded");
    expect(first).toHaveTextContent("Mined by Loom");
    expect(first).toHaveTextContent("Drop the session cache");
    expect(first).toHaveTextContent("From a meeting transcript");
    expect(first).toHaveTextContent("Cache review · Said by Ana · 12:34 into the recording");
    expect(within(first).getByRole("link", { name: /Open the source/ })).toHaveAttribute(
      "href",
      "https://example.com/rec/1",
    );
    expect(second).toHaveTextContent("Current");
    expect(second).toHaveTextContent("ana@acme.com");
    expect(second).toHaveTextContent("Keep the session cache at 80 MB");
    expect(screen.queryByText(ONE_VERSION)).toBeNull();
  });

  it.each([...MINED_ACTORS])("names the extractor's actor %j as Mined by Loom", (actor) => {
    expect(changedByWords(actor)).toBe("Mined by Loom");
  });

  it("names a person's actor as the review history does", () => {
    expect(changedByWords("human:ana@acme.com")).toBe(actorName("human:ana@acme.com"));
  });

  it("says how many more sources state the current version, and nothing at none", () => {
    show([OLD, NOW], { lineageFolded: 3 });
    const [, current] = screen.getAllByRole("listitem").filter((li) => li.parentElement?.tagName === "OL");
    expect(
      within(current).getByText("3 more sources state this decision; only the first and the latest are shown"),
    ).toBeInTheDocument();
    cleanup();
    show([OLD, NOW], { lineageFolded: 0 });
    expect(screen.queryByText(/more sources? states? this decision/)).toBeNull();
  });

  it("links each memory version on screen to its row, numbered in write order", async () => {
    const { onOpen } = show([OLD, NOW], { shown: ["1730000000000000002"] });
    expect(screen.getByText("Memory version 1").tagName).toBe("SPAN");
    await userEvent.click(screen.getByRole("button", { name: "Memory version 2" }));
    expect(onOpen).toHaveBeenCalledWith("1730000000000000002");
  });

  it("says a version found after a later one was never the current text", () => {
    show([version({ memory_versions: [], changed_by: "" }), NOW]);
    expect(screen.getByText(NO_MEMORY_VERSION)).toBeInTheDocument();
  });

  it("says a version's source was removed in place of its lineage", () => {
    show([version({ current: true, superseded: false, source_gone: true })]);
    expect(screen.getByText(SOURCE_REMOVED)).toBeInTheDocument();
    expect(screen.queryByText(/Cache review/)).toBeNull();
  });

  it("shows one version with the line that says so", () => {
    show([NOW]);
    expect(screen.getByText(ONE_VERSION)).toBeInTheDocument();
  });

  it("shows the loading shapes, the failure with Retry, and the empty line", async () => {
    show(null);
    expect(screen.getByRole("status", { name: "Loading versions" })).toBeInTheDocument();
    cleanup();
    const { onRetry } = show("failed");
    expect(screen.getByText(VERSIONS_FAILED)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    cleanup();
    show([]);
    expect(screen.getByText(NO_VERSIONS)).toBeInTheDocument();
  });
});
