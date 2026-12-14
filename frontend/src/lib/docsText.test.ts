import { describe, expect, it } from "vitest";
import { DOCS_TEXT, docsText } from "./docsText";

// The dashboard's living-documents strings: each under its catalogue key, filled by name.

const KEYS = [
  "ui.sessions.documents_taken",
  "ui.sessions.inherited",
  "ui.sessions.memory_plugins",
  "ui.sessions.memory_taken",
  "ui.sessions.not_taken",
  "ui.sessions.take_up",
  "ui.sessions.take_up_failed",
  "ui.sessions.take_up_failed_named",
  "ui.sessions.take_up_hint_documents",
  "ui.sessions.take_up_hint_memory",
];

describe("DOCS_TEXT", () => {
  it("holds the catalogue's keys and no empty string", () => {
    expect(Object.keys(DOCS_TEXT).sort()).toEqual(KEYS);
    for (const text of Object.values(DOCS_TEXT)) expect(text.trim()).not.toBe("");
  });

  it("fills a named field and leaves an unnamed one as written", () => {
    expect(docsText("ui.sessions.take_up_failed", { error: "offline" })).toBe("Couldn't take it up: offline");
    expect(docsText("ui.sessions.take_up_failed")).toBe("Couldn't take it up: {error}");
  });
});
