import { describe, expect, it } from "vitest";
import { COMMIT_CHARS, DOCS_TEXT, type DocsTextKey, docsText, linkedName, shortCommit } from "./docsText";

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

// The `ui.links.*` group §B.10 indexes: Built from and Built into, Properties, Replaced by,
// the Replaces dialog and the Library's property filters, each with its wording.
const LINKS: Record<string, string> = {
  "ui.links.built_from": "Built from",
  "ui.links.built_into": "Built into",
  "ui.links.row": "{name} · revision {revision}",
  "ui.links.state.live": "Current",
  "ui.links.state.revised": "Revised to {n}",
  "ui.links.state.deleted": "Deleted",
  "ui.links.state.gone": "No longer available",
  "ui.links.state.returned": "Back to the text used",
  "ui.links.state.unreadable": "A source you can't read",
  "ui.links.into_revised": "Built from an older revision",
  "ui.links.from_empty": "Not built from other documents.",
  "ui.links.into_empty": "Nothing here was built from this document.",
  "ui.links.into_unread": "What was built from this document could not be read.",
  "ui.links.into_more": "and more",
  "ui.links.view_source": "View source",
  "ui.links.properties": "Properties",
  "ui.links.property": "Property",
  "ui.links.value": "Value",
  "ui.links.properties_empty": "No frontmatter properties.",
  "ui.links.properties_skipped": "Stored; not served as properties: {skipped}.",
  "ui.links.replaced_by": "Replaced by {title}",
  "ui.links.replaced_by_unreadable": "Replaced by a document you can't read",
  "ui.links.replaces": "Replaces…",
  "ui.links.replaces_title": "Documents this one replaces",
  "ui.links.replaces_text": "Readers of a document this one replaces are sent here, and its stale marks close.",
  "ui.links.replaces_frontmatter": "set in this document's frontmatter",
  "ui.links.replaces_deleted": "deleted",
  "ui.links.replaces_unreadable": "A document you can't read",
  "ui.links.replaces_locked":
    "This document replaces one you can't read: only someone who can read it can change the list.",
  "ui.links.replaces_address": "Document address",
  "ui.links.replaces_hint": "An address in this namespace, or knowledge:<namespace>/<address>.",
  "ui.links.replaces_add": "Add",
  "ui.links.replaces_remove": "Remove {name}",
  "ui.links.replaces_max": "At most {n} documents.",
  "ui.links.replaces_unknown": "No document you can write is at this address.",
  "ui.links.replaces_saved": "Saved the documents this one replaces.",
  "ui.links.save": "Save",
  "ui.links.filter_add": "Filter by property",
  "ui.links.filter_chip": "{key}: {value}",
  "ui.links.filter_max": "At most {n} property filters.",
  "ui.links.hide_replaced": "Hide replaced",
  "ui.links.none": "No document here matches these filters.",
};

// The `ui.review.*` group: a place's Agent drafts and protected prefixes, a collection's
// Document rules dialog, a document's protection and the Protected filter, each with its wording.
const REVIEW: Record<string, string> = {
  "ui.review.agent_drafts": "Agent drafts (documents)",
  "ui.review.agent_drafts_off": "Off",
  "ui.review.agent_drafts_on": "Agent drafts",
  "ui.review.agent_drafts_hint":
    "Agent edits to existing documents wait for a person. New documents an agent creates publish at once unless a protected prefix covers them or they replace an existing document; agent deletes, moves and metadata edits are refused. The repository mirror and source sync are exempt. Protected documents refuse agents even when drafts are on. Standard and My coding agent tokens count as agents; sign-in, loom login and --user-token count as people, and an agent that can run commands as a person acts as that person. Keep pages agents maintain in a namespace without Agent drafts.",
  "ui.review.single_user_hint": "On this single-user server only MCP calls count as agents.",
  "ui.review.sign_in_off": "Sign-in is off on this server, so document review would not hold.",
  "ui.review.not_a_person": "Only a person changes document rules. Sign in as a person.",
  "ui.review.drafts_on": "With Agent drafts on:",
  "ui.review.drafts_on_held":
    "An agent's edit of a published document waits as a draft until a person publishes or rejects it.",
  "ui.review.drafts_on_readers": "Readers keep getting the published revision meanwhile.",
  "ui.review.drafts_on_refused": "Agents cannot delete, move or retag published documents here.",
  "ui.review.prefixes": "Protected prefixes",
  "ui.review.prefixes_hint":
    "Agents cannot create or change a document whose address starts with one of these, now or later; a person still can.",
  "ui.review.prefixes_none": "No protected prefixes.",
  "ui.review.prefix_all": "every document here",
  "ui.review.prefix_set_by": "set by {name}",
  "ui.review.prefix_set_by_day": "set by {name}, {day}",
  "ui.review.prefix_remove": "Remove {prefix}",
  "ui.review.prefix_add": "Add a prefix",
  "ui.review.prefix_held": "That prefix is protected already.",
  "ui.review.prefix_too_long": "A prefix holds at most {n} characters.",
  "ui.review.prefixes_max": "At most {n} prefixes.",
  "ui.review.protect_all_here": "Protect every document here",
  "ui.review.remove": "Remove",
  "ui.review.add": "Add",
  "ui.review.saved": "Document rules saved",
  "ui.review.rules_unknown": "This server does not set document rules yet.",
  "ui.review.dialog_title": "Document rules · {collection}",
  "ui.review.loading": "Loading document rules",
  "ui.review.one_collection": "Applies to this collection only.",
  "ui.review.no_reminder": "No weekly reminder covers a collection; its drafts are counted on the Review rail.",
  "ui.review.children": "Collections inside it",
  "ui.review.children_none": "None.",
  "ui.review.summary_drafts": "Agent drafts on",
  "ui.review.summary_prefixes": "{n} protected prefixes",
  "ui.review.summary_prefixes_one": "1 protected prefix",
  "ui.review.summary_none": "No document rules",
  "ui.review.lacks": "lacks these rules",
  "ui.review.not_administered": "you do not administer this collection",
  "ui.review.apply": "Apply to child collections",
  "ui.review.apply_adds":
    "Adds these protected prefixes and Agent drafts to each collection inside it that you administer; nothing they hold is removed.",
  "ui.review.apply_skipped": "{name}: skipped, you do not administer it",
  "ui.review.apply_done": "{name}: applied",
  "ui.review.apply_held": "{name}: holds these rules already",
  "ui.review.failed": "{name}: {reason}",
  "ui.review.not_served": "This server does not set a collection's document rules yet.",
  "ui.review.menu_rules": "Document rules…",
  "ui.review.menu_protect_all": "Protect every document…",
  "ui.review.protected_by": "Protected by {name}",
  "ui.review.protected_by_day": "Protected by {name}, {day}",
  "ui.review.protected_under": "Under {prefix} (protected)",
  "ui.review.protected_all": "Every document here is protected",
  "ui.review.remove_protection": "Remove protection",
  "ui.review.protect": "Protect",
  "ui.review.protect_selected": "Protect…",
  "ui.review.protect_title": "Protect {n} documents?",
  "ui.review.protect_title_one": "Protect 1 document?",
  "ui.review.protect_text": "Agents cannot change or delete these documents; a person still can.",
  "ui.review.protect_repo_skipped":
    "{n} repository documents are skipped: they are read-only here already; protect their files in the repository.",
  "ui.review.protect_repo_skipped_one":
    "1 repository document is skipped: it is read-only here already; protect its file in the repository.",
  "ui.review.protect_already": "{n} of them are protected already.",
  "ui.review.protect_collection_title": "Protect every document in {collection}?",
  "ui.review.protect_collection_text":
    "Agents cannot create or change any document in {collection}, now and later; a person still can.",
  "ui.review.protect_not_covered": "Not covered: the collections inside it ({collections}). Each takes its own rules.",
  "ui.review.protected_collection": "Every document in {collection} is protected",
  "ui.review.protected_done": "Protected {n} documents",
  "ui.review.protected_done_one": "Protected 1 document",
  "ui.review.protected_only": "Protected only",
  "ui.review.protected_only_hint": "Only the documents an agent cannot change",
  "ui.review.protected_ignored": "The Protected filter is not available on this deployment yet.",
  "ui.review.none_protected": "None of the selected documents was protected one by one.",
  "ui.review.remove_failed": "Couldn't remove protection from {name}",
  "ui.review.removed": "Removed protection from {n} documents",
  "ui.review.removed_one": "Removed protection from 1 document",
  "ui.review.tree_prefixes": "Protects documents from agents",
  "ui.review.tree_prefixes_named": "{place} protects documents from agents",
  "ui.review.tree_drafts": "Agent edits wait as drafts",
  "ui.review.tree_drafts_named": "In {place}, agent edits wait as drafts",
};

describe("DOCS_TEXT", () => {
  it("holds every catalogue row of this dashboard with its template", () => {
    const served = Object.fromEntries(Object.keys(CATALOGUE).map((k) => [k, DOCS_TEXT[k as DocsTextKey]]));
    expect(served).toEqual(CATALOGUE);
  });

  it("holds the ui.links group, each key with its wording and no key past it", () => {
    const served = Object.fromEntries(Object.entries(DOCS_TEXT).filter(([k]) => k.startsWith("ui.links.")));
    expect(served).toEqual(LINKS);
  });

  it("holds the ui.review group, each key with its wording and no key past it", () => {
    const served = Object.fromEntries(Object.entries(DOCS_TEXT).filter(([k]) => k.startsWith("ui.review.")));
    expect(served).toEqual(REVIEW);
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

describe("linkedName", () => {
  it("is the title, else the address, with its namespace when that is another", () => {
    expect(linkedName({ namespace: "team", source_uri: "a.md", title: "A" }, "team")).toBe("A");
    expect(linkedName({ namespace: "team", source_uri: "a.md" }, "team")).toBe("a.md");
    expect(linkedName({ namespace: "legal", source_uri: "a.md" }, "team")).toBe("legal/a.md");
  });
});
