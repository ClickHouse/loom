import { afterEach, describe, expect, it, vi } from "vitest";

// A walk the explorer asks for sends `max_hops` only when it is given, so a closure walks
// the server's closure default of 4 hops; the Follow picker reads the namespace's accepted
// relations and keeps those marked transitive.
const post = vi.hoisted(() =>
  vi.fn(async (_path: string, _body?: unknown, _signal?: AbortSignal): Promise<unknown> => ({ nodes: [] })),
);
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { entityTypes, listFacts, relatedFacts, transitiveRelations, traverseFacts } from "./facts";
import { NotAppliedError } from "../lib/notApplied";

const id = { org: "acme", namespace: "team" };
const body = (call: number) => post.mock.calls[call][1] as Record<string, unknown>;

afterEach(() => {
  vi.clearAllMocks();
});

describe("traverseFacts", () => {
  it("sends max_hops only when given, and closure with its one relation", async () => {
    await traverseFacts(id, "checkout", { relations: ["depends_on"], closure: "in" });
    await traverseFacts(id, "checkout", { max_hops: 3 });
    expect(body(0)).not.toHaveProperty("max_hops");
    expect(body(0)).toMatchObject({ seed_entity: "checkout", relations: ["depends_on"], closure: "in" });
    expect(body(1)).toMatchObject({ max_hops: 3 });
    expect(body(1)).not.toHaveProperty("closure");
  });
});

describe("transitiveRelations", () => {
  it("lists the accepted relation verbs marked transitive", async () => {
    post.mockResolvedValueOnce({
      entries: [
        { name: "depends_on", transitive: true },
        { name: "calls", transitive: false },
        { name: "part_of", transitive: true },
      ],
    });
    expect(await transitiveRelations(id)).toEqual(["depends_on", "part_of"]);
    expect(post).toHaveBeenCalledWith(
      "/v1/namespace.list_ontology",
      { org: "acme", namespace: "team", kind: "relation_verb", status: "accepted" },
      undefined,
    );
  });
});

describe("entity-type filters", () => {
  it("sends each type filter only when given", async () => {
    await traverseFacts(id, "checkout", { node_types: ["service", "team"] });
    await traverseFacts(id, "checkout", { node_types: [] });
    post.mockResolvedValue({ entity: "checkout", related: [], rows: [], truncated: false });
    await relatedFacts(id, "checkout", { neighbor_type: "service" });
    await listFacts(id, { subject: "checkout", object_type: "service" });
    await listFacts(id, { object: "checkout", subject_type: "team" });
    expect(body(0)).toMatchObject({ node_types: ["service", "team"] });
    expect(body(1)).not.toHaveProperty("node_types");
    expect(body(2)).toMatchObject({ entity: "checkout", neighbor_type: "service" });
    expect(body(3)).toMatchObject({ subject: "checkout", object_type: "service" });
    expect(body(3)).not.toHaveProperty("subject_type");
    expect(body(4)).toMatchObject({ object: "checkout", subject_type: "team" });
  });

  // An older server answers unfiltered and names the field: the answer must never be shown
  // as a filtered one.
  it("throws the not-applied line when the server ignored a type filter it was sent", async () => {
    const line = "Not applied by this server: entity type. Try again after the upgrade.";
    post.mockResolvedValueOnce({ seed: "checkout", nodes: [], ignored_args: ["node_types"] });
    await expect(traverseFacts(id, "checkout", { node_types: ["service"] })).rejects.toThrow(line);
    post.mockResolvedValueOnce({ rows: [], truncated: false, ignored_args: ["object_type"] });
    const refused = listFacts(id, { subject: "checkout", object_type: "service" });
    await expect(refused).rejects.toBeInstanceOf(NotAppliedError);
    // A field it ignored that this read did not send is no reason to refuse it.
    post.mockResolvedValueOnce({ entity: "checkout", related: [], ignored_args: ["neighbor_type"] });
    await expect(relatedFacts(id, "checkout")).resolves.toMatchObject({ entity: "checkout" });
  });
});

describe("entityTypes", () => {
  it("lists the accepted types with their counts", async () => {
    post.mockResolvedValueOnce({
      entries: [{ name: "service" }, { name: "microservice", parent_type: "service" }],
      type_counts: { service: 4, microservice: 12 },
    });
    expect(await entityTypes(id, { counts: true })).toEqual({
      types: [
        { kind: "entity_type", name: "service", parent_type: "" },
        { kind: "entity_type", name: "microservice", parent_type: "service" },
      ],
      counts: { service: 4, microservice: 12 },
      countsApplied: true,
    });
    expect(post).toHaveBeenCalledWith(
      "/v1/namespace.list_ontology",
      { org: "acme", namespace: "team", kind: "entity_type", status: "accepted", counts: true },
      undefined,
    );
  });

  it("says when the server could not count, or does not count yet", async () => {
    post.mockResolvedValueOnce({ entries: [{ name: "service" }], type_counts: null });
    expect(await entityTypes(id, { counts: true })).toMatchObject({ counts: null, countsApplied: true });
    post.mockResolvedValueOnce({ entries: [{ name: "service" }], ignored_args: ["counts"] });
    expect(await entityTypes(id, { counts: true })).toMatchObject({ counts: null, countsApplied: false });
  });

  it("asks for no count when the caller shows none", async () => {
    post.mockResolvedValueOnce({ entries: [{ name: "service" }] });
    expect(await entityTypes(id, { counts: false })).toMatchObject({ counts: null, countsApplied: true });
    expect(post).toHaveBeenLastCalledWith(
      "/v1/namespace.list_ontology",
      { org: "acme", namespace: "team", kind: "entity_type", status: "accepted" },
      undefined,
    );
  });
});
