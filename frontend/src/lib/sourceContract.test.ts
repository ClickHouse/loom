// A rung prints one way on every surface: the dashboard's text and words are held to the
// vectors the server's and the CLI's tests read, sdk/testdata/rung_text_vectors.json.
import { describe, expect, it } from "vitest";
import type { ContractView, QualificationView, RevisionView, RungView } from "../api/catalog";
import { repositoryText } from "../test/opNames";
import { listTimeTitle } from "./format";
import {
  ENUMERATION_WORDS,
  linkPatternLine,
  qualificationLine,
  qualifyFinished,
  revisionQualified,
  revisionRefusalLine,
  rungAmount,
  rungChoice,
  rungsUpTo,
  rungText,
  rungWords,
  wordLine,
  wordTitle,
} from "./sourceContract";

type Vector = { rung: RungView; text: string; words: string };
// null in a frontend-only checkout, which has no sdk tree.
const vectorText = await repositoryText("sdk", "testdata/rung_text_vectors.json");
const vectors = vectorText === null ? null : (JSON.parse(vectorText) as Vector[]);

describe("rungText and rungWords", () => {
  // Fails when the dashboard prints a rung otherwise than the server and the CLI do.
  it("print every vector's text and words", () => {
    if (vectors === null) return;
    expect(vectors.length).toBeGreaterThan(0);
    for (const { rung, text, words } of vectors) {
      expect(rungText(rung), JSON.stringify(rung)).toBe(text);
      expect(rungWords(rung), JSON.stringify(rung)).toBe(words);
    }
  });

  // Fails when a rung a later server adds prints as anything but its name.
  it("prints an unknown rung as its name", () => {
    const rung = { name: "delegated", days: null, ttl_s: null };
    expect(rungText(rung)).toBe("delegated");
    expect(rungWords(rung)).toBe("delegated");
  });
});

describe("wordLine", () => {
  // Fails when a word's state reads otherwise, or a reason the server did not send shows.
  it("words a capability word's state", () => {
    expect(wordLine("listing", { declared: true, proven: false, proven_at: null, reason: "" })).toBe(
      "declared, not proven",
    );
    expect(wordLine("listing", { declared: false, proven: false, proven_at: null, reason: "" })).toBe("—");
    expect(wordLine("listing", { declared: true, proven: true, proven_at: null, reason: "" })).toBe("proven");
    expect(wordLine("listing", { declared: true, proven: false, proven_at: null, reason: "no_report" })).toBe(
      "declared, not proven (no_report)",
    );
  });
});

describe("wordLine and wordTitle of a proven person listing", () => {
  const proven = { declared: true, proven: true, proven_at: "2026-12-01T09:30:00Z", reason: "" };
  const at = listTimeTitle("2026-12-01T09:30:00Z");

  // Fails when the Catalogue card and the Contract section leave out whether each person's
  // listing is complete, or say it for a listing the server did not flag.
  it("adds whether enumeration is complete, with what it means as the title", () => {
    const complete = { ...proven, enumeration_complete: true };
    const incomplete = { ...proven, enumeration_complete: false };
    expect(wordLine("person_listing", complete)).toBe(`proven ${at} · enumeration complete`);
    expect(wordTitle("person_listing", complete)).toBe(ENUMERATION_WORDS.complete.title);
    expect(wordLine("person_listing", incomplete)).toBe(`proven ${at} · enumeration incomplete`);
    expect(wordTitle("person_listing", incomplete)).toBe(ENUMERATION_WORDS.incomplete.title);
    expect(ENUMERATION_WORDS.complete.title).not.toBe(ENUMERATION_WORDS.incomplete.title);
  });

  // Fails when a flag shows without a proof, on another word, or from an older server's
  // answer that carries none.
  it("says nothing of a flag it was not sent on a proven person listing", () => {
    for (const view of [proven, { ...proven, enumeration_complete: null }]) {
      expect(wordLine("person_listing", view)).toBe(`proven ${at}`);
      expect(wordTitle("person_listing", view)).toBe("");
    }
    const flagged = { ...proven, enumeration_complete: true };
    expect(wordLine("listing", flagged)).toBe(`proven ${at}`);
    expect(wordTitle("listing", flagged)).toBe("");
    const failed = { ...flagged, proven: false, reason: "failed:soundness:listed_denied" };
    expect(wordLine("person_listing", failed)).toBe("declared, not proven (failed:soundness:listed_denied)");
    expect(wordTitle("person_listing", failed)).toBe("");
  });
});

describe("rungChoice, rungsUpTo and rungAmount", () => {
  // Fails when an admin's choice is sent in another shape than the server's RungChoice: a
  // rolling rung without its days, a cache without its time to live, or an amount on any
  // other rung.
  it("builds the choice the server takes", () => {
    expect(rungChoice("", null)).toBeNull();
    expect(rungChoice("rolling", 28)).toEqual({ name: "rolling", days: 28, ttl_s: null });
    expect(rungChoice("cache", 900)).toEqual({ name: "cache", days: null, ttl_s: 900 });
    expect(rungChoice("index", 5)).toEqual({ name: "index", days: null, ttl_s: null });
  });

  // Fails when the choice offers a rung above the ceiling, compares names as strings, or
  // offers anything under a ceiling this build does not know.
  it("offers the rungs up to the ceiling, in the ladder's order", () => {
    expect(rungsUpTo("cache")).toEqual(["none", "live", "cache"]);
    expect(rungsUpTo("index")).toEqual(["none", "live", "cache", "rolling", "index"]);
    expect(rungsUpTo("delegated")).toEqual([]);
  });

  // Fails when a cache may keep a result past the permission lag bound, which the server
  // refuses, or the help names other bounds than the amount takes.
  it("bounds a cache's time to live by the permission lag bound", () => {
    expect(rungAmount("cache", 3600)).toEqual({
      label: "TTL (seconds)",
      min: 60,
      max: 3600,
      help: "60 to 3600 seconds",
    });
    expect(rungAmount("cache", 172_800)).toMatchObject({ max: 86_400, help: "60 to 86400 seconds" });
    expect(rungAmount("rolling", 3600)).toEqual({ label: "Days", min: 1, max: 3650, help: "1 to 3650 days" });
    expect(rungAmount("index", 3600)).toBeNull();
  });
});

describe("linkPatternLine and qualificationLine", () => {
  // Fails when a failed check hides the reason and its fixture, or a check sent without
  // its reason (a failed one, to a reader who is no admin) reads as proven or as not run.
  it("words a link pattern's check", () => {
    const at = "2026-12-01T09:30:00Z";
    expect(
      linkPatternLine({ pattern: "https://wiki.example.com/p/{id}", proven: true, proven_at: at, reason: "" }),
    ).toBe(`Proven ${listTimeTitle(at)}`);
    expect(
      linkPatternLine({
        pattern: "https://wiki.example.com/p/{id}",
        proven: false,
        proven_at: null,
        reason: "link_pattern:no_match (fixture e0/page-2.json)",
      }),
    ).toBe("Failed: link_pattern:no_match (fixture e0/page-2.json)");
    expect(
      linkPatternLine({ pattern: "https://wiki.example.com/p/{id}", proven: false, proven_at: null, reason: "" }),
    ).toBe("Declared, not proven");
  });

  it("words the last report, or its absence", () => {
    const q: QualificationView = {
      stage: "live",
      api_version: "2024-06",
      ran_at: "2026-12-01T09:30:00Z",
      requalify: false,
    };
    expect(qualificationLine(null)).toBe("Not qualified yet");
    expect(qualificationLine(q)).toBe(`Last qualified ${listTimeTitle(q.ran_at)} (live, API version 2024-06)`);
    expect(qualificationLine({ ...q, api_version: "" })).toBe(`Last qualified ${listTimeTitle(q.ran_at)} (live)`);
  });
});

/** A contract whose last report ran at `ran` and whose pending revision is `revision`. */
function contract(ran: string | null, revision: RevisionView | null = null): ContractView {
  return {
    version: 2,
    engine: "worker",
    spec_digest: "a".repeat(64),
    words: {},
    lag_bounds: { content_s: 900, permissions_s: 3600, discoverability_s: 3600, deletion_s: 86400 },
    terms: { storage: "allowed", bounded_days: null, note: "" },
    credential_mode: "service",
    data_sets: [],
    deletion_lag_action: "flag",
    qualification: ran ? { stage: "live", api_version: "", ran_at: ran, requalify: false } : null,
    qualify_requested_at: null,
    link_pattern: null,
    revision,
  };
}

/** A revision of `digest` requested at `asked`, whose report ran at `ran`. */
function revision(digest: string, ran: string | null, asked = "2026-12-01T09:00:00Z"): RevisionView {
  return {
    spec_digest: digest,
    requested_at: asked,
    words: {},
    link_pattern: null,
    qualification: ran ? { stage: "live", api_version: "", ran_at: ran, requalify: false } : null,
    approvable: false,
    refusal: "revision_unqualified",
  };
}

describe("qualifyFinished and revisionQualified", () => {
  const B = "b".repeat(64);
  const C = "c".repeat(64);

  // Fails when a wait ends on the report it started with, or never ends on a new one.
  it("end the source's wait at a new report only", () => {
    expect(qualifyFinished(contract(null), contract("2026-12-01T10:00:00Z"))).toBe(true);
    expect(qualifyFinished(contract("2026-12-01T09:00:00Z"), contract("2026-12-01T10:00:00Z"))).toBe(true);
    expect(qualifyFinished(contract("2026-12-01T09:00:00Z"), contract("2026-12-01T09:00:00Z"))).toBe(false);
    expect(qualifyFinished(contract(null), contract(null))).toBe(false);
    expect(qualifyFinished(contract(null), null)).toBe(false);
  });

  // Fails when a revision's wait ends on another digest's report, on no revision, or on
  // the report it started with; or never ends on its digest's first or newer report.
  it("end a revision's wait at a new report of that digest only", () => {
    const at = "2026-12-01T10:00:00Z";
    expect(revisionQualified(contract(null), contract(null, revision(B, at)), B)).toBe(true);
    expect(revisionQualified(contract(null, revision(B, null)), contract(null, revision(B, at)), B)).toBe(true);
    expect(
      revisionQualified(contract(null, revision(B, "2026-12-01T09:00:00Z")), contract(null, revision(B, at)), B),
    ).toBe(true);
    expect(revisionQualified(contract(null, revision(C, null)), contract(null, revision(C, at)), B)).toBe(false);
    expect(revisionQualified(contract(null), contract(at), B)).toBe(false);
    expect(revisionQualified(contract(null, revision(B, at)), contract(null, revision(B, at)), B)).toBe(false);
  });

  // Fails when a request for a digest asked for before ends its wait on the report the
  // earlier request left, which the server keeps through a request for another digest.
  it("end a revision's wait at a report newer than its request only", () => {
    const first = "2026-12-01T10:00:00Z";
    const asked = "2026-12-01T11:00:00Z";
    const ran = "2026-12-01T11:05:00Z";
    // B qualified at `first`, then C asked for, then B asked for again at `asked`.
    const before = contract(null, revision(C, null, "2026-12-01T10:30:00Z"));
    expect(revisionQualified(before, contract(null, revision(B, first, asked)), B)).toBe(false);
    expect(revisionQualified(before, contract(null, revision(B, ran, asked)), B)).toBe(true);
    expect(revisionQualified(before, contract(null, revision(B, asked, asked)), B)).toBe(true);
  });

  // Fails when a time that cannot be read ends the wait.
  it("does not end a revision's wait on a time that cannot be read", () => {
    const at = "2026-12-01T10:00:00Z";
    expect(revisionQualified(contract(null), contract(null, revision(B, "soon", at)), B)).toBe(false);
    expect(revisionQualified(contract(null), contract(null, revision(B, at, "soon")), B)).toBe(false);
  });
});

describe("revisionRefusalLine", () => {
  // Fails when a refusal the server names reads as another, or an unknown code is dropped.
  it("words each refusal, and a later one as its code", () => {
    expect(revisionRefusalLine("revision_unqualified")).toBe(
      "Not approvable yet: Qualify has not passed under this digest.",
    );
    expect(revisionRefusalLine("link_pattern_failed")).toBe(
      "Not approvable: its link pattern failed the fixture check.",
    );
    expect(revisionRefusalLine("rung_unproven")).toBe(
      "Not approvable: it does not prove a word this source's modes rely on.",
    );
    expect(revisionRefusalLine("spec_mismatch")).toBe("Not approvable: spec_mismatch.");
  });
});
