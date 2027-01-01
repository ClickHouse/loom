import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { EntityTypes } from "../../api";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import { COUNTS_UNREAD, COUNTS_UNSUPPORTED, Facets, TYPE_COUNT_TIP, typePicksLine, type FacetsProps } from "./Facets";
import { emptyFilters } from "./model";
import { NO_TYPES } from "./useEntityTypes";

// The Entity type facet: closed at first and read on its first open, its accepted types in
// tree order with about how many entities each holds, at most 8 picks, and a line saying
// what the picks leave unfiltered.

const entityTypes = vi.hoisted(() => vi.fn());
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  entityTypes: (...args: unknown[]) => entityTypes(...args),
}));

const ID = { org: "acme", namespace: "team" };

const type = (name: string, parent_type = "") => ({ kind: "entity_type" as const, name, parent_type });

const TYPES: EntityTypes = {
  // As the server lists them, by name: the facet puts each subtype under its parent type.
  types: [type("microservice", "service"), type("service"), type("team")],
  counts: { microservice: 12, service: 30, team: 0 },
  countsApplied: true,
};

/** The facets with their type picks held, as the Explorer holds them. */
function Held({ onPicks }: { onPicks: (names: string[]) => void }) {
  const [picks, setPicks] = useState<ReadonlySet<string>>(new Set());
  const props: FacetsProps = {
    taxonomy: null,
    seed: "checkout",
    relations: [],
    filters: emptyFilters(),
    onFilters: vi.fn(),
    filteredOut: 0,
    memoryTypes: new Set(),
    onMemoryTypes: vi.fn(),
    tags: new Set(),
    onTags: vi.fn(),
    asOf: "",
    onAsOf: vi.fn(),
    hops: 2,
    onHops: vi.fn(),
    perHop: 12,
    onPerHop: vi.fn(),
    typed: false,
    onTyped: vi.fn(),
    labels: "key",
    onLabels: vi.fn(),
    onWalk: vi.fn(),
    identity: ID,
    nodeTypes: picks,
    onNodeTypes: (names) => {
      setPicks(names);
      onPicks([...names]);
    },
  };
  return <Facets {...props} />;
}

function facets() {
  const onPicks = vi.fn();
  return { onPicks, ...render(<Held onPicks={onPicks} />) };
}

const heading = () => screen.getByRole("button", { name: "Entity type" });

beforeEach(() => {
  useStore.setState({ identity: { ...ID, agent: "loom-ui" } });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Facets Entity type", () => {
  it("reads nothing until opened, then lists the types in tree order with about their counts", async () => {
    entityTypes.mockResolvedValue(TYPES);
    const { container } = facets();
    expect(heading()).toHaveAttribute("aria-expanded", "false");
    expect(entityTypes).not.toHaveBeenCalled();

    await userEvent.click(heading());
    expect(heading()).toHaveAttribute("aria-expanded", "true");
    const service = await screen.findByRole("button", { name: "service, about 30 entities" });
    const names = screen
      .getAllByRole("button", { pressed: false })
      .map((b) => b.getAttribute("aria-label"))
      .filter((name) => name?.includes("entities"));
    expect(names).toEqual([
      "service, about 30 entities",
      "microservice, about 12 entities, a kind of service",
      "team, about 0 entities",
    ]);
    expect(service).toHaveTextContent("service about 30");
    expect(entityTypes).toHaveBeenCalledTimes(1);
    expect(entityTypes.mock.calls[0][0]).toEqual(ID);
    expect(entityTypes.mock.calls[0][1]).toMatchObject({ counts: true });
    await userEvent.hover(service);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(TYPE_COUNT_TIP);

    // Closing and opening again keeps what the first open read.
    await userEvent.click(heading());
    await userEvent.click(heading());
    expect(entityTypes).toHaveBeenCalledTimes(1);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("speaks a type of one entity in the singular", async () => {
    entityTypes.mockResolvedValue({ ...TYPES, counts: { ...TYPES.counts, team: 1 } });
    facets();
    await userEvent.click(heading());
    expect(await screen.findByRole("button", { name: "team, about 1 entity" })).toBeInTheDocument();
  });

  it("sends the picks and says what one pick and more leave unfiltered", async () => {
    entityTypes.mockResolvedValue(TYPES);
    const { onPicks } = facets();
    await userEvent.click(heading());
    await userEvent.click(await screen.findByRole("button", { name: "service, about 30 entities" }));
    expect(onPicks).toHaveBeenLastCalledWith(["service"]);
    expect(screen.getByText(typePicksLine(1))).toHaveTextContent(
      "Type picks filter the walk and Expand; Path shows every type.",
    );
    await userEvent.click(screen.getByRole("button", { name: "team, about 0 entities" }));
    expect(onPicks).toHaveBeenLastCalledWith(["service", "team"]);
    expect(screen.getByText("Type picks filter the walk; Expand and Path show every type.")).toBeInTheDocument();
    expect(screen.getByText("2 on")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(onPicks).toHaveBeenLastCalledWith([]);
    expect(screen.queryByText(typePicksLine(1))).not.toBeInTheDocument();
  });

  it("takes at most 8 types, the rest unavailable and saying why", async () => {
    const names = Array.from({ length: 9 }, (_, i) => `t${i}`);
    entityTypes.mockResolvedValue({ types: names.map((n) => type(n)), counts: {}, countsApplied: true });
    const { onPicks } = facets();
    await userEvent.click(heading());
    for (const name of names.slice(0, 8)) await userEvent.click(await screen.findByRole("button", { name }));
    const ninth = screen.getByRole("button", { name: "t8" });
    expect(ninth).toHaveAttribute("aria-disabled", "true");
    await userEvent.hover(ninth);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("At most 8 types");
    await userEvent.click(ninth);
    expect(onPicks).toHaveBeenLastCalledWith(names.slice(0, 8));
    // A pick stays removable.
    expect(screen.getByRole("button", { name: "t0" })).not.toHaveAttribute("aria-disabled");
  });

  it("shows the types without counts when the server could not count them, with Retry", async () => {
    entityTypes.mockResolvedValueOnce({ ...TYPES, counts: null });
    facets();
    await userEvent.click(heading());
    expect(await screen.findByText(COUNTS_UNREAD)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "service" })).toBeInTheDocument();
    entityTypes.mockResolvedValueOnce(TYPES);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("button", { name: "service, about 30 entities" })).toBeInTheDocument();
    expect(screen.queryByText(COUNTS_UNREAD)).not.toBeInTheDocument();
  });

  // An older server ignores `counts`: its chips carry no count and the line says why.
  it("says when the server does not count entities per type yet", async () => {
    entityTypes.mockResolvedValue({ ...TYPES, counts: null, countsApplied: false });
    facets();
    await userEvent.click(heading());
    expect(await screen.findByText(COUNTS_UNSUPPORTED)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "microservice, a kind of service" })).toBeInTheDocument();
    expect(screen.queryByText(COUNTS_UNREAD)).not.toBeInTheDocument();
  });

  it("says a failed read as one, with Retry", async () => {
    entityTypes.mockRejectedValueOnce(new Error("upstream unavailable"));
    facets();
    await userEvent.click(heading());
    expect(await screen.findByText("Couldn't load entity types")).toBeInTheDocument();
    entityTypes.mockResolvedValueOnce(TYPES);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("button", { name: "team, about 0 entities" })).toBeInTheDocument();
  });

  it("says where an admin accepts a type when there is none", async () => {
    entityTypes.mockResolvedValue({ types: [], counts: {}, countsApplied: true });
    facets();
    await userEvent.click(heading());
    expect(await screen.findByText(NO_TYPES, { exact: false })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Open Structure" }));
    await waitFor(() => expect(useStore.getState().view).toBe("setup"));
  });
});
