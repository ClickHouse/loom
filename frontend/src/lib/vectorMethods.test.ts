import { describe, expect, it } from "vitest";
import fixture from "./vectorBindingText.fixture.json";
import phases from "./vectorPhase.fixture.json";
import { loadHref } from "./state";
import {
  BINDING_TEXT,
  DOCUMENT_METHOD_LABEL,
  METHOD_LABEL,
  METHOD_SHORT,
  NO_RECOMMENDATION,
  PHASE_TEXT,
  bindingText,
  methodAlert,
  moving,
  noRecommendationText,
  percent,
  phaseDetail,
  phaseOf,
  scopeLabel,
  servingText,
  setInControl,
  size,
  vectorSettingsLink,
  type Phase,
} from "./vectorMethods";

describe("vector threshold report words", () => {
  it("hold the templates the server words a report with", () => {
    expect(BINDING_TEXT).toEqual(fixture.binding_text);
    expect(NO_RECOMMENDATION).toEqual(fixture.no_recommendation);
  });

  it("fill a template with whole percents and the serving method", () => {
    expect(bindingText("vector_rows", 0.844, "codes_first", null)).toBe("84% of the codes_first row threshold");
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
  });

  it("say why a graph that would help is refused", () => {
    expect(noRecommendationText("", null, "below_minimum")).toBe(NO_RECOMMENDATION.below_minimum);
    expect(noRecommendationText("shared", null, "fleet_upgrading")).toBe(NO_RECOMMENDATION.fleet_upgrading);
    expect(noRecommendationText("mirror", null, "clickhouse_release")).toBe(NO_RECOMMENDATION.mirror);
  });
});

describe("vector method words", () => {
  // Fails when a stored brute_force is named a scan of compressed codes the status does not
  // say it reads.
  it("name every method, and a stored brute_force as a scan of neither kind", () => {
    expect(Object.keys(METHOD_LABEL).sort()).toEqual(Object.keys(METHOD_SHORT).sort());
    expect(DOCUMENT_METHOD_LABEL).toEqual({ brute_force: "Scan", hnsw: "Graph index (HNSW)" });
    expect(bindingText("vector_rows", 0.85, METHOD_SHORT.codes_first, null)).toBe(
      "85% of the compressed scan row threshold",
    );
  });

  // Fails when the scan serving a namespace is named a kind the server did not find.
  it("name the serving method as the status and the threshold watch found it", () => {
    const scan = { method: "brute_force" as const, serving: false };
    expect(servingText(scan)).toBe("the scan");
    expect(servingText({ ...scan, evaluated_method: "exact" })).toBe("exact scan");
    expect(servingText({ ...scan, evaluated_method: "codes_first" })).toBe("compressed scan");
    expect(servingText({ method: "hnsw", serving: true, evaluated_method: "codes_first" })).toBe("HNSW");
    // A graph the watch found serving that serves no more: the scan, of a kind not known.
    expect(servingText({ method: "hnsw", serving: false, evaluated_method: "hnsw" })).toBe("the scan");
  });

  // Fails when a row links to a control that does not show its scope.
  it("set in the control only a whole namespace's documents", () => {
    const row = { vector_class: "documents" as const, scope: "", label: "" };
    expect(setInControl(row)).toBe(true);
    expect(setInControl({ ...row, scope: "mirror" })).toBe(false);
    expect(setInControl({ ...row, vector_class: "memory", scope: "shared" })).toBe(false);
    expect(setInControl({ ...row, label: "repo@main" })).toBe(false);
  });

  it("name each scope, or its label where it has one", () => {
    expect(scopeLabel({ scope: "" })).toBe("Whole namespace");
    expect(scopeLabel({ scope: "shared" })).toBe("Shared memories");
    expect(scopeLabel({ scope: "derived" })).toBe("Derived shadow");
    expect(scopeLabel({ scope: "mirror" })).toBe("Mirrored sources");
    expect(scopeLabel({ scope: "agent#2" })).toBe("An agent's conversations (2)");
    expect(scopeLabel({ scope: "", label: "repo@main" })).toBe("repo@main");
  });

  // Fails when the dashboard and the command line word a status's phase apart, or say a
  // sentence beside it the other leaves out: both read the phase words and the statuses
  // from one fixture.
  it("read each phase and its sentence as the command line does, and poll only a moving one", () => {
    expect(PHASE_TEXT).toEqual(phases.phase_text);
    for (const { phase, with_detail, ...read } of phases.statuses) {
      const status = { ...(read as Parameters<typeof phaseOf>[0]), detail: "Why." };
      expect([read, phaseOf(status), phaseDetail(status)]).toEqual([read, phase, with_detail ? "Why." : ""]);
    }
    expect(phaseOf({ method: "hnsw", state: "failed", reason: "warming" })).toBe("failed");
    expect(Object.keys(PHASE_TEXT).filter((p) => moving(p as Phase))).toEqual([
      "queued",
      "building",
      "held",
      "warming",
    ]);
  });

  it("link a namespace's settings on Namespaces, and a collection's in the Library", () => {
    const at = (l: ReturnType<typeof vectorSettingsLink>) => loadHref(l.view, l.query, l.namespace);
    expect(at(vectorSettingsLink("ns-a", "team"))).toBe(
      "/spaces?namespace=ns-a&settings=open&settings_tab=vector_search",
    );
    expect(at(vectorSettingsLink("col-c", "team"))).toBe(
      "/library?namespace=team&collection=col-c&settings_tab=vector_search",
    );
  });
});

describe("methodAlert", () => {
  const past = {
    threshold_state: "report" as const,
    evaluated_method: "codes_first" as const,
    share: 0.85,
    binding: "vector_rows" as const,
    filtered_share: 0.04,
    recommended: ["hnsw" as const],
    projected_p95_ms: 213.4,
    cpu_ms_per_search: 425,
    flags: ["method_threshold_passed" as const],
  };

  it("words a scope past its threshold with its projection and the methods recommended", () => {
    expect(methodAlert(past, "documents", "")).toBe(
      "Documents · Whole namespace: 85% of the compressed scan row threshold. " +
        "Projected p95 213 ms, 425 ms CPU per search. Recommended: Graph index (HNSW).",
    );
    // With no method judged on, the scan's kind is not claimed.
    expect(methodAlert({ ...past, evaluated_method: null }, "documents", "")).toMatch(
      /^Documents · Whole namespace: 85% of the scan row threshold\. /,
    );
  });

  it("gives a scope past its threshold whose graph is not helping one sentence", () => {
    const both = {
      ...past,
      evaluated_method: "hnsw" as const,
      flags: ["method_threshold_passed" as const, "method_not_helping" as const],
    };
    expect(methodAlert(both, "documents", "")).toBe(
      "Documents · Whole namespace: 85% of the HNSW row threshold. The graph is also not helping its searches. " +
        "Projected p95 213 ms, 425 ms CPU per search. Recommended: Graph index (HNSW).",
    );
  });

  it("words a graph that is not helping, with its filtered share", () => {
    const notHelping = {
      ...past,
      threshold_state: "clear" as const,
      evaluated_method: "hnsw" as const,
      binding: "filtered_share" as const,
      filtered_share: 0.8,
      recommended: ["codes_first" as const],
      flags: ["method_not_helping" as const],
    };
    expect(methodAlert(notHelping, "documents", "")).toBe(
      "Documents · Whole namespace: the graph is not helping its searches: 80% of reads filtered, " +
        "key-range or version-resolved, which the graph does not serve. Recommended: Compressed scan.",
    );
  });

  it("says why there is no recommendation, and nothing for a clear scope", () => {
    expect(methodAlert({ ...past, recommended: [] }, "documents", "")).toBe(
      "Documents · Whole namespace: 85% of the compressed scan row threshold. " +
        `Projected p95 213 ms, 425 ms CPU per search. ${NO_RECOMMENDATION.other}`,
    );
    // A graph set and still building is no method to change, as the report words it.
    expect(methodAlert({ ...past, recommended: [], pending_build: "building" }, "documents", "")).toBe(
      "Documents · Whole namespace: 85% of the compressed scan row threshold. " +
        `Projected p95 213 ms, 425 ms CPU per search. ${NO_RECOMMENDATION.building}`,
    );
    expect(methodAlert({ ...past, threshold_state: "clear", flags: [] }, "documents", "")).toBeNull();
    expect(methodAlert({ threshold_state: null, flags: [] }, "documents", "")).toBeNull();
  });
});
