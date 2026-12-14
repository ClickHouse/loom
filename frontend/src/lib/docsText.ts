/** Every string the dashboard's living-documents views compose, under its catalogue key.
 *  Notes the server renders (`MarkOut.note`, `cannot_check_note`, `CheckStateOut.note`,
 *  `reason_text`, a finding's `detail` and `remedy`, a place's `detail`, a `skipped`
 *  reason) are printed as served and never rebuilt here. A `{name}` is filled by
 *  `docsText`. */
export const DOCS_TEXT = {
  // InYourSessions: what taking a namespace or a collection up gives the caller's sessions.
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
  // The trust word of a Library row, worst first, joined " · ".
  "ui.trust.possibly_stale": "Possibly stale ({n})",
  "ui.trust.code_changed_body": "Code changed (body) ({n})",
  "ui.trust.code_moved": "Code moved ({n})",
  "ui.trust.not_checked": "Not checked: {reason_text}",
  // One mark's class.
  "ui.label.possibly_stale": "Possibly stale",
  "ui.label.code_changed_body": "Code changed (body)",
  "ui.label.code_moved": "Code moved",
  "ui.label.back": "Code back to anchored text",
  "ui.label.back_source": "Source back to the revision it was built from",
  // The jump list and the callouts of the document view.
  "ui.callout.jump": "{trust_words}",
  "ui.callout.jump_back": "Code back to anchored text ({n})",
  "ui.callout.view_change": "View change",
  "ui.callout.still_accurate": "Still accurate",
  "ui.callout.update_anchor": "Update or remove the anchor",
  "ui.callout.ignore_missing": "Ignore the missing anchors",
  "ui.callout.fix_repository": "Fix in {repo}: {repo_path}",
  "ui.callout.fix_source": "Fix in {source_name}",
  "ui.callout.upload": "Upload a new revision",
  "ui.callout.replace": "Replace…",
  "ui.callout.confirm_back": "Confirm all back to anchored text ({n})",
  "ui.callout.document_level": "Whole document",
  "ui.callout.more": "+{n} more",
  "ui.callout.commit": "Commit {c}",
  "ui.callout.commits": "Commits {first} to {c}",
  "ui.callout.by": "by {author}",
  "ui.ignore.text": "Loom stops marking this section for these anchors until their declaration changes:",
  "ui.still_accurate.parts": "This confirms every open part of the mark:",
  "ui.still_accurate.text": "Records that this section still holds after the change. It records no stewardship review.",
  "ui.still_accurate.note": "Why it still holds (required)",
  "ui.still_accurate.note_required": "Write why the section still holds.",
  "ui.still_accurate.done": "Marked as still accurate.",
  "ui.still_accurate.reload": "Reload the document",
  "ui.still_accurate.sections": "These sections:",
  "ui.still_accurate.done_many": "Documents confirmed: {n}.",
  "ui.still_accurate.failed_some": "Documents not confirmed: {n}. {reason}",
  // After a text write, the anchor warnings the server answered, each as served.
  "ui.write.anchor_warnings": "Stored with anchor warnings: {warnings}.",
  // An anchor's or a part's state, and a part's change kind.
  "ui.state.fresh": "Current",
  "ui.state.moved": "Moved",
  "ui.state.changed": "Changed",
  "ui.state.missing": "Missing",
  "ui.state.pending": "Waiting for a check",
  "ui.state.unresolved": "Not resolved",
  "ui.state.returned": "Back to anchored text",
  "ui.state.revised": "Source revised",
  "ui.state.deleted": "Source deleted",
  "ui.state.gone": "Source unavailable",
  "ui.change.signature": "signature change",
  "ui.change.body": "body change",
  "ui.channel.frontmatter": "Frontmatter",
  "ui.channel.inline": "Inline",
  "ui.channel.automatic": "Automatic",
  // The Library's filters and their empty views.
  "ui.filter.mine": "Mine to act on",
  "ui.mine.empty": "Nothing here is yours to act on; set stewards with Stewardship…",
  "ui.mine.stewardship": "Stewardship…",
  "ui.not_supported": "This server does not support {field}; nothing was listed.",
  "ui.not_supported_write": "This server does not support {field}; nothing was changed.",
  // One field of a save that stored the others.
  "ui.not_saved_write": "{field} was not saved: this server does not support it.",
  "ui.stale.none": "No section is marked in the places listed.",
  // Open outdated reports on the document view.
  "ui.reports.title": "Open outdated reports ({n})",
  "ui.reports.title_mine": "Your open outdated reports ({n})",
  "ui.reports.row": "{reporter}, {age}: {state}",
  // The Repositories card.
  "ui.repo.confirm_commit": "Still accurate for every moved section of this commit",
  "ui.repo.enable": "Turn on repository documents",
  "ui.repo.ask_admin": "Ask an admin of {repo} to turn on repository documents.",
  "ui.repo.documents": "Documents",
  "ui.repo.anchor_warnings": "Anchor warnings: {n}",
  "ui.repo.no_documents": "No Markdown file of this repository is a document yet.",
  "ui.repo.stale_title": "Possibly stale, by commit",
  "ui.repo.source_group": "Built from a source",
  "ui.repo.no_commit_group": "Commit not shown",
  "ui.repo.none_stale": "No section that describes this repository is marked.",
  "ui.repo.others": "Left out, needs writer: {names}",
  "ui.repo.none_writable": "None of these documents is one you can write.",
  // The worklist's kind of sections with an open mark, and Stewardship's count of them.
  "ui.worklist.stale_section": "Possibly stale sections",
  "ui.worklist.open_section": "Open {section} of {uri} in the Library",
  "ui.stewardship.open_marks": "Open marks: {n}",
  "ui.trend.title": "Open marks, last 30 days",
  "ui.trend.table": "As a table",
  "ui.trend.day": "Day",
  "ui.trend.open": "Open",
  "ui.trend.raised": "Raised",
  "ui.trend.cleared": "Cleared",
  // Who closed a mark.
  "ui.actor.person": "{name} (person)",
  "ui.actor.agent": "{name} (agent)",
  "ui.actor.cli": "{name} (person, via CLI)",
  "ui.actor.cli_unattended": "{name} (person, via CLI, unattended)",
  // Stale history: how each episode closed.
  "ui.history.title": "Stale history",
  "ui.history.more": "Older episodes are not shown.",
  "ui.history.empty": "No section of this document was marked.",
  "ui.history.unread": "The stale history could not be read.",
  "ui.history.opened": "Opened",
  "ui.history.closed": "Closed",
  "ui.history.open": "Still open",
  "ui.history.text_changed": "Text changed in revision {revision}",
  "ui.history.anchor_changed": "Anchor changed",
  "ui.history.auto_anchors_off": "Automatic anchors turned off",
  "ui.history.confirmed": "Confirmed",
  "ui.history.replaced": "Replaced",
  "ui.history.section_removed": "Section removed",
  "ui.history.document_deleted": "Document deleted",
  "ui.history.source_dropped": "Source no longer named",
  "ui.history.rebuilt": "Rebuilt from its source",
  "ui.history.moved": "Document moved",
  "ui.history.scope_changed": "Repository no longer named",
  "ui.history.interrupted": "Closed when its check stopped",
  // The Covers panel.
  "ui.covers.title": "Covers",
  "ui.covers.auto_anchors": "Automatic anchors for this document",
  "ui.covers.auto_anchors_hint":
    "Names this document writes as code become anchors where its repository and namespace allow them.",
  "ui.covers.tracks": "tracks code changes since {c}",
  "ui.covers.glob": "coverage only: marks only when nothing matches",
  "ui.covers.file_no_names": "coverage only (no names cited)",
  "ui.covers.excluded": "coverage only (excluded path)",
  "ui.covers.auto_off": "(automatic anchors off: {off_by})",
  "ui.covers.hidden": "code details hidden",
  "ui.covers.updating": "Anchors are being updated",
  "ui.covers.warnings": "Anchor warnings",
  "ui.covers.empty":
    "This document has no anchors. Anchor it with frontmatter (`paths:`, `covers:`), a `<!-- loom:covers … -->` line, or a backticked name in a document with a repository. Give it a repository with `loom-repo:` frontmatter or this namespace's Documents here describe repository. Coding sessions' hooks offer documents in the repository's code namespace and in namespaces people take up.",
  "ui.covers.off_by.repository": "the repository",
  "ui.covers.off_by.excluded_path": "an excluded path",
  "ui.covers.off_by.namespace": "this namespace",
  "ui.covers.off_by.document": "this document",
  "ui.covers.off_by.frontmatter": "its frontmatter",
  // Settings: the namespace's document rules and the repository's Markdown form.
  "ui.settings.group": "Documents",
  "ui.settings.auto_anchors": "Automatic anchors",
  "ui.settings.auto_anchors_hint": "Names written as code in this namespace's documents become anchors.",
  "ui.settings.document_repo": "Documents here describe repository",
  "ui.settings.none": "None",
  "ui.settings.exclusions": "The repository leaves these documents out of automatic anchors:",
  "ui.settings.repo_auto_anchors_hint": "Names written as code in the documents this repository scopes become anchors.",
  "ui.settings.excluded_paths": "Excluded paths",
  "ui.settings.excluded_paths_hint": "One glob per line, at most 20. Their documents' explicit anchors still hold.",
  "ui.settings.excluded_too_many": "At most 20 globs.",
  "ui.settings.body_marks": "Body-only code changes",
  "ui.settings.body_demote": "Demote",
  "ui.settings.body_label": "Label: listed and labelled, not demoted",
  // A shared source's repository, in the source dialog.
  "ui.source.repo": "Repository its documents describe",
  "ui.source.repo_hint":
    "Each document the source writes is tagged with this repository, so names it writes as code become anchors there.",
  // DocsCovering: the document sections that describe a file or a symbol of a repository.
  "ui.covering.title_file": "Docs covering this file",
  "ui.covering.title_symbol": "Docs covering {name}",
  "ui.covering.loading": "Loading the covering sections",
  "ui.covering.empty_file":
    "No document section covers this file. A section covers code through `paths:` frontmatter, a `<!-- loom:covers … -->` line or a backticked name.",
  "ui.covering.empty_symbol":
    "No document section describes {name}. A section describes a symbol through a `#Name` anchor in its frontmatter or a `<!-- loom:covers … -->` line, or a backticked name.",
  "ui.covering.anchor.symbol": "describes {name}",
  "ui.covering.anchor.file": "covers {path}",
  "ui.covering.anchor.glob": "covers {declared}",
  "ui.covering.not_in_hook": "Not in coding sessions: {reason}",
  "ui.covering.reason.not_taken_up": "not taken up",
  "ui.covering.reason.host_loaded": "loaded by the agent already",
  "ui.covering.reason.glob_without_prefix": "glob without a folder",
  "ui.covering.show_all": "Show all ({n})",
  "ui.covering.nearest": "The nearest {n} of {total} covering sections.",
  "ui.covering.failed": "Couldn't load the covering sections: {error}",
  "ui.covering.retry": "Retry",
  "ui.covering.not_supported": "This server does not support Docs covering.",
  // Built from and Built into, Properties, Replaced by, the Replaces dialog and the
  // Library's property filters.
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
  // After a text write: the frontmatter values not served as properties, each `key: why`.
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
  // Library › Checks: the document check of the namespace shown.
  "ui.checks.button": "Checks",
  "ui.checks.title": "Document checks",
  "ui.checks.section.links": "Links and anchors",
  "ui.checks.section.repositories": "Repositories",
  "ui.checks.section.content": "Content",
  "ui.checks.label.anchor_broken": "Broken anchors",
  "ui.checks.label.anchor_invalid": "Unusable anchors",
  "ui.checks.label.document_link_broken": "Broken document links",
  "ui.checks.label.derived_from_gone": "Sources gone",
  "ui.checks.label.anchor_precision_low": "Low flag precision",
  "ui.checks.label.near_duplicate_sections": "Near-duplicate sections",
  "ui.checks.label.document_over_budget": "Documents over budget",
  "ui.checks.label.section_over_budget": "Sections over budget",
  "ui.checks.found": "{n} found",
  "ui.checks.clean": "Checked, none found",
  "ui.checks.not_checked": "Not checked: {reason}",
  "ui.checks.not_served": "this server does not run this check",
  "ui.checks.what_to_do": "What to do: {remedy}",
  "ui.checks.group": "Group {n}",
  "ui.checks.boilerplate": "Shared boilerplate (not counted)",
  "ui.checks.low": "{repo}: {value} {share} of {closed}",
  "ui.checks.leave_out": "Leave out of content checks",
  "ui.checks.left_out": "Left out of content checks.",
  "ui.checks.leave_out_failed": "Couldn't leave {uri} out of content checks",
  "ui.checks.leave_out_not_applied": "This server does not support check: {uri} was not left out of content checks.",
  "ui.checks.empty": "No check findings in {namespace}.",
  "ui.checks.error": "Couldn't run the document checks: {message}",
  "ui.checks.more_error": "Couldn't load more: {message}",
  // The repository card's line: one check of the trunk code namespace, on click.
  "ui.checks.repo_button": "Check documents",
  "ui.checks.repo_found": "{n} check findings in repository documents",
  "ui.checks.repo_found_one": "1 check finding in repository documents",
  "ui.checks.repo_not_run": "{n} checks not run",
  "ui.checks.repo_not_run_one": "1 check not run",
  "ui.checks.open_library": "Open in Library",
  "ui.checks.switched": "Switched to {namespace}",
  // Dialog words.
  "ui.dialog.cancel": "Cancel",
  "ui.dialog.load_more": "Load more",
} as const;

export type DocsTextKey = keyof typeof DOCS_TEXT;

/** The string under `key`, each `{name}` replaced by `fields[name]`. */
export function docsText(key: DocsTextKey, fields: Record<string, string> = {}): string {
  return DOCS_TEXT[key].replace(/\{(\w+)\}/g, (whole, name: string) => fields[name] ?? whole);
}

/** How many hex characters of a commit every surface prints. */
export const COMMIT_CHARS = 12;

/** A commit as every surface prints it. */
export const shortCommit = (c: string) => c.slice(0, COMMIT_CHARS);

/** A linked document as every surface names it: its title, else its address, with its
 *  namespace when that is not the page's, as the server's sentences name it. */
export function linkedName(doc: { namespace?: string; source_uri?: string; title?: string }, pageNs: string): string {
  if (doc.title) return doc.title;
  const uri = doc.source_uri ?? "";
  return doc.namespace && doc.namespace !== pageNs ? `${doc.namespace}/${uri}` : uri;
}
