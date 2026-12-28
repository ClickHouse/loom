import { type AppliedFile, starterOf } from "../../api/structure";
import { docsText, shortCommit } from "../../lib/docsText";

const FILE_SOURCE = "file:";

/** A `file:<label>[@<commit>]` source as its label and commit ("" for none); null for any
 *  other source and for `file:` alone, a file applied with no label. */
function fileSource(source: string | undefined): { label: string; commit: string } | null {
  if (!source?.startsWith(FILE_SOURCE) || source === FILE_SOURCE) return null;
  const label = source.slice(FILE_SOURCE.length);
  // A commit is hex after the last `@`; a label may hold an `@` of its own.
  const at = label.lastIndexOf("@");
  const commit = at > 0 ? label.slice(at + 1) : "";
  return /^[0-9a-f]{7,40}$/.test(commit) ? { label: label.slice(0, at), commit } : { label, commit: "" };
}

/** Whether an applied file manages a term: `files` holds the label the term's `source`
 *  names, at any commit. False for `file:` alone, which records no file. */
export function fileManages(source: string | undefined, files: readonly AppliedFile[]): boolean {
  const named = fileSource(source);
  return named !== null && files.some((f) => f.source === named.label);
}

/** Where a file or a starter last set the term, as its row says it; "" for a term no file
 *  or starter set. A file's line names who applied it when `files` records that commit;
 *  for an earlier commit, a label with no commit or `file:` alone, the row's last change
 *  says who. */
export function sourceLine(source: string | undefined, files: readonly AppliedFile[] = []): string {
  if (!source) return "";
  const starter = starterOf(source);
  if (starter !== null) return docsText("ui.structure.source_starter", { starter });
  if (source === FILE_SOURCE) return docsText("ui.structure.source_file_unnamed");
  const named = fileSource(source);
  if (!named) return "";
  // `files` keeps a label's latest apply alone, and an apply writes only the terms it changes:
  // only a commit tells that the latest apply is the version that set this term.
  const applied = named.commit ? files.find((f) => f.source === named.label && f.commit === named.commit) : undefined;
  const by = applied?.by ?? "";
  const key = named.commit ? (by ? "source_file_at_by" : "source_file_at") : "source_file";
  return docsText(`ui.structure.${key}`, { source: named.label, commit: shortCommit(named.commit), by });
}
