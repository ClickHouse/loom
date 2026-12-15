// The rows of Compare: the files the compared runs changed or declared, one row a file.
import type { RunGetResponse } from "../../api";

/** The most runs one comparison holds. */
export const COMPARE_MAX = 4;

export const COMPARE_LETTERS = ["A", "B", "C", "D"] as const;
export type CompareLetter = (typeof COMPARE_LETTERS)[number];

/** One compared run: its column letter, its address and what run.get answered for it. */
export interface CompareRun {
  key: string;
  letter: CompareLetter;
  namespace: string;
  runId: string;
  detail: RunGetResponse | null;
  error: unknown;
}

export type PathCell = "edited" | "declared" | "";

export interface PathRow {
  path: string;
  /** One cell a run, in the runs' order. */
  cells: PathCell[];
  /** The letter of the one run that has the path, when the paths of two or more runs are
   *  known. */
  onlyIn: string | null;
}

/** Each path a run reported, "declared" when the run declared it, else "edited": its path
 *  intents, and its symbol intents by the file that defines them. Radius rows are other
 *  runs' files, never this run's. */
function pathsOf(detail: RunGetResponse | null): Map<string, PathCell> {
  const paths = new Map<string, PathCell>();
  for (const i of detail?.intents ?? []) {
    if (i.kind === "radius" || !i.path) continue;
    if (i.source === "declared") paths.set(i.path, "declared");
    else if (!paths.has(i.path)) paths.set(i.path, "edited");
  }
  return paths;
}

/** Every path of the runs, sorted by code unit, with each run's cell. A run whose paths are
 *  not known (its read failed, or its server sends no intents) has none, and no path is
 *  marked as only in another run for its sake. */
export function comparePaths(runs: readonly CompareRun[]): PathRow[] {
  const each = runs.map((r) => pathsOf(r.detail));
  const known = runs.filter((r) => r.detail?.intents !== undefined).length;
  const all = [...new Set(each.flatMap((m) => [...m.keys()]))].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  return all.map((path) => {
    const cells = each.map((m) => m.get(path) ?? "");
    const holders = runs.filter((_, i) => cells[i] !== "");
    return { path, cells, onlyIn: known >= 2 && holders.length === 1 ? holders[0].letter : null };
  });
}
