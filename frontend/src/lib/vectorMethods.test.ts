import { describe, expect, it } from "vitest";
import type { VectorClass, VectorScopeStatus, VectorScopeThreshold, VectorSearchStatus } from "../api";
import fixture from "./vectorBindingText.fixture.json";
import progress from "./vectorStatusProgress.fixture.json";
import { loadHref } from "./state";
import {
  BINDING_TEXT,
  CLASS_LABEL,
  METHOD_LABEL,
  METHOD_SHORT,
  NO_RECOMMENDATION,
  PHASE_TEXT,
  READ_ONLY,
  bindingText,
  budgetText,
  classLabel,
  copyNote,
  copyText,
  durationText,
  fallbackCostLine,
  figure,
  followsUnbuilt,
  methodAlert,
  methodLabel,
  methodWord,
  noBuildComing,
  noRecommendationText,
  percent,
  progressText,
  scopeLabel,
  servingText,
  settable,
  size,
  transient,
  vectorSettingsLink,
} from "./vectorMethods";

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
    expect(noRecommendationText("chunks")).toBe(NO_RECOMMENDATION.chunks);
    expect(noRecommendationText("shared")).toBe(NO_RECOMMENDATION.other);
    expect(noRecommendationText("", null)).toBe(NO_RECOMMENDATION.other);
    expect(noRecommendationText("", "building")).toBe(NO_RECOMMENDATION.building);
    expect(noRecommendationText("", "held")).toBe(NO_RECOMMENDATION.held);
    expect(noRecommendationText("shared", "queued")).toBe(NO_RECOMMENDATION.queued);
    expect(noRecommendationText("", "moving", "memory_budget")).toBe(NO_RECOMMENDATION.moving);
  });

  it("say why a graph that would help is refused", () => {
    expect(noRecommendationText("shared", null, "fleet_upgrading")).toBe(NO_RECOMMENDATION.fleet_upgrading);
    expect(noRecommendationText("mirror", null, "clickhouse_release")).toBe(NO_RECOMMENDATION.mirror);
    expect(noRecommendationText("shared", null, "memory_budget")).toBe(NO_RECOMMENDATION.memory_budget);
    expect(noRecommendationText("", null, "memory_budget")).toBe(NO_RECOMMENDATION.memory_budget);
    expect(noRecommendationText("", null, "indexes_off")).toBe(NO_RECOMMENDATION.indexes_off);
    expect(noRecommendationText("", null, "part_budget")).toBe(NO_RECOMMENDATION.part_budget);
  });
});

describe("vector method words", () => {
  // Fails when the dashboard names a method in a sentence otherwise than the server does.
  it("name every method, the short names being the server's method words", () => {
    expect(METHOD_SHORT).toEqual(fixture.method_words);
    expect(Object.keys(METHOD_LABEL)).toEqual(Object.keys(METHOD_SHORT));
    expect(bindingText("vector_rows", 0.85, METHOD_SHORT.codes_first, null)).toBe(
      "85% of the compressed scan row threshold",
    );
    expect(Object.keys(CLASS_LABEL)).toHaveLength(7);
  });

  // Fails when a method or class a later server adds renders as "undefined".
  it("name a method or class a later server adds by its id", () => {
    expect([methodLabel("hnsw"), methodWord("hnsw"), classLabel("memory")]).toEqual([
      "Graph index (HNSW)",
      "HNSW",
      "Memory",
    ]);
    expect([methodLabel("later"), methodWord("later"), classLabel("later")]).toEqual(["later", "later", "later"]);
  });

  it("name each scope, its label first, and a viewer's agent scope by its place", () => {
    expect(scopeLabel({ scope: "" })).toBe("Whole namespace");
    expect(scopeLabel({ scope: "private" })).toBe("Namespace's own memories");
    expect(scopeLabel({ scope: "shared" })).toBe("Shared memories");
    expect(scopeLabel({ scope: "chunks" })).toBe("Memory chunks");
    expect(scopeLabel({ scope: "derived" })).toBe("Derived shadow");
    expect(scopeLabel({ scope: "mirror" })).toBe("Mirrored sources");
    expect(scopeLabel({ scope: "agent:support" })).toBe("Agent support");
    expect(scopeLabel({ scope: "agent#2" })).toBe("An agent's conversations (2)");
    expect(scopeLabel({ scope: "", label: "repo@main" })).toBe("repo@main");
  });

  // Fails when a row whose method follows other rows or is fixed offers a change, or the
  // dashboard's read-only scopes drift from the server's: test_vector_binding_text.py
  // asserts the same list against the server's.
  it("set every scope from its row but the server's read-only ones", () => {
    expect([...READ_ONLY].sort()).toEqual(fixture.read_only);
    for (const key of fixture.read_only) {
      const [cls, scope] = key.split("/");
      expect(settable(cls as VectorClass, scope), key).toBe(false);
    }
    expect(["private", "shared", "derived"].every((s) => settable("memory", s))).toBe(true);
    expect(["", "derived"].every((s) => settable("documents", s))).toBe(true);
    expect(["agent:a", "derived"].every((s) => settable("conversations", s))).toBe(true);
  });

  it("word a duration in one unit, as the command line does", () => {
    expect(durationText(45)).toBe("45 s");
    expect(durationText(720)).toBe("12 min");
    expect(durationText(4 * 3600)).toBe("4 h");
    expect(durationText(86400)).toBe("1 day");
    expect(durationText(7 * 86400)).toBe("7 days");
  });

  // Fails when a figure the command line prints whole, or without an exponent, reads
  // otherwise here, or the cost line's share drops its percent sign.
  it("print a fallback's cost figures as the command line does", () => {
    const wide = {
      share: 0.12,
      searches_per_second: 2212.6,
      cpu_seconds_per_search: 0.000123456,
      cpu_seconds_per_second: 1e-7,
      source: "measured" as const,
    };
    expect(fallbackCostLine("copy", wide)).toBe(
      "When the graph cannot serve, the coded copy: 12% of 2,213 searches a second, " +
        "0.000123 CPU seconds each, 0.0000001 CPU seconds a second (measured).",
    );
    expect(fallbackCostLine("exact", null)).toBe(
      "When the graph cannot serve, the exact scan: its cost could not be read.",
    );
    expect([0, 0.5, 12.34, 999.4, 999.6, 1000, 1234567.8].map(figure)).toEqual([
      "0",
      "0.5",
      "12.3",
      "999",
      "1,000",
      "1,000",
      "1,234,568",
    ]);
  });

  // Fails when a link opens a page on the wrong namespace or names a scope.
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

describe("a scope's phase, progress and serving line", () => {
  // Fails when the dashboard and the command line word a phase apart: both read the words
  // from one fixture.
  it("word every phase as the command line does, and poll only one that moves by itself", () => {
    expect(PHASE_TEXT).toEqual(progress.phase_text);
    const moving = Object.keys(PHASE_TEXT).filter((phase) => transient({ phase, source: "override", reason: "" }));
    expect(moving).toEqual(["queued", "building", "verifying", "backfilling", "clustering", "warming"]);
  });

  // Fails when a scope on a default no build reads, or a graph set while every index is
  // switched off, is taken to wait for a build, or read again for ever, when a default
  // whose build is coming is taken for one no build reads (left unpolled, its phase
  // hidden), when an override is taken to follow its default, or when the command line
  // takes any apart: test_cli_vector_search_progress.py reads the same scopes.
  it("take a scope for one that waits for no build by the server's reason", () => {
    for (const { follows, no_build, scope } of progress.follows_unbuilt) {
      const s = scope as unknown as VectorScopeStatus;
      expect(followsUnbuilt(s), JSON.stringify(scope)).toBe(follows);
      expect(noBuildComing(s), JSON.stringify(scope)).toBe(no_build);
      expect(transient(s), JSON.stringify(scope)).toBe(!no_build && s.phase !== "ready");
    }
  });

  // Fails when a percentage is printed where the server sent none, or changed on the way.
  it("print the server's percent as it is, and a phase alone without one", () => {
    expect(progressText({ phase: "clustering", progress: 42 })).toBe("Clustering 42%");
    expect(progressText({ phase: "clustering", progress: null })).toBe("Clustering");
    expect(progressText({ phase: "ready" })).toBe("Ready");
    expect(progressText({ phase: "failed", progress: null })).toBe("Build failed");
    expect(progressText({ phase: "queued" })).toBe("Waiting for a build slot");
    expect(progressText({ phase: "below_minimum" })).toBe("Below the graph minimum");
    expect(progressText({ phase: "later_phase" })).toBe("later_phase");
  });

  // Fails when a cluster count of none is printed.
  it("print an ivf scope's clusters only where the answer counts them", () => {
    expect(servingText({ serving: "ivf", clusters: 812 })).toBe("Serving IVF, 812 clusters");
    expect(servingText({ serving: "ivf", clusters: null })).toBe("Serving IVF");
    expect(servingText({ serving: "ivf", clusters: 0 })).toBe("Serving IVF");
    expect(servingText({ serving: "codes_first", clusters: 9 })).toBe("Serving compressed scan");
  });

  // Fails when the dashboard rounds a half otherwise than the command line, which
  // test_cli_vector_search_progress.py asserts from the same figures.
  it("round a half up, as the command line does", () => {
    for (const { seconds, text } of progress.rounding.durations) expect(durationText(seconds)).toBe(text);
    for (const { bytes, text } of progress.rounding.sizes) expect(size(bytes)).toBe(text);
    for (const { org_budget, line } of progress.rounding.budgets) expect(budgetText(org_budget)).toBe(line);
    for (const { n, text } of progress.rounding.figures) expect(figure(n)).toBe(text);
  });

  it("word the org's budget use, and a memory budget switched off", () => {
    expect(budgetText({ memory_share: 0.42, parts_share: null })).toBe("Organization budget use: memory 42%");
    expect(budgetText({ memory_share: 0.42, parts_share: 0.18 })).toBe(
      "Organization budget use: memory 42%, parts 18%",
    );
    expect(budgetText({ memory_share: null, parts_share: null })).toBe(
      "Organization budget use: index memory budget switched off",
    );
  });

  // Fails when the dashboard's line of an answer differs from the command line's, which
  // test_cli_vector_search_progress.py asserts from the same answers.
  it("render the shared answers' copy line, phase and serving method", () => {
    const statuses = progress.statuses as unknown as VectorSearchStatus[];
    const lines = statuses.map((status) => {
      const [cls] = status.classes;
      const [scope] = cls.scopes;
      return [cls.vector_copy ? copyText(cls.vector_copy) : "", progressText(scope), servingText(scope)];
    });
    expect(lines).toEqual(progress.lines);
    // The note follows the back-fill's start, which the control draws between the two.
    const again = { ...statuses[0].classes[0].vector_copy!, reason: "copy_rows_missing" };
    expect(copyText(again)).toBe(progress.lines[0][0]);
    expect(copyNote(again)).toBe(" (copy rows were missing)");
    expect(copyNote(statuses[0].classes[0].vector_copy!)).toBe("");
  });
});

describe("methodAlert", () => {
  const past: VectorScopeThreshold = {
    threshold_state: "report",
    evaluated_method: "codes_first",
    share: 0.85,
    binding: "vector_rows",
    filtered_share: 0.04,
    recommended: ["hnsw", "ivf"],
    scope_vectors: 980_000,
    projected_p95_ms: 213.4,
    cpu_ms_per_search: 425,
    scan_cpu_share: 0.3,
    rate_source: "ledger",
    flags: ["method_threshold_passed"],
    evaluated_at: "2026-01-01T00:00:00Z",
  };
  const shared = { scope: "shared" };

  it("words a scope past its threshold with its projection and the methods recommended", () => {
    expect(methodAlert(past, "memory", shared)).toBe(
      "Memory · Shared memories: 85% of the compressed scan row threshold. " +
        "Projected p95 213 ms, 425 ms CPU per search. Recommended: Graph index (HNSW), Clusters (IVF).",
    );
    expect(methodAlert({ ...past, binding: "conflict_scan", share: 1.12 }, "memory", shared)).toMatch(
      /^Memory · Shared memories: write-time conflict check p95 at 112% of its 200 ms target\. /,
    );
  });

  // Fails when a scope past its threshold whose graph is not helping gets two rows of advice.
  it("gives a scope past its threshold whose graph is not helping one sentence", () => {
    const both: VectorScopeThreshold = {
      ...past,
      evaluated_method: "hnsw",
      recommended: ["ivf"],
      flags: ["method_threshold_passed", "method_not_helping"],
    };
    expect(methodAlert(both, "documents", { scope: "" })).toBe(
      "Documents · Whole namespace: 85% of the HNSW row threshold. The graph is also not helping its searches. " +
        "Projected p95 213 ms, 425 ms CPU per search. Recommended: Clusters (IVF).",
    );
  });

  it("words a graph that is not helping, with its filtered share", () => {
    const notHelping: VectorScopeThreshold = {
      ...past,
      threshold_state: "clear",
      evaluated_method: "hnsw",
      binding: "filtered_share",
      filtered_share: 0.8,
      recommended: ["codes_first"],
      flags: ["method_not_helping"],
    };
    expect(methodAlert(notHelping, "documents", { scope: "" })).toBe(
      "Documents · Whole namespace: the graph is not helping its searches: 80% of reads filtered, " +
        "key-range or version-resolved, which the graph does not serve. Recommended: Compressed scan.",
    );
  });

  it("says why there is no recommendation, and nothing for a clear scope", () => {
    expect(methodAlert({ ...past, recommended: [] }, "documents", { scope: "mirror" })).toBe(
      "Documents · Mirrored sources: 85% of the compressed scan row threshold. " +
        `Projected p95 213 ms, 425 ms CPU per search. ${NO_RECOMMENDATION.mirror}`,
    );
    // A graph set and still building is no method to change, as the report words it.
    expect(methodAlert({ ...past, recommended: [], pending_build: "building" }, "documents", { scope: "" })).toContain(
      NO_RECOMMENDATION.building,
    );
    expect(methodAlert({ ...past, threshold_state: "clear", flags: [] }, "documents", { scope: "" })).toBeNull();
  });
});
