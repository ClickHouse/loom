import type { OntologyEntry } from "../../api/structure";

/** A code ref's parts, by the ref grammar: the symbol after the first `#`, the path after the
 *  head's last `:`, and the repository before it (an owner/name in the display form, an id in
 *  the stored form). */
export function refParts(ref: string): { repo: string; path: string; symbol: string } {
  const hash = ref.indexOf("#");
  const head = hash < 0 ? ref : ref.slice(0, hash);
  const colon = head.lastIndexOf(":");
  return { repo: head.slice(0, colon), path: head.slice(colon + 1), symbol: hash < 0 ? "" : ref.slice(hash + 1) };
}

/** The owner/names that name two or more repositories among the listed terms' refs (another
 *  host, a fork): each chip of one shows its repository's id. Read from what the list serves,
 *  `code_refs` beside `code_refs_declared` in the same order, so no repository the reader
 *  cannot read is named. */
export function namesakeRepos(entries: readonly OntologyEntry[]): ReadonlySet<string> {
  const ids = new Map<string, Set<string>>();
  for (const e of entries)
    e.code_refs.forEach((shown, i) => {
      const repo = refParts(shown).repo;
      ids.set(repo, (ids.get(repo) ?? new Set()).add(refParts(e.code_refs_declared[i] ?? "").repo));
    });
  return new Set([...ids].filter(([, of]) => of.size > 1).map(([repo]) => repo));
}

/**
 * One code ref of a term, as static text: not a link, since no page opens a repository file
 * at a symbol, and not a tab stop, since it has no action. The whole ref shows, wrapped, as
 * `repo · path · Symbol`; the separators are hidden from screen readers. A repository whose
 * owner/name another readable repository shares carries its id, in the visible text and so
 * in the accessible name (a `title` reaches a mouse only). Drawn as the outlined Chip.
 */
export function CodeRefChip({ shown, declared, namesake }: { shown: string; declared: string; namesake: boolean }) {
  const { repo, path, symbol } = refParts(shown);
  return (
    <span className="chip chip-outline inline-flex min-h-6 max-w-full flex-wrap items-center border text-left font-mono break-all">
      <span>{namesake ? `${repo} (repo:${refParts(declared).repo})` : repo}</span>
      <span aria-hidden="true">·</span>
      <span>{path}</span>
      {symbol && (
        <>
          <span aria-hidden="true">·</span>
          <span>{symbol}</span>
        </>
      )}
    </span>
  );
}
