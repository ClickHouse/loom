import { describe, expect, it } from "vitest";
import type { LinkEdge, LinkNode } from "../api/knowledge";
import { findingOf, findingsOf, isRecordNode } from "./findings";

const ISSUE = "issue://example/app/2";
const RECORD = "record:eng/finding/finding%3A3f9a";
const AGENT = "agent:process:triage-bot";
const PERSON = "person:human:dana@example.com";

const node = (address: string, title: string, over: Partial<LinkNode> = {}): LinkNode => ({
  address,
  title,
  kind: "document",
  namespace: "eng",
  state: "live",
  hop: 1,
  ...over,
});

const ISSUE_NODE = node(ISSUE, "Checkout times out", { hop: 0 });
const RECORD_NODE = node(RECORD, "The retry loop drops a page.", { kind: "record" });

/** The finding's link as a read of the issue lists it: from the issue to the record. */
const edge = (over: Partial<LinkEdge> = {}): LinkEdge => ({
  from: ISSUE,
  to: RECORD,
  relation: "suspected_cause",
  direction: "out",
  authority: "lead",
  basis: "inferred",
  asserters: [AGENT],
  attributes: {},
  validity: {},
  hop: 1,
  ...over,
});

const byAddress = (...nodes: LinkNode[]) => new Map(nodes.map((n) => [n.address, n]));
const BOTH = byAddress(ISSUE_NODE, RECORD_NODE);

const FINDING = {
  recordAddress: RECORD,
  recordNamespace: "eng",
  recordLabel: "The retry loop drops a page.",
  itemAddress: ISSUE,
  itemLabel: "Checkout times out",
  agents: ["process:triage-bot"],
  confirmers: [],
  decided: false,
};

describe("findingOf", () => {
  it("reads an agent's link to a listed record as a finding, whichever end the record is", () => {
    expect(findingOf(edge(), BOTH)).toEqual(FINDING);
    // Read from the record's side, the record is the link's `from`.
    expect(findingOf(edge({ from: RECORD, to: ISSUE, relation: "suspects", direction: "in" }), BOTH)).toEqual(FINDING);
  });

  it("takes the record's namespace from its node, which may not be the document's", () => {
    const elsewhere = byAddress(ISSUE_NODE, { ...RECORD_NODE, namespace: "ops" });
    expect(findingOf(edge(), elsewhere)?.recordNamespace).toBe("ops");
  });

  it("is no finding without a record end, a listed record node, an agent's assertion or a stored link", () => {
    const docs = byAddress(ISSUE_NODE, node("changes/7.md", "Batch price lookups"));
    expect(findingOf(edge({ to: "changes/7.md" }), docs)).toBeNull();
    expect(findingOf(edge(), byAddress(ISSUE_NODE))).toBeNull();
    expect(findingOf(edge({ asserters: [PERSON] }), BOTH)).toBeNull();
    expect(findingOf(edge({ asserters: ["field:fixed_by"] }), BOTH)).toBeNull();
    expect(findingOf(edge({ derived: true }), BOTH)).toBeNull();
    // A link between two records names no item.
    const other = "record:eng/finding/finding%3A77aa";
    expect(findingOf(edge({ from: other }), byAddress(RECORD_NODE, { ...RECORD_NODE, address: other }))).toBeNull();
  });

  it("splits a decided link's agents from the people who confirmed it", () => {
    const decided = edge({ basis: "decided", authority: "strong", asserters: [AGENT, PERSON] });
    expect(findingOf(decided, BOTH)).toEqual({
      ...FINDING,
      confirmers: ["human:dana@example.com"],
      decided: true,
    });
  });

  it("names the item and the record by their titles, else by their addresses", () => {
    const untitled = byAddress({ ...RECORD_NODE, title: "" });
    expect(findingOf(edge(), untitled)).toMatchObject({ itemLabel: ISSUE, recordLabel: RECORD });
    expect(findingOf(edge(), BOTH)).toMatchObject({
      itemLabel: "Checkout times out",
      recordLabel: "The retry loop drops a page.",
    });
  });
});

describe("findingsOf", () => {
  it("keys each finding of a graph by its edge and leaves every other link out", () => {
    const finding = edge();
    const fix = edge({ to: "changes/7.md", asserters: ["field:fixed_by"], authority: "strong", basis: "declared" });
    const found = findingsOf({
      nodes: [ISSUE_NODE, RECORD_NODE, node("changes/7.md", "Batch price lookups")],
      edges: [fix, finding],
      truncated: false,
    });
    expect([...found]).toEqual([[finding, FINDING]]);
  });
});

describe("isRecordNode", () => {
  it("tells a record's node from a document's", () => {
    expect(isRecordNode(RECORD_NODE)).toBe(true);
    expect(isRecordNode(ISSUE_NODE)).toBe(false);
  });
});
