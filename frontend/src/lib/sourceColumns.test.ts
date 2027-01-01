import { describe, expect, it } from "vitest";
import type { ContractView, RungView } from "../api/catalog";
import { wordLines } from "./catalogCard";
import { listTimeTitle } from "./format";
import type { KnowledgeSource, KnowledgeSourceRate } from "./knowledgeSources";
import { contractColumns, progressText, progressWords, sourceColumns } from "./sourceColumns";
import { linkPatternLine } from "./sourceContract";

const SOURCE: KnowledgeSource = {
  name: "design-docs",
  kind: "gdrive",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  created_by: "alice",
  created_at: "2026-01-01T00:00:00Z",
  sync: {
    requested_at: "",
    last_synced_at: "2026-01-01T00:10:00Z",
    status: "ok",
    documents_seen: 4,
    changed: 4,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
};
/** A contract whose `sets` data sets are each read at `rung`. */
function contract(rung: string | RungView, sets = 1): ContractView {
  const computed = typeof rung === "string" ? { name: rung, days: null, ttl_s: null } : rung;
  const mode = { computed, capability_ceiling: computed, terms_ceiling: computed, admin_choice: null, missing: [] };
  return {
    version: 2,
    engine: "native",
    spec_digest: "",
    words: {},
    lag_bounds: { content_s: 900, permissions_s: 3600, discoverability_s: 3600, deletion_s: 86400 },
    terms: { storage: "allowed", bounded_days: null, note: "" },
    credential_mode: "service",
    data_sets: Array.from({ length: sets }, (_, i) => ({ name: `set${i}`, mode })),
    deletion_lag_action: "flag",
    qualification: null,
    qualify_requested_at: null,
    link_pattern: null,
    revision: null,
  };
}
const text = (s: KnowledgeSource) => Object.fromEntries(sourceColumns(s).map((c) => [c.key, c.text]));

describe("a source's list columns", () => {
  it("are the seven labels, in order", () => {
    expect(sourceColumns(SOURCE).map((c) => c.label)).toEqual([
      "Name",
      "Kind",
      "State",
      "Mode",
      "Progress",
      "Who reads",
      "Last success",
    ]);
  });

  // Fails when an older server's answer, which sends no mode, progress or rule, shows
  // anything but a dash for them.
  it("show a dash for each field the server does not send", () => {
    expect(text({ ...SOURCE, sync: { ...SOURCE.sync, status: "failed" } })).toEqual({
      name: "design-docs",
      kind: "Google Drive",
      state: "Sync failed",
      mode: "—",
      progress: "—",
      who_reads: "—",
      last_success: "—",
    });
    expect(progressText({ progress: null })).toBe("—");
  });

  it("read the server's mode, progress and rule", () => {
    const columns = text({
      ...SOURCE,
      contract: contract("index"),
      progress: { engine: "native", documents_done: 1200, documents_total_estimate: 3000, listing_ended_at: "" },
      access_rule: {
        reader_policy: "source_permission_checked",
        reason: "",
        stores_copy: true,
        later_matches: true,
        limits: [],
      },
    });
    expect(columns.mode).toBe("index");
    expect(columns.progress).toBe("1,200 of ~3,000 documents so far");
    expect(columns.who_reads).toBe("Per item");
  });

  // Fails when a source with one data set does not show the rung it is read at, or one
  // with several picks one of their rungs for the row.
  it("word the contract's mode by its data sets", () => {
    expect(text({ ...SOURCE, contract: contract({ name: "rolling", days: 28, ttl_s: null }) }).mode).toBe(
      "rolling (28 days)",
    );
    const three = contract("index", 3);
    expect(text({ ...SOURCE, contract: three }).mode).toBe("3 data sets");
    expect(text({ ...SOURCE, contract: { ...three, data_sets: [] } }).mode).toBe("—");
    expect(text({ ...SOURCE, contract: null }).mode).toBe("—");
  });

  // Fails when the row's words or link pattern read otherwise than the catalogue card and
  // the Contract section print them, a contract that claims no word adds Words, or one
  // that declares a pattern but claims no word drops Link pattern.
  it("add the contract's words and link pattern after Mode, as the card words them", () => {
    const at = "2026-12-01T09:30:00Z";
    const words = {
      listing: { declared: true, proven: true, proven_at: at, reason: "" },
      list_changes: { declared: true, proven: false, proven_at: null, reason: "cursor_gap" },
      search: { declared: false, proven: false, proven_at: null, reason: "" },
    };
    const link_pattern = {
      pattern: "https://wiki.example.com/p/{id}",
      proven: false,
      proven_at: null,
      reason: "link_pattern:no_match (fixture e0/page-2.json)",
    };
    const columns = sourceColumns({ ...SOURCE, contract: { ...contract("index"), words, link_pattern } });
    expect(columns.map((c) => c.key)).toEqual([
      "name",
      "kind",
      "state",
      "mode",
      "words",
      "link_pattern",
      "progress",
      "who_reads",
      "last_success",
    ]);
    expect(columns.find((c) => c.key === "words")).toMatchObject({
      label: "Words",
      text: "1 of 2 proven",
      tip: wordLines(words).join("; "),
    });
    expect(columns.find((c) => c.key === "link_pattern")).toMatchObject({
      label: "Link pattern",
      text: linkPatternLine(link_pattern),
    });
    expect(sourceColumns({ ...SOURCE, contract: contract("index") }).map((c) => c.key)).not.toContain("words");
    const patternOnly = contractColumns({ ...contract("index"), link_pattern });
    expect(patternOnly.map((c) => c.key)).toEqual(["link_pattern"]);
  });

  // Fails when a running backfill of a source's profile shows no progress while the server
  // sends none of the sync's, or hides the sync's own progress.
  it("read a running backfill's counts while the server sends no progress", () => {
    const derivation = { profile_version: 3, state: "backfill", done: 1200, total: 5000 };
    expect(text({ ...SOURCE, derivation }).progress).toBe("Re-deriving 1,200 / 5,000");
    expect(text({ ...SOURCE, derivation: { ...derivation, state: "catch_up" } }).progress).toBe(
      "Re-deriving 1,200 / 5,000",
    );
    expect(
      text({
        ...SOURCE,
        derivation,
        progress: { engine: "native", documents_done: 1200, documents_total_estimate: 3000, listing_ended_at: "" },
      }).progress,
    ).toBe("1,200 of ~3,000 documents so far");
    expect(text({ ...SOURCE, derivation: { ...derivation, state: "current" } }).progress).toBe("—");
    expect(text({ ...SOURCE, derivation: { ...derivation, state: "cancelled" } }).progress).toBe("—");
    // A reader not shown the counts gets none.
    expect(text({ ...SOURCE, derivation: { profile_version: 3, state: "backfill", done: 0, total: 0 } }).progress).toBe(
      "—",
    );
    expect(sourceColumns({ ...SOURCE, derivation }).map((c) => c.key)).toEqual([
      "name",
      "kind",
      "state",
      "mode",
      "progress",
      "who_reads",
      "last_success",
    ]);
  });

  // Fails when a source's progress words count what the caller may not see, say a
  // listing runs once it ended, or leave out the rate the server sends.
  it("word a source's progress as the server shows it", () => {
    expect(progressWords({ engine: "native", items_done: 3, items_total: 12, documents_done: 40 })).toBe(
      "3 of 12 items, 40 documents so far",
    );
    expect(
      progressWords({ engine: "table", documents_done: 5000, listing_ended_at: "2026-03-01T12:30:00+00:00" }),
    ).toBe("5,000 documents");
    // The documents its passes wrote in the last hour follow, once the server sends them.
    expect(
      progressWords({ engine: "table", documents_done: 1200, documents_total_estimate: 3000, rate_per_hour: 1210 }),
    ).toBe("1,200 of ~3,000 documents so far · 1,210/h");
    // A worker's listing counts the pages it committed, in the words the CLI prints.
    expect(progressWords({ engine: "table", documents_done: 40, pages_listed: 2, rate_per_hour: 1210 })).toBe(
      "40 documents, 2 pages so far · 1,210/h",
    );
    expect(progressWords({ engine: "table", documents_done: 1200, rate_per_hour: null })).toBe(
      "1,200 documents so far",
    );
    // A source whose counts the reader is not shown: no figure, whatever the answer holds.
    expect(progressWords({ engine: "native", scope: "admitted", documents_done: 7, rate_per_hour: 12 })).toBe("—");
    expect(progressWords({ engine: "native", scope: "admitted", documents_done: null })).toBe("—");
    // Nothing listed yet.
    expect(progressWords({ engine: "worker" })).toBe("—");
  });

  // Fails when the passes after a finished listing, which list only what changed, read as
  // the source's documents, or their writes leave the words.
  it("word a finished listing by its own documents while later passes write", () => {
    const finished = { engine: "table", documents_done: 5000, documents_total_estimate: 5000 };
    expect(progressWords({ ...finished, listing_ended_at: "2026-03-01T12:30:00+00:00", rate_per_hour: 12 })).toBe(
      "5,000 of ~5,000 documents · 12/h",
    );
  });

  // Fails when a count of one reads as plural, which the CLI's words do not.
  it("word a count of one in the singular", () => {
    expect(progressWords({ engine: "table", items_done: 1, items_total: 1, documents_done: 1, pages_listed: 1 })).toBe(
      "1 of 1 item, 1 document, 1 page so far",
    );
    expect(progressWords({ engine: "table", documents_done: 0, documents_total_estimate: 1 })).toBe(
      "0 of ~1 document so far",
    );
  });

  // Fails when a source worker's registration, whose row has no other place for it, does
  // not say how it reads while the server sends no mode.
  it("word a source worker's registration's mode", () => {
    const registration: KnowledgeSource = {
      ...SOURCE,
      kind: "mcp",
      credential_mode: "worker",
      worker: { mode: "live" },
    };
    expect(text(registration).mode).toBe("read live");
  });

  // Fails when a sync that ended in an error counts as the last success.
  it("count the last sync as a success only when it ended without an error", () => {
    const [ok] = sourceColumns(SOURCE).filter((c) => c.key === "last_success");
    expect(ok).toMatchObject({ text: listTimeTitle("2026-01-01T00:10:00Z"), time: "2026-01-01T00:10:00Z" });
    expect(text({ ...SOURCE, sync: { ...SOURCE.sync, status: "failed" } }).last_success).toBe("—");
  });

  it.each([
    ["collection_wide", "Collection-wide"],
    ["owner_only", "Own account"],
    ["current_team_access", "Own account"],
    ["presenters_listed", "Observed"],
    ["unavailable", "Nobody for now"],
    ["toString", "—"],
  ])("word who reads a %s source in a few words", (reader_policy, words) => {
    const access_rule = { reader_policy, reason: "", stores_copy: true, later_matches: false, limits: [] };
    expect(text({ ...SOURCE, access_rule }).who_reads).toBe(words);
  });

  // Fails when a collection-wide source a person acknowledged does not name the readers
  // it counted and when, as the source card does.
  it("word an acknowledged collection-wide source with its readers and date", () => {
    const at = "2026-12-01T09:30:00Z";
    const access_rule = {
      reader_policy: "collection_wide",
      reason: "",
      stores_copy: true,
      later_matches: true,
      limits: [],
      reader_count: 12,
      acknowledged_at: at,
    };
    expect(text({ ...SOURCE, access_rule }).who_reads).toBe(
      `Collection-wide · 12 readers · acknowledged ${listTimeTitle(at)}`,
    );
  });

  // Fails when a reader who administers nothing sees a Rate column the server answers
  // them nothing for, or an admin's row prints "null req/s".
  describe("the Rate column", () => {
    const RATE: KnowledgeSourceRate = {
      state: "ok",
      declared_rps: null,
      learned_rps: null,
      rate_rps: null,
      paused_until: "",
      rate_limited_24h: 0,
    };
    const rate = (over: Partial<KnowledgeSourceRate> | null) => {
      const s = { ...SOURCE, rate: over === null ? null : { ...RATE, ...over } };
      return sourceColumns(s, true).find((c) => c.key === "rate");
    };

    it("is an admin's alone, after the others", () => {
      expect(sourceColumns(SOURCE).map((c) => c.key)).not.toContain("rate");
      expect(
        sourceColumns(SOURCE, true)
          .map((c) => c.label)
          .at(-1),
      ).toBe("Rate");
    });

    it.each<[string, Partial<KnowledgeSourceRate> | null, string]>([
      ["no rate answered", null, "—"],
      ["no budget yet", { state: "unknown", rate_rps: 5 }, "—"],
      ["an ok budget with no rate", {}, "—"],
      ["neither a declared nor a learned rate", { rate_rps: 5 }, "5 req/s (not declared)"],
      ["a declared rate", { declared_rps: 2, rate_rps: 2 }, "2 req/s"],
      ["a learned rate", { declared_rps: 2, learned_rps: 0.8333, rate_rps: 0.8333 }, "0.83 req/s"],
      ["a recent rate limit", { state: "throttled", rate_limited_24h: 3 }, "Throttled · 3 in 24 h"],
    ])("words %s", (_name, over, words) => {
      expect(rate(over)?.text).toBe(words);
    });

    it("names the limit in its tip without calling a documented rate declared", () => {
      expect(rate({ declared_rps: 2, learned_rps: 0.5, rate_rps: 0.5 })?.tip).toBe(
        "Limit 2 req/s; learned 0.5 req/s from rate limits; now 0.5 req/s",
      );
      expect(rate({ rate_rps: 5 })?.tip).toBe("No declared or documented limit; now 5 req/s");
    });

    it("draws a pause's end as the list time of the instant the server named", () => {
      const until = "2026-03-02T12:01:30+00:00";
      expect(rate({ state: "paused", declared_rps: 0.5, paused_until: until })).toMatchObject({
        lead: "Paused until",
        time: until,
        text: `Paused until ${listTimeTitle(until)}`,
        tip: "Limit 0.5 req/s",
      });
    });
  });
});
