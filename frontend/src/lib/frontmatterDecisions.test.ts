import { describe, expect, it } from "vitest";
import { frontmatterNamesDecisions, isMarkdownFile } from "./frontmatterDecisions";

describe("frontmatterNamesDecisions", () => {
  it("finds a decisions: key at column 0 of a closed frontmatter", () => {
    expect(frontmatterNamesDecisions("---\ndecisions:\n- x\n---\n# Spec")).toBe(true);
    expect(frontmatterNamesDecisions("\uFEFF---\r\ndecisions:\r\n  - x\r\n---\r\n")).toBe(true);
    expect(frontmatterNamesDecisions("---\ntitle: Spec\ndecisions: [x]\n---")).toBe(true);
  });

  it("finds none indented under another key, unclosed in the head, or after the frontmatter", () => {
    expect(frontmatterNamesDecisions("---\nmeta:\n  decisions:\n    - x\n---\n")).toBe(false);
    expect(frontmatterNamesDecisions("---\ndecisions:\n- x\n")).toBe(false);
    expect(frontmatterNamesDecisions("---\ntitle: Spec\n---\ndecisions:\n- x\n")).toBe(false);
    expect(frontmatterNamesDecisions("# Spec\ndecisions:\n")).toBe(false);
  });

  it("reads only the delimiters the server reads: no `...` line, no trailing space", () => {
    expect(frontmatterNamesDecisions("---\ndecisions:\n  - decision:3f9a0c2e7b1d4a55\n...\n# Spec")).toBe(false);
    expect(frontmatterNamesDecisions("--- \ndecisions:\n- x\n---\n")).toBe(false);
    expect(frontmatterNamesDecisions("---\ndecisions:\n- x\n--- \n")).toBe(false);
  });
});

describe("isMarkdownFile", () => {
  it("reads the extractor's Markdown names and type", () => {
    expect(isMarkdownFile({ name: "spec.md", type: "" })).toBe(true);
    expect(isMarkdownFile({ name: "SPEC.MDX", type: "" })).toBe(true);
    expect(isMarkdownFile({ name: "spec", type: "text/markdown" })).toBe(true);
    expect(isMarkdownFile({ name: "notes.txt", type: "text/plain" })).toBe(false);
  });
});
