/** Whether a Markdown file picked in Upload a file names decisions in its frontmatter: an
 *  upload stores frontmatter as text and links no decision, so the dialog says so. */

/** The bytes of a file's start the check reads: the server's frontmatter bound (8,192
 *  bytes, docs/features/knowledge.md) and its two delimiter lines. */
export const FRONTMATTER_HEAD_BYTES = 8_448;

const MARKDOWN_NAME = /\.(md|markdown|mdx)$/i;
const DECISIONS_KEY = /^decisions\s*:/;
// A delimiter line as the server's `section_split.frontmatter_block` reads one: `---` and
// nothing after it but `\r`.
const DELIMITER = /^---\r*$/;

/** A file the extractor reads as Markdown, as `server/core/document_formats.py` names
 *  it: `.md`, `.markdown` or `.mdx`, or the type `text/markdown`. */
export function isMarkdownFile(file: Pick<File, "name" | "type">): boolean {
  return MARKDOWN_NAME.test(file.name) || file.type === "text/markdown";
}

/** Whether `head`, a file's first bytes decoded, opens with a frontmatter (leading BOMs
 *  skipped, a `---` line, closed by a later `---` line inside `head`) that holds a
 *  `decisions:` key at column 0. A line test, not a YAML parse: it decides only whether
 *  the dialog shows its line. */
export function frontmatterNamesDecisions(head: string): boolean {
  const [first, ...lines] = head.replace(/^﻿+/, "").split("\n");
  if (!DELIMITER.test(first)) return false;
  let names = false;
  for (const line of lines) {
    if (DELIMITER.test(line)) return names;
    names ||= DECISIONS_KEY.test(line);
  }
  return false;
}
