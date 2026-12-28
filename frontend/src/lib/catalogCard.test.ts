// A catalogue card in words: each code to its word and title, the clock, spend and probe
// lines, the headline, the summary lines a card takes, and the pages of one read merged.
import { describe, expect, it } from "vitest";
import type { CatalogCard, ExampleResult, KnowledgeCatalogOutput, ProbeView } from "../api/catalog";
import fixture from "../api/catalog.fixture.json";
import {
  adviceWords,
  cardHeadline,
  CLOCK_WORDS,
  clockLine,
  clockLines,
  costLine,
  failureWords,
  hitAt1Line,
  mergeCatalog,
  moveLine,
  probeLines,
  summaryFor,
  tagProblem,
  taggable,
  TIER_WORDS,
  wordItems,
  wordLabels,
  wordLines,
  wordRows,
  wordsOf,
} from "./catalogCard";
import { listTimeTitle } from "./format";
import { ENUMERATION_WORDS } from "./sourceContract";

const ADMIN: KnowledgeCatalogOutput = fixture.admin;
const VIEWER: KnowledgeCatalogOutput = fixture.viewer;
const card = (over: Partial<CatalogCard> = {}): CatalogCard => ({ ...ADMIN.sources[0], ...over });
const probe = (...outcomes: string[]): ProbeView => ({
  ran_at: "2026-12-01T09:30:00Z",
  failing: outcomes.includes("no_hit"),
  examples: outcomes.map((outcome, example) => ({ example, outcome, reason: "", card_rank: null })),
  hit_at_1: null,
});
const asked = (...queries: string[]) =>
  queries.map((query) => ({ query, tags: [], fields: [], expected_call: null, expected_property: null }));

describe("the card's words", () => {
  // Fails when a code has no word or no title, a code this build does not know reads as
  // anything but itself, or a null code shows a label.
  it("gives each tier and clock state a word and a title", () => {
    for (const words of [TIER_WORDS, CLOCK_WORDS])
      for (const [code, w] of Object.entries(words)) {
        expect(w.word, code).not.toBe("");
        expect(w.title, code).not.toBe("");
        expect(w.word, code).not.toBe(code);
      }
    expect(wordsOf(TIER_WORDS, "indexed_mirrored")?.word).toBe("Indexed, per reader");
    expect(wordsOf(CLOCK_WORDS, "withheld")?.word).toBe("Withheld");
    expect(wordsOf(TIER_WORDS, "sampled")).toEqual({ word: "sampled", title: "" });
    expect(wordsOf(TIER_WORDS, "constructor")).toEqual({ word: "constructor", title: "" });
    expect(wordsOf(TIER_WORDS, null)).toBeNull();
    expect(adviceWords("missing_limits")).toBe("Does not say where it stops");
    expect(adviceWords("later_rule")).toBe("later_rule");
  });

  // Fails when the headline joins kind and type into a tag-like code, prints the mode by
  // hand, shows a label for a null tier, or names a state or grade by its code.
  it("builds the headline from words, with no tier label for a null tier", () => {
    const head = cardHeadline(card());
    expect(head).toMatchObject({ name: "runbooks", type: "source", state: "Current" });
    expect(head.kind).not.toContain(":");
    expect(head.mode).toEqual({ word: "rolling (28 days)", title: "rolling(28)" });
    expect(head.tier?.word).toBe("Recent copies");
    expect(head.authority?.word).toBe("Authoritative");
    const none = cardHeadline(card({ quality_tier: null, authority: "unrated" }));
    expect(none.tier).toBeNull();
    expect(none.authority?.word).toBe("Not rated");
  });
});

describe("clockLine", () => {
  // Fails when a line leaves out its state, time or bound, shows a bound for a clock that
  // does not apply or has none, or reads its state as a code.
  it("reads state, time and bound", () => {
    expect(clockLine("Content", { at: "2026-12-01T09:30:00Z", bound_s: 900, state: "behind" })).toEqual({
      label: "Content",
      word: "Behind",
      title: CLOCK_WORDS.behind.title,
      at: "2026-12-01T09:30:00Z",
      applies: true,
      within: "within 15m 0s",
    });
    const na = clockLine("Discoverability", { at: null, bound_s: 600, state: "not_applicable" });
    expect(na).toMatchObject({ word: "Does not apply", applies: false, within: "" });
    expect(clockLine("Content", { at: null, bound_s: 0, state: "current" }).within).toBe("");
  });

  // Fails when the clocks leave their fixed order or a clock the answer leaves out has a line.
  it("lists the clocks the answer carries, in their order", () => {
    expect(clockLines(card().clocks).map((l) => l.label)).toEqual(["Content", "Discoverability", "Deletion"]);
    expect(clockLines(VIEWER.sources[1].clocks).map((l) => l.label)).toEqual(["Content"]);
    expect(clockLines(null)).toEqual([]);
  });
});

describe("the admin lines", () => {
  // Fails when the spend line leaves out a share or rounds a cent away.
  it("words the spend", () => {
    expect(costLine(card().cost_30d!)).toBe("Last 30 days: $0.42 embedding, $0.10 extraction");
  });

  // Fails when an admin does not read each failing example with its question and why, or
  // each missing field, anyone else reads more than the counts, or a passing probe shows a
  // line.
  it("words the probe for an admin and a viewer", () => {
    const examples = asked("Who is on call?", "What broke last week?", "Where is the rota?");
    const both = { probe: probe("ok", "no_hit", "ok"), missing_fields: ["label"], examples };
    expect(probeLines(both, true)).toEqual([
      "Example 2 “What broke last week?”: found nothing",
      "field label is no longer provided",
    ]);
    expect(probeLines(both, false)).toEqual(["1 of 3 examples failed", "1 field no longer provided"]);
    const failing = { probe: probe("no_hit", "no_hit"), missing_fields: [], examples: examples.slice(0, 2) };
    expect(probeLines(failing, true)).toEqual([
      "Example 1 “Who is on call?”: found nothing",
      "Example 2 “What broke last week?”: found nothing",
    ]);
    expect(probeLines(failing, false)).toEqual(["2 of 2 examples failed"]);
    const fields = { probe: probe("ok"), missing_fields: ["label", "state"], examples };
    expect(probeLines(fields, true)).toEqual([
      "field label is no longer provided",
      "field state is no longer provided",
    ]);
    expect(probeLines(fields, false)).toEqual(["2 fields no longer provided"]);
    expect(probeLines({ probe: probe("ok", "unknown"), missing_fields: [], examples }, true)).toEqual([]);
    expect(probeLines({ probe: null, missing_fields: [], examples }, false)).toEqual([]);
  });

  // Fails when a reason reads as a code, the hits an example's property asks for are lost,
  // or a reason a later server adds is hidden.
  it("words why an example failed", () => {
    const [plain] = asked("Who is on call?");
    const two = { ...plain, expected_property: { min_hits: 2, from_source: true, contains: null } };
    expect(failureWords("min_hits", plain)).toBe("found nothing");
    expect(failureWords("min_hits", two)).toBe("found fewer than 2 hits");
    expect(failureWords("", two)).toBe("found nothing");
    expect(failureWords("from_source", plain)).toBe("no hit from this source");
    expect(failureWords("contains", plain)).toBe("no hit contains the text");
    expect(failureWords("call_refused:VALIDATION_FAILED")).toBe("the call was refused: VALIDATION_FAILED");
    expect(failureWords("stale_answer")).toBe("stale_answer");
  });

  // Fails when examples the routing read did not rank are counted, or a probe that ranked
  // none shows a line.
  it("counts the examples that find the card first", () => {
    const ranked = probe("ok", "no_hit", "ok", "unknown");
    ranked.examples = ranked.examples.map((e, i) => ({ ...e, card_rank: [1, 3, null, 1][i] }));
    expect(hitAt1Line(ranked)).toBe("Hit@1 2 of 3");
    expect(hitAt1Line(probe("ok"))).toBe("");
    expect(hitAt1Line(null)).toBe("");
  });

  // Fails when an earlier server's probe, whose examples carry no `card_rank`, counts each
  // example as ranked and none first.
  it("counts no example of a probe that recorded no places", () => {
    const earlier = probe("ok", "ok", "no_hit");
    earlier.examples = earlier.examples.map(({ card_rank: _, ...e }) => e as ExampleResult);
    expect(hitAt1Line(earlier)).toBe("");
  });

  // Fails when a word the source does not declare gets a line, or an admin's reason is lost.
  it("words the capability words the source declares", () => {
    expect(wordLines(card().capabilities)).toEqual([
      `Listing: proven ${listTimeTitle("2026-12-01T09:30:00Z")}`,
      "List changes: declared, not proven (no_report)",
    ]);
    expect(wordLines({ search: { declared: false, proven: false, proven_at: null, reason: "" } })).toEqual([]);
  });

  // Fails when the card, the Library row, the Contract section and a spec's declared words
  // in Worker profiles could print the words in the server's order, which differs from
  // answer to answer, or drop a word this build has no label for.
  it("orders the words by their labels, then a later word under its id", () => {
    const declared = { declared: true, proven: false, proven_at: null, reason: "" };
    const words = { tickets: declared, facets: declared, listing: declared };
    expect(wordLines(words)).toEqual([
      "Listing: declared, not proven",
      "Facets: declared, not proven",
      "tickets: declared, not proven",
    ]);
    const { claimed, unclaimed } = wordRows({ ...words, search: { ...declared, declared: false } });
    expect(claimed.map((row) => row.word)).toEqual(["listing", "facets", "tickets"]);
    expect(unclaimed).toEqual([{ word: "search", label: "Search", view: { ...declared, declared: false } }]);
    expect(wordLabels(["tickets", "facets", "listing"])).toEqual(["Listing", "Facets", "tickets"]);
    expect(wordLabels([])).toEqual([]);
  });

  // Fails when a proven person listing's line on the card leaves out its flag, or its
  // title is not what the flag means.
  it("titles a proven person listing's line with what its flag means", () => {
    const view = { declared: true, proven: true, proven_at: null, reason: "", enumeration_complete: false };
    expect(wordItems({ person_listing: view, listing: { ...view, enumeration_complete: null } })).toEqual([
      { word: "Listing: proven", title: "" },
      {
        word: "Lists only what each person may open: proven · enumeration incomplete",
        title: ENUMERATION_WORDS.incomplete.title,
      },
    ]);
  });
});

describe("moveLine", () => {
  const move = card().mode_advice!.moves[0];

  // Fails when a move's rungs read as codes, an admin's figures are lost, a viewer is told
  // a figure, or a reason this build has no words for reads as anything but itself.
  it("words a move with the figures the answer carries", () => {
    expect(moveLine(move)).toBe(
      "Move documents from rolling (28 days) to live: copies read 0.2 times a week, $6.50 to keep them",
    );
    expect(moveLine(VIEWER.sources[0].mode_advice!.moves[0])).toBe(
      "Move documents from rolling (28 days) to live: copies seldom read, copies cost to keep",
    );
    const cut = { ...move, to: { name: "rolling", days: 28, ttl_s: null }, signals: null };
    expect(
      moveLine({
        ...cut,
        current: { name: "live", days: null, ttl_s: null },
        reasons: ["reads_high", "capped_by_terms", "new_code"],
      }),
    ).toBe("Move documents from live to rolling (28 days): read live often, as far as the terms allow, new_code");
  });
});

describe("the tags", () => {
  // Fails when the dialog lets a tag through that the server refuses, or offers a tag input
  // on an item type the server does not tag.
  it("checks a tag and an item key as the server does", () => {
    expect(tagProblem("team:billing")).toBe("");
    expect(tagProblem("billing")).toBe("A tag is prefix:value, such as team:billing.");
    expect(tagProblem("source:wiki")).toBe("Loom sets source: itself.");
    expect(tagProblem("prop-owner:ann")).toBe("Loom sets prop-owner: itself.");
    expect(taggable("channel:C1")).toBe(true);
    expect(taggable("team:T1")).toBe(true);
    expect(taggable("page:42")).toBe(false);
    expect(taggable("channel")).toBe(false);
  });
});

describe("summaryFor and mergeCatalog", () => {
  // Fails when a card takes another card's line, such as `ns/chat` taking `ns/chat2`'s.
  it("keeps only the lines of its own card", () => {
    const summary = ["ns/chat: follows 500 channels", "ns/chat2: follows 3 channels", "other/chat: follows 1 channel"];
    expect(summaryFor({ namespace: "ns", name: "chat" }, summary)).toEqual(["follows 500 channels"]);
    expect(summaryFor({ namespace: "ns", name: "cha" }, summary)).toEqual([]);
  });

  // Fails when a card a later page continues shows twice, loses the items the later page
  // carried, or the pages' sets and lines are not all kept.
  it("merges a continued card into the one an earlier page served", () => {
    const first = { ...ADMIN, next: { arguments: { cursor: "c2" } } };
    const header = { ...card(), continued: true, items: [{ ...card().items[0], key: "folder:more", name: "More" }] };
    const second = { ...ADMIN, sources: [header], repository_sets: [], ignored_args: ["lint"] };
    const merged = mergeCatalog([first, second]);
    expect(merged.sources.map((c) => c.name)).toEqual(["runbooks", "private-chat"]);
    expect(merged.sources[0].items.map((i) => i.key)).toEqual(["folder:ops", "folder:more"]);
    expect(merged.sources[0].continued).toBeUndefined();
    expect(merged.pushedSets).toHaveLength(2);
    expect(merged.summary).toHaveLength(2);
    expect(merged.lintIgnored).toBe(true);
    expect(mergeCatalog([ADMIN]).lintIgnored).toBe(false);
  });
});
