import { describe, expect, it } from "vitest";
import type { FactRow } from "../../api";
import {
  edgeSource,
  emptyFilters,
  expandModel,
  fromPath,
  fromTraverse,
  isProvenance,
  matchEntities,
  mergeFacts,
  nodeLabel,
  type Provenance,
  viaText,
  visibleNodes,
  type WalkModel,
  type XNode,
} from "./model";

const entities = ["clickhouse", "loom", "hosted clickhouse", "click", "merge tree", "clickpipes"].map((value, i) => ({
  value,
  count: 10 - i,
}));

describe("matchEntities", () => {
  it("ranks prefix matches before substring matches, each in taxonomy order", () => {
    expect(matchEntities(entities, "click", 10).map((e) => e.value)).toEqual([
      "clickhouse",
      "click",
      "clickpipes",
      "hosted clickhouse",
    ]);
  });

  it("keeps at most `cap` matches, prefix ones first", () => {
    expect(matchEntities(entities, "click", 2).map((e) => e.value)).toEqual(["clickhouse", "click"]);
  });

  it("an empty query or no match gives nothing", () => {
    expect(matchEntities(entities, "", 8)).toEqual([]);
    expect(matchEntities(entities, "zzz", 8)).toEqual([]);
  });
});

function walkWith(via_provenance: string): WalkModel {
  const node: XNode = {
    entity: "loom",
    hop: 1,
    via_co_occur: 0,
    via_relation: "uses",
    via_direction: "out",
    via_provenance,
    valid_from: "",
    valid_to: "",
    community_id: null,
    path: ["clickhouse", "loom"],
    parent: "clickhouse",
    origin: "walk",
  };
  return { seed: "clickhouse", seedCommunityId: null, nodes: new Map([[node.entity, node]]), truncated: false };
}

const extractedOnly = () => ({ ...emptyFilters(), provenance: new Set<Provenance>(["extracted"]) });

describe("provenance chips", () => {
  it("isProvenance accepts the three tiers and nothing else", () => {
    expect(["extracted", "inferred", "facet"].every(isProvenance)).toBe(true);
    expect(isProvenance("")).toBe(false);
    expect(isProvenance("asserted")).toBe(false);
  });

  it("an unknown provenance fails an active filter and passes an empty one", () => {
    const m = walkWith("asserted");
    expect(visibleNodes(m, extractedOnly(), new Set(), new Set()).nodes).toEqual([]);
    expect(visibleNodes(m, emptyFilters(), new Set(), new Set()).nodes.map((n) => n.entity)).toEqual(["loom"]);
  });

  it("a known provenance passes the filter that names it", () => {
    const visible = visibleNodes(walkWith("extracted"), extractedOnly(), new Set(), new Set());
    expect(visible.nodes.map((n) => n.entity)).toEqual(["loom"]);
  });
});

describe("a walk that leaves from two spellings of the seed", () => {
  it("draws a node whose stored chain starts at the other spelling", () => {
    const hop = (entity: string, path: string[]) => ({
      entity,
      hop: path.length - 1,
      cumulative_weight: 0,
      via_co_occur: 1,
      via_relation: "",
      via_direction: "",
      community_id: null,
      path,
    });
    const m = fromTraverse({
      seed: "mars",
      seed_community_id: null,
      nodes: [
        hop("planet", ["mars", "planet"]),
        hop("blemish", ["mar", "blemish"]),
        hop("skin", ["mar", "blemish", "skin"]),
      ],
    });
    expect(m.nodes.get("blemish")?.parent).toBe("mars");
    expect(m.nodes.get("blemish")?.path).toEqual(["mar", "blemish"]);
    expect(edgeSource(m.nodes.get("blemish") as XNode)).toBe("mar");
    expect(edgeSource(m.nodes.get("skin") as XNode)).toBe("blemish");
    expect(m.nodes.get("skin")?.parent).toBe("blemish");
    const drawn = visibleNodes(m, emptyFilters(), new Set(), new Set()).nodes.map((n) => n.entity);
    expect(drawn.sort()).toEqual(["blemish", "planet", "skin"]);
    // A pin keeps the node's ancestors, not the spelling its chain left from.
    m.nodes.set("mar", {
      ...(m.nodes.get("skin") as XNode),
      entity: "mar",
      via_provenance: "facet",
      parent: "blemish",
    });
    const pinned = visibleNodes(
      m,
      { ...emptyFilters(), provenance: new Set<Provenance>(["extracted"]) },
      new Set(),
      new Set(["blemish"]),
    );
    expect(pinned.nodes.map((n) => n.entity)).toEqual(["blemish"]);
  });
});

describe("facts read from a relation's inverse", () => {
  const row = (fields: Partial<FactRow>): FactRow => ({
    subject: "bob",
    relation: "owns",
    object: "acme",
    co_occur: 1,
    last_seen: "2026-10-01T00:00:00Z",
    provenance: "extracted",
    source_keys: [],
    sources: [],
    stale: false,
    ...fields,
  });

  it("merges the rows of one served fact, keeping what it is read from", () => {
    const merged = mergeFacts([
      row({ co_occur: 2, source_keys: ["k1"], sources: [{ memory_key: "k1", status: "active" }], stale: true }),
      row({ subject: "bob", relation: "rents", object: "flat" }),
      row({
        co_occur: 3,
        last_seen: "2026-11-01T00:00:00Z",
        via_inverse: true,
        read_from: "owned_by",
        source_keys: ["k2", "k1"],
        sources: [{ memory_key: "k2", status: "active" }],
        current: false,
        not_current_reason: "identity: bob is the same entity as robert",
      }),
    ]);
    expect(merged.map((f) => f.relation)).toEqual(["owns", "rents"]);
    expect(merged[0]).toMatchObject({
      co_occur: 5,
      last_seen: "2026-11-01T00:00:00Z",
      source_keys: ["k1", "k2"],
      stale: false,
      current: false,
      not_current_reason: "identity: bob is the same entity as robert",
      via_inverse: true,
      read_from: "owned_by",
    });
    expect(merged[0].sources.map((s) => s.memory_key)).toEqual(["k1", "k2"]);
    expect(merged[1]).not.toHaveProperty("via_inverse");
  });

  it("keeps the strongest tier, each end's type and at most 10 source keys, as facts.list merges", () => {
    const keys = (from: number) => Array.from({ length: 6 }, (_, i) => `k${from + i}`);
    const [merged] = mergeFacts([
      row({ provenance: "facet", object_type: "company", source_keys: keys(0) }),
      row({ provenance: "inferred", subject_type: "person", source_keys: keys(6) }),
    ]);
    expect(merged).toMatchObject({ provenance: "inferred", subject_type: "person", object_type: "company" });
    expect(merged.source_keys).toEqual([...keys(0), ...keys(6)].slice(0, 10));
    expect(mergeFacts([row({}), row({ provenance: "facet" })])[0].provenance).toBe("extracted");
  });

  it("keeps as many sources as source keys on a merged row, the ones the keys name", () => {
    const keyed = (from: number) => {
      const keys = Array.from({ length: 10 }, (_, i) => `k${from + i}`);
      return row({ source_keys: keys, sources: keys.map((k) => ({ memory_key: k, status: "active" })) });
    };
    const [merged] = mergeFacts([keyed(0), keyed(5)]);
    expect(merged.source_keys).toEqual(keyed(0).source_keys);
    expect(merged.sources.map((s) => s.memory_key)).toEqual(merged.source_keys);
  });

  it("marks each arrow of a closure's chain whose fact is read from the inverse", () => {
    const edge = (a: string, b: string, read: object = {}) => ({
      entity_a: a,
      entity_b: b,
      relation: "depends_on",
      direction: "out",
      co_occur: 1,
      valid_from: null,
      valid_to: null,
      ...read,
    });
    // `pricing needed_by cart` is stored; the closure serves it as `cart depends_on pricing`.
    const n = {
      path: ["checkout", "cart", "pricing"],
      chain: [edge("checkout", "cart"), edge("cart", "pricing", { via_inverse: true, read_from: "needed_by" })],
    };
    expect(viaText(n, { relation: "depends_on", direction: "out" })).toBe(
      "checkout -depends_on-> cart -depends_on (read from needed_by)-> pricing",
    );
    expect(viaText(n, { relation: "depends_on", direction: "in" })).toBe(
      "pricing -depends_on (read from needed_by)-> cart -depends_on-> checkout",
    );
  });

  it("carries an edge's inverse into the walk and the path, and nothing for one read as stored", () => {
    const node = { hop: 1, cumulative_weight: 0, via_co_occur: 1, community_id: null };
    const walk = fromTraverse({
      seed: "acme",
      seed_community_id: null,
      nodes: [
        {
          ...node,
          entity: "bob",
          via_relation: "owns",
          via_direction: "in",
          via_inverse: true,
          read_from: "owned_by",
          path: ["acme", "bob"],
        },
        { ...node, entity: "flat", via_relation: "rents", via_direction: "out", path: ["acme", "flat"] },
      ],
    });
    expect(walk.nodes.get("bob")).toMatchObject({ via_direction: "in", via_inverse: true, read_from: "owned_by" });
    expect(walk.nodes.get("flat")).not.toHaveProperty("via_inverse");
    const path = fromPath({
      entity_a: "acme",
      entity_b: "bob",
      found: true,
      path: ["acme", "bob"],
      edges: [
        {
          entity_a: "acme",
          entity_b: "bob",
          relation: "owns",
          direction: "in",
          co_occur: 1,
          valid_from: null,
          valid_to: null,
          via_inverse: true,
          read_from: "owned_by",
        },
      ],
      hops: 1,
      truncated: false,
    });
    expect(path?.nodes.get("bob")).toMatchObject({ via_relation: "owns", via_inverse: true, read_from: "owned_by" });
  });
});

// A walk under a Type pick answers each node's entity type, and its label shows it; a walk
// without one answers none, and the label is the name alone.
describe("node types", () => {
  const node = (entity: string, entity_type?: string) => ({
    entity,
    hop: 1,
    cumulative_weight: 1,
    via_co_occur: 1,
    via_relation: "",
    via_direction: "",
    community_id: null,
    path: ["checkout", entity],
    ...(entity_type ? { entity_type } : {}),
  });

  it("labels a node answered with its type, from a walk and from an expand", () => {
    const m = fromTraverse({
      seed: "checkout",
      seed_community_id: null,
      nodes: [node("cart", "service"), node("tax")],
    });
    expect(nodeLabel(m.nodes.get("cart") as XNode)).toBe("cart (service)");
    expect(nodeLabel(m.nodes.get("tax") as XNode)).toBe("tax");
    expect(m.nodes.get("tax")).not.toHaveProperty("entity_type");
    const out = expandModel(m, "cart", [{ entity: "ledger", co_occur: 2, role: "subject", entity_type: "team" }], 12);
    expect(nodeLabel(out.model.nodes.get("ledger") as XNode)).toBe("ledger (team)");
  });
});
