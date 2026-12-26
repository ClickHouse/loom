import { describe, expect, it } from "vitest";
import fixture from "./vectorBindingText.fixture.json";
import { BINDING_TEXT, NO_RECOMMENDATION, bindingText, noRecommendationText, percent, size } from "./vectorMethods";

describe("vector threshold report words", () => {
  it("hold the templates the server words a report with", () => {
    expect(BINDING_TEXT).toEqual(fixture.binding_text);
    expect(NO_RECOMMENDATION).toEqual(fixture.no_recommendation);
  });

  it("fill a template with whole percents and the serving method", () => {
    expect(bindingText("vector_rows", 0.844, "codes_first", null)).toBe("84% of the codes_first row threshold");
    expect(bindingText("ivf_clusters", 1.05, "ivf", null)).toBe("105% of the 32,768-cluster cap");
    expect(bindingText("conflict_scan", 1.12, "codes_first", null)).toBe(
      "write-time conflict check p95 at 112% of its 200 ms target",
    );
    expect(bindingText("filtered_share", 0.3, "hnsw", 0.8)).toBe(
      "80% of reads filtered, key-range or version-resolved, which the graph does not serve",
    );
  });

  it("round halves up", () => {
    expect(percent(0.845)).toBe(85);
    expect(percent(0.8449)).toBe(84);
  });

  it("print a byte count in binary units, to one decimal past bytes", () => {
    expect(size(512)).toBe("512 B");
    expect(size(1536)).toBe("1.5 KiB");
    expect(size(1.25 * 1024 ** 3)).toBe("1.3 GiB");
    expect(size(2 * 1024 ** 4)).toBe("2.0 TiB");
  });

  it("say why a mirror has no recommendation, why a scope whose graph is set has none, and why any other has none", () => {
    expect(noRecommendationText("mirror")).toBe(NO_RECOMMENDATION.mirror);
    expect(noRecommendationText("shared")).toBe(NO_RECOMMENDATION.other);
    expect(noRecommendationText("", null)).toBe(NO_RECOMMENDATION.other);
    expect(noRecommendationText("", "building")).toBe(NO_RECOMMENDATION.building);
    expect(noRecommendationText("", "held")).toBe(NO_RECOMMENDATION.held);
    expect(noRecommendationText("shared", "queued")).toBe(NO_RECOMMENDATION.queued);
  });

  it("say why a graph that would help is refused", () => {
    expect(noRecommendationText("shared", null, "fleet_upgrading")).toBe(NO_RECOMMENDATION.fleet_upgrading);
    expect(noRecommendationText("mirror", null, "clickhouse_release")).toBe(NO_RECOMMENDATION.mirror);
    expect(noRecommendationText("shared", null, "memory_budget")).toBe(NO_RECOMMENDATION.memory_budget);
    expect(noRecommendationText("", null, "memory_budget")).toBe(NO_RECOMMENDATION.memory_budget);
    expect(noRecommendationText("", null, "indexes_off")).toBe(NO_RECOMMENDATION.indexes_off);
  });

  it("say what step an ivf a graph in place holds back waits for, before a graph's refusal", () => {
    expect(noRecommendationText("", null, null, "graph_in_place")).toBe(NO_RECOMMENDATION.graph_in_place);
    expect(noRecommendationText("", null, "memory_budget", "graph_in_place")).toBe(NO_RECOMMENDATION.graph_in_place);
    expect(noRecommendationText("", null, null, "graph_dropping")).toBe(NO_RECOMMENDATION.graph_dropping);
    expect(noRecommendationText("mirror", null, null, "graph_in_place")).toBe(NO_RECOMMENDATION.mirror);
  });
});
