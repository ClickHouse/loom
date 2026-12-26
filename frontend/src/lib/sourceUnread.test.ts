import { describe, expect, it } from "vitest";
import { UNREAD_REASON_WORDS, allRead, keptOutLine, reasonWords, unreadLines } from "./sourceUnread";

describe("sourceUnread", () => {
  it("words every reason and shows an unknown id as itself", () => {
    for (const [reason, words] of Object.entries(UNREAD_REASON_WORDS)) expect(reasonWords(reason)).toBe(words);
    expect(reasonWords("later_reason")).toBe("later_reason");
  });

  it("lines the counted reasons as sent, then the uncounted ones with no count", () => {
    const lines = unreadLines({ listing_id: "p", at: "", counts: { excluded: 2 }, uncounted: ["acl_stale"] });
    expect(lines).toEqual([
      { reason: "excluded", words: "excluded by a rule", count: 2 },
      { reason: "acl_stale", words: "stale access", count: null },
    ]);
    expect(lines.reduce((n, l) => n + (l.count ?? 0), 0)).toBe(2);
  });

  it("reads all read only with nothing counted, uncounted or sampled", () => {
    expect(allRead({ listing_id: "p", at: "", counts: {} })).toBe(true);
    expect(allRead({ listing_id: "p", at: "", counts: {}, uncounted: ["acl_stale"] })).toBe(false);
    expect(allRead({ listing_id: "p", at: "", counts: {}, items: [{ reason: "excluded" }] })).toBe(false);
    // A record only platform admins are shown never reads as all read.
    expect(allRead({ listing_id: "", at: "", counts: {}, private_only: true })).toBe(false);
  });

  it("words a keep-out line with no title or address", () => {
    expect(
      keptOutLine({ reason: "excluded", entry_id: "sx_1", created_at: "2026-03-04T00:00:00+00:00", count: 3 }),
    ).toBe("Kept out by a person erasure: entry sx_1, 2026-03-04, 3 documents");
  });
});
