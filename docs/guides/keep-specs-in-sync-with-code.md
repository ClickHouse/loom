---
title: Keep spec-kit and OpenSpec specs from going stale after the code changes
description: ClickHouse Loom marks a spec section when a trunk commit changes the code that section names.
---

# Keep spec-kit and OpenSpec specs from going stale after the code changes

ClickHouse Loom marks a spec section when a trunk commit changes the code that section names, and every read of that section says so. Index the repository and turn its Markdown into documents so files under `specs/` and `openspec/` come from the mirror you already have, with no second source to set up.

Teams hit this "after many code changes many of the files are simply outdated", and ask "How are you maintaining spec document as it evolves?" The cost they name is "specs drifting and needing constant rewrites". ClickHouse Loom does not rewrite the spec. It marks the section and shows that mark on the read.

Spec-kit task lists and OpenSpec files are plain Markdown documents. ClickHouse Loom has no separate handling for those task lists.

## Turn the repository's Markdown into documents

`code.repo.set_documents` is off by default. On, the ingest pass keeps one document for each Markdown file the option selects. It reads the files from the mirror the code index already holds, so the option needs no second clone, credential or reader. The default `paths` glob is `**/*.md`, which selects `specs/` and `openspec/` with every other Markdown file.

```bash
curl -fsS -X POST "$LOOM_BASE_URL/v1/code.repo.set_documents" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"acme","namespace":"code-widgets","enabled":true}'
```

[Markdown files as documents](../features/code-index/repositories.md#markdown-files-as-documents). A plan committed only on a feature branch is not read until that branch merges. [Why a plan is not a document](../features/plans-and-handoffs.md#why-a-plan-is-not-a-document).

## Make a spec name its code

In a document tied to a repository, a backticked name that resolves to one definition becomes an anchor. You can also name the code yourself:

- a symbol or file anchor, such as `src/billing.py#charge`
- frontmatter `paths`, `globs` or `covers`
- an inline marker on its own line under a heading:

```markdown
<!-- loom:covers src/billing.py#charge -->
```

The anchor worker (`LOOM_CODE_DOC_ANCHORS_ENABLED`, on by default) marks the section when a trunk commit changes, moves or deletes that code. [Keep engineering docs in sync with code](keep-docs-in-sync-with-code.md).

## What the agent sees

A `knowledge.search` or `loom_search` hit carries:

| Field                | What it says                                                                                                |
| -------------------- | ----------------------------------------------------------------------------------------------------------- |
| `code_state`         | `fresh`, `moved`, `changed`, `unresolved`, `missing`, or `unknown` when the repository could not be checked |
| `code_changed_since` | The newest commit that changed or removed the section's code                                                |
| `stale_note`         | One sentence on what changed, from which commit, and where to update the text                               |

`knowledge.get` and the pre-edit file hook carry the same state. [Living documents](../features/living-documents.md).

## List stale specs, then confirm a section that still holds

```bash
loom docs stale --repo acme/widgets
loom docs covering specs/billing.md
```

`knowledge.covering` answers the sections that describe one file or one symbol. The dashboard stale list is the same set. When the code change does not make the section wrong, confirm it instead of rewriting it:

```bash
loom docs confirm specs/billing.md --repo widgets --section 'Charge' \
  --seen a1b2c3d4e5f6 --note "charge still rejects a zero amount"
```

Over HTTP or MCP, `knowledge.update_metadata` with `confirm` does the same. Never confirm a section your own unmerged branch changes. [Review and confirm](keep-docs-in-sync-with-code.md#review-confirm-and-check-stale-docs-from-the-terminal-or-ci).

## Plans and specs

A plan of unfinished work belongs in a session brief, not in a document that stays searchable after the branch merges. Specs that should stay attached to the code stay documents. [Plans and handoffs](../features/plans-and-handoffs.md).

## What it does not do yet

ClickHouse Loom does not treat a spec-kit task list differently from any other Markdown file. It does not rewrite a stale section. An uncommitted edit, or a commit that has not reached the indexed trunk, leaves the mark as it was.

## Related

- [Keep engineering docs in sync with code](keep-docs-in-sync-with-code.md)
- [Living documents](../features/living-documents.md)
- [Plans and handoffs](../features/plans-and-handoffs.md)
