import { describe, expect, it } from "vitest";
import {
  deletedForGoodCount,
  letBackInRuleConfirm,
  ruleCountLine,
  ruleLabel,
  stopDeletionBody,
  storeStill,
  type RuleOut,
  type RulePreview,
} from "./knowledgeSources";
import {
  occurrenceWindow,
  previewLines,
  removeRuleLine,
  returnsAtNextSync,
  returnsNowLine,
  RULE_CHOICES,
  ruleRemovalLine,
  rulesInOrder,
} from "./sourceRules";

const RULE = (over: Partial<RuleOut> = {}): RuleOut => ({
  rule_id: "r_14",
  kind: "title_contains",
  value: { text: "[privileged]" },
  note: "",
  created_by: "ana@acme.com",
  created_at: "2026-12-03T10:00:00Z",
  removed: 2,
  excluded: 0,
  unchecked: 0,
  pending_change: "",
  ...over,
});

describe("a rule in words", () => {
  // Fails when a kind is worded unlike the SDK's `rules list`, or a document rule without a
  // note shows nothing where its address should be.
  it("words each kind as the CLI does", () => {
    expect(ruleLabel(RULE())).toBe("Title contains '[privileged]'");
    expect(ruleLabel(RULE({ kind: "participant", value: { email: "ana@acme.com" } }))).toBe("Attended by ana@acme.com");
    expect(ruleLabel(RULE({ kind: "meeting", value: { meeting_id: "84512345678" } }))).toBe("Meeting 84512345678");
    expect(
      ruleLabel(
        RULE({
          kind: "occurrence",
          value: { meeting_id: "84512345678", date: "2026-12-20", timezone: "Europe/Berlin" },
        }),
      ),
    ).toBe("Meeting 84512345678 on Dec 20, 2026 (Europe/Berlin)");
    expect(ruleLabel(RULE({ kind: "thread", value: { channel_id: "C0123", thread_ts: "1701234567.123456" } }))).toBe(
      "Thread C0123 1701234567.123456",
    );
    expect(ruleLabel(RULE({ kind: "document", value: { address: "zoom/a" }, note: "Board prep" }))).toBe("Board prep");
    expect(ruleLabel(RULE({ kind: "document", value: { address: "zoom/a" } }))).toBe("zoom/a");
    expect(ruleLabel(RULE({ kind: "unreadable", value: {} }))).toBe("A rule Loom couldn't read");
  });

  // Fails when a count reads wrongly at one or at zero.
  it("counts rules and what they deleted", () => {
    expect(ruleCountLine(1)).toBe("1 exclusion rule");
    expect(ruleCountLine(3)).toBe("3 exclusion rules");
    expect(deletedForGoodCount(2)).toBe("2 deleted for good");
    expect(deletedForGoodCount(0)).toBe("nothing deleted yet");
  });

  // Fails when a store is worded unlike the CLI, or a document rule's removal promises its
  // document back whatever the store holds.
  it("words the store a rule's matches come back from", () => {
    expect(storeStill("recording")).toEqual({
      it: "Zoom still lists it (last 30 days)",
      that: "that Zoom still lists (last 30 days)",
    });
    expect(storeStill("gdrive").it).toBe("Drive still has it");
    expect(letBackInRuleConfirm("Board prep", "board-calls", "recording")).toEqual({
      title: "Let 'Board prep' back in?",
      message:
        "It was deleted for good. board-calls reads it again at its next sync if Zoom still lists it (last 30 days), and mines its decisions again if mining is on.",
      confirmLabel: "Let back in",
    });
  });

  // Fails when a rule's pending change is said to bring retention back.
  it("stopping a rule's change removes the rule", () => {
    expect(stopDeletionBody({ cause: "rule:r_14", previous: null })).toBe(
      "The rule is removed, and nothing is deleted.",
    );
    expect(stopDeletionBody({ cause: "rule", previous: null })).toBe("The rule is removed, and nothing is deleted.");
  });
});

describe("the Exclusion rules section's words", () => {
  // Fails when Add a rule offers a kind the server refuses on a source kind, or a document
  // rule, which is added from the Library.
  it("offers each source kind the rules the server takes, without a document rule", () => {
    expect(Object.fromEntries(Object.entries(RULE_CHOICES).map(([k, v]) => [k, v.map((c) => c.kind)]))).toEqual({
      recording: ["title_contains", "participant", "meeting", "occurrence"],
      gdrive: ["title_contains", "participant"],
      notion: ["title_contains"],
      linear: ["title_contains"],
    });
  });

  // Fails when rules leave number order (r_9 before r_14).
  it("orders rules by number", () => {
    expect(rulesInOrder([RULE({ rule_id: "r_14" }), RULE({ rule_id: "r_9" })]).map((r) => r.rule_id)).toEqual([
      "r_9",
      "r_14",
    ]);
  });

  // Fails when a preview's counts or warnings are left out or worded for another kind.
  it("words a preview's matches, unchecked items and warnings", () => {
    const preview: RulePreview = {
      index: 0,
      rule_id: "",
      kind: "participant",
      matches: 640,
      partial: 0,
      sample: [],
      unchecked: { count: 3, reason: "no_participant_data" },
      warnings: ["name_only", "over_half"],
      meeting_id: "",
    };
    expect(previewLines(preview, "recording", { kind: "participant", value: { speaker_name: "Ben" } })).toEqual([
      "Matches 640 stored transcripts.",
      "3 have no attendee data, so this rule can't match them. They stay in Loom. Add a title rule or exclude them one by one.",
      "Matches anyone shown as 'Ben'. Use an email to match one person.",
      "This rule matches 640 stored transcripts, more than half of those stored. Check that it is not too broad.",
    ]);
    expect(
      previewLines({ ...preview, matches: 0, warnings: [], unchecked: { count: 0, reason: "" } }, "gdrive", {
        kind: "title_contains",
        value: { text: "draft" },
      }),
    ).toEqual(["Matches no stored document."]);
  });

  // Fails when a removal's words name another kind's items or store, or a lower bound reads
  // as exact.
  it("words what removing a rule brings back", () => {
    expect(ruleRemovalLine(RULE({ removed: 1 }), "gdrive")).toBe(
      "Removing it: new documents with this title will be read again. The document it removed was deleted for good; it comes back only if Drive still has it.",
    );
    expect(removeRuleLine(RULE(), "recording")).toBe(
      "Meetings titled '[privileged]' will be read and mined again from the next sync.",
    );
    expect(returnsNowLine(500, false, "recording")).toBe(
      "At least 500 that Zoom still lists (last 30 days) come back now.",
    );
    expect(returnsNowLine(0, true, "recording")).toBe("");
    expect(returnsNowLine(1, true, "gdrive")).toBe("1 that Drive still has comes back now.");
    expect(returnsAtNextSync(1, true)).toBe("1 item these rules excluded comes back at the next sync.");
    expect(returnsAtNextSync(3, false)).toBe("At least 3 items these rules excluded come back at the next sync.");
  });

  // Fails when one message's day is worded as theirs.
  it("words one message too far into its day in the singular", () => {
    const preview: RulePreview = {
      index: 0,
      rule_id: "",
      kind: "title_contains",
      matches: 0,
      partial: 0,
      sample: [],
      unchecked: { count: 1, reason: "text_not_read" },
      warnings: [],
      meeting_id: "",
    };
    expect(previewLines(preview, "slack", { kind: "title_contains", value: { text: "draft" } })[1]).toBe(
      "1 message is too far into its day for this preview to read; Loom checks it at the next sync.",
    );
  });

  // Fails when the window is not the zone's midnight to midnight in UTC, or a day or zone
  // that does not read shows a window.
  it("reads an occurrence's day in its zone as a UTC window", () => {
    expect(occurrenceWindow("2026-12-20", "Europe/Berlin")).toBe("2026-12-19 23:00 to 2026-12-20 23:00 UTC");
    expect(occurrenceWindow("2026-03-29", "Europe/Berlin")).toBe("2026-03-28 23:00 to 2026-03-29 22:00 UTC");
    expect(occurrenceWindow("2026-12-20", "UTC")).toBe("2026-12-20 00:00 to 2026-12-21 00:00 UTC");
    expect(occurrenceWindow("2026-02-30", "UTC")).toBe("");
    expect(occurrenceWindow("2026-12-20", "Mars/Olympus")).toBe("");
  });
});
