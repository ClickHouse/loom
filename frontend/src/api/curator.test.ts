import { describe, expect, it } from "vitest";
import { type CuratorOpinion, opinionKey, opinionsByProposal } from "./curator";

const opinion = (memory_id: string, over: Partial<CuratorOpinion> = {}): CuratorOpinion => ({
  memory_id,
  memory_key: `key_${memory_id}`,
  verdict: { code: "fits", title: "Fits, the server says" },
  reason: { code: "in_scope", title: "The guide covers it" },
  ...over,
});

describe("opinionsByProposal", () => {
  // Fails when a served verdict is lost or read as withheld.
  it("answers the served opinion for its proposal", () => {
    const served = opinion("m1");
    const by = opinionsByProposal({ opinions: { items: [served], withheld: [] } });
    expect([...by]).toEqual([[opinionKey(served), { served }]]);
  });

  // Fails when a withheld entry is dropped, so its proposal reads as never asked about, or
  // when its words are replaced by ones the page holds.
  it("answers the withheld entry with the server's words", () => {
    const withheld = {
      memory_id: "m2",
      memory_key: "key_m2",
      reason: "proposal_changed",
      title: "Text changed, the server says",
    };
    const by = opinionsByProposal({ opinions: { items: [opinion("m1")], withheld: [withheld] } });
    expect(by.get(opinionKey(withheld))).toEqual({ withheld });
    expect(by.get(opinionKey(opinion("m1")))).toEqual({ served: opinion("m1") });
    expect(by.get(opinionKey(opinion("m3")))).toBeUndefined();
  });

  // A server one release behind serves an opinion given under an earlier revision of the
  // guide in `items`. Fails when its verdict reaches the page.
  it("reads an earlier-guide item as withheld for the guide", () => {
    const by = opinionsByProposal({ opinions: { items: [opinion("m1", { earlier_guide: true })] } });
    expect(by.get(opinionKey(opinion("m1")))).toEqual({
      withheld: {
        memory_id: "m1",
        memory_key: "key_m1",
        reason: "evidence_changed",
        title: "Guide changed since opinion",
      },
    });
  });

  // Fails when an answer of a server that sends no `withheld` list, or no section, throws.
  it("reads an answer with no withheld list as one that withholds nothing", () => {
    const by = opinionsByProposal({ opinions: { items: [opinion("m1", { earlier_guide: false })] } });
    expect([...by.keys()]).toEqual([opinionKey(opinion("m1"))]);
    expect(by.get(opinionKey(opinion("m1")))).toHaveProperty("served");
    expect(opinionsByProposal({}).size).toBe(0);
    expect(opinionsByProposal({ opinions: null }).size).toBe(0);
  });

  // One id can be held at several keys, as after a namespace is restored into itself
  // under another agent, and the copies' texts can differ; the server judges one copy.
  // Fails when its verdict is answered for every copy of the id.
  it("answers the opinion for the copy the server judged alone", () => {
    const judged = opinion("m1", { memory_key: "deploy_window_copy" });
    const by = opinionsByProposal({ opinions: { items: [judged] } });
    expect(by.get(opinionKey({ memory_id: "m1", memory_key: "deploy_window_copy" }))).toEqual({ served: judged });
    expect(by.get(opinionKey({ memory_id: "m1", memory_key: "deploy_window" }))).toBeUndefined();
  });
});
