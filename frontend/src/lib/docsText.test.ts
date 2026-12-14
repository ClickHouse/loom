import { describe, expect, it } from "vitest";
import { COMMIT_CHARS, DOCS_TEXT, type DocsTextKey, docsText, shortCommit } from "./docsText";

// The rows whose wording the living-documents views and Take it up in the namespace and
// collection views must keep exactly, each with its template. A key a view needs beyond
// them is worded where that view is.
const CATALOGUE: Record<string, string> = {
  "ui.sessions.memory_taken": "In your sessions: its guide and pinned memories at session start.",
  "ui.sessions.memory_plugins":
    "With the Loom coding plugins: its file rules and the documents that cover a file you read or edit.",
  "ui.sessions.documents_taken":
    "In your sessions: with the Loom coding plugins, its documents that cover a file you read or edit.",
  "ui.sessions.not_taken": "Not in your sessions.",
  "ui.sessions.inherited": "Not in this token's sessions: the person who made the token takes it up.",
  "ui.sessions.take_up": "Take it up",
  "ui.sessions.take_up_hint_memory":
    "Its guide and pinned memories at session start, and its file rules and covering documents in the coding plugins' file hook",
  "ui.sessions.take_up_hint_documents":
    "The coding plugins' file hook offers its documents that cover a file you read or edit.",
  "ui.sessions.take_up_failed": "Couldn't take it up: {error}",
  "ui.sessions.take_up_failed_named": "Couldn't take {namespace} up",
  "ui.trust.possibly_stale": "Possibly stale ({n})",
  "ui.trust.code_changed_body": "Code changed (body) ({n})",
  "ui.trust.code_moved": "Code moved ({n})",
  "ui.trust.not_checked": "Not checked: {reason_text}",
  "ui.label.possibly_stale": "Possibly stale",
  "ui.label.code_changed_body": "Code changed (body)",
  "ui.label.code_moved": "Code moved",
  "ui.label.back": "Code back to anchored text",
  "ui.label.back_source": "Source back to the revision it was built from",
  "ui.callout.jump": "{trust_words}",
  "ui.callout.jump_back": "Code back to anchored text ({n})",
  "ui.callout.view_change": "View change",
  "ui.callout.still_accurate": "Still accurate",
  "ui.callout.update_anchor": "Update or remove the anchor",
  "ui.callout.ignore_missing": "Ignore the missing anchors",
  "ui.ignore.text": "Loom stops marking this section for these anchors until their declaration changes:",
  "ui.still_accurate.parts": "This confirms every open part of the mark:",
  "ui.callout.fix_repository": "Fix in {repo}: {repo_path}",
  "ui.callout.fix_source": "Fix in {source_name}",
  "ui.callout.upload": "Upload a new revision",
  "ui.callout.replace": "Replace…",
  "ui.callout.confirm_back": "Confirm all back to anchored text ({n})",
  "ui.still_accurate.text": "Records that this section still holds after the change. It records no stewardship review.",
  "ui.mine.empty": "Nothing here is yours to act on; set stewards with Stewardship…",
  "ui.not_supported": "This server does not support {field}; nothing was listed.",
  "ui.reports.title": "Open outdated reports ({n})",
  "ui.reports.title_mine": "Your open outdated reports ({n})",
  "ui.reports.row": "{reporter}, {age}: {state}",
  "ui.repo.confirm_commit": "Still accurate for every moved section of this commit",
  "ui.repo.enable": "Turn on repository documents",
  "ui.repo.ask_admin": "Ask an admin of {repo} to turn on repository documents.",
  "ui.actor.person": "{name} (person)",
  "ui.actor.agent": "{name} (agent)",
  "ui.actor.cli": "{name} (person, via CLI)",
  "ui.actor.cli_unattended": "{name} (person, via CLI, unattended)",
  "ui.covering.empty_file":
    "No document section covers this file. A section covers code through `paths:` frontmatter, a `<!-- loom:covers … -->` line or a backticked name.",
  "ui.covering.reason.not_taken_up": "not taken up",
  "ui.covering.reason.host_loaded": "loaded by the agent already",
  "ui.covering.reason.glob_without_prefix": "glob without a folder",
  "ui.covering.not_supported": "This server does not support Docs covering.",
};

describe("DOCS_TEXT", () => {
  it("holds every catalogue row of this dashboard with its template", () => {
    const served = Object.fromEntries(Object.keys(CATALOGUE).map((k) => [k, DOCS_TEXT[k as DocsTextKey]]));
    expect(served).toEqual(CATALOGUE);
  });

  it("holds no row of a later change", () => {
    expect(Object.keys(DOCS_TEXT)).not.toContain("ui.callout.review_draft");
  });

  it("words every key under ui. with a non-empty template", () => {
    for (const [key, template] of Object.entries(DOCS_TEXT)) {
      expect(key).toMatch(/^ui(\.[a-z_]+)+$/);
      expect(template.trim()).not.toBe("");
    }
  });
});

describe("docsText", () => {
  it("fills each named field and leaves a field it was not given as written", () => {
    expect(docsText("ui.callout.fix_repository", { repo: "acme/api", repo_path: "docs/a.md" })).toBe(
      "Fix in acme/api: docs/a.md",
    );
    expect(docsText("ui.trust.possibly_stale")).toBe("Possibly stale ({n})");
    expect(docsText("ui.covering.title_symbol", { name: "Invoice.total" })).toBe("Docs covering Invoice.total");
  });

  it("prints a commit at the length every surface prints", () => {
    expect(COMMIT_CHARS).toBe(12);
    expect(shortCommit("0123456789abcdef0123")).toBe("0123456789ab");
  });
});
