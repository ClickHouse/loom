import { describe, expect, it } from "vitest";
import { ORIGIN_WORDS } from "../lib/decisionWords";

// The decision surfaces name every origin: none keeps copy that names a chat product or only
// meetings and chats, which would tell a reader of an email or issue decision it is not theirs.

const SOURCES = import.meta.glob<string>(
  [
    "../views/admin/DiscussionReview.tsx",
    "../views/admin/ReviewQueue.tsx",
    "../lib/decisionWords.ts",
    "../components/DecisionTrust.tsx",
    "../components/DecisionReviewActions.tsx",
    "../views/assistant/cards/WorklistBody.tsx",
  ],
  { query: "?raw", import: "default", eager: true },
);
const NARROW = [/meeting or chat/i, /meeting and chat/i, /meetings and chat/i, /slack/i];

describe("decision copy", () => {
  it("names no chat product and no meetings-and-chat-only scope", () => {
    expect(Object.keys(SOURCES)).toHaveLength(6);
    const found = Object.entries(SOURCES).flatMap(([path, text]) =>
      text
        .split("\n")
        .flatMap((line, i) => (NARROW.some((re) => re.test(line)) ? [`${path}:${i + 1}: ${line.trim()}`] : [])),
    );
    expect(found).toEqual([]);
  });

  it("words every origin with a badge, an item line and an item chip", () => {
    for (const origin of ["meeting", "chat", "email", "issue", "document"] as const) {
      const w = ORIGIN_WORDS[origin];
      expect(w.badge).toMatch(/^From an? /);
      expect(w.item).toMatch(/^this /);
      expect(w.one).toMatch(/^One /);
      expect(w.markWrong).toContain(`in ${origin === "meeting" ? "this transcript" : w.item}.`);
    }
  });
});
