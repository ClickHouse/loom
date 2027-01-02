import type { MemoryHistoryEntry } from "../api/admin";

/** The versions before `history[idx]` of the same memory, newest first: a namespace-wide
 * history interleaves several writers' rows of the key. */
export function earlierVersions(history: MemoryHistoryEntry[], idx: number): MemoryHistoryEntry[] {
  const id = history[idx]?.memory_id;
  return history.slice(idx + 1).filter((o) => o.memory_id === id);
}

/** Whether the history lists `h` without its text: a redacted version, one it withholds,
 * or one whose value its read found no row of (no value and no hash). Such a version
 * carries no attested hash, no lock reason, and none of the tags `leftOutWithoutText`
 * names. */
export function listedWithoutText(h: MemoryHistoryEntry): boolean {
  return !!h.redacted_at || !!h.withheld || (h.value == null && !h.content_sha256);
}

// The tags the history leaves out of a version it lists without its text, each compared in
// lower case as the server compares them: a set-aside's note and the labels a write sets
// from the text, which hold their prefix anywhere (`curation._ABOUT_THE_TEXT`), and, of a
// key with a `high` version, the people tags, which start with theirs
// (`decision_schema.PEOPLE_FAMILY`).
const ABOUT_THE_TEXT = ["set-aside-note:", "sensitivity:", "attribute:"];
const PEOPLE = ["decision:owner:", "decision:maker:"];
const leftOutWithoutText = (tag: string) => {
  const low = tag.toLowerCase();
  return ABOUT_THE_TEXT.some((p) => low.includes(p)) || PEOPLE.some((p) => low.startsWith(p));
};

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

function setDiff(now: readonly string[] | undefined, before: readonly string[] | undefined) {
  const a = new Set(now ?? []);
  const b = new Set(before ?? []);
  return { added: [...a].filter((x) => !b.has(x)), removed: [...b].filter((x) => !a.has(x)) };
}

/** What a version changed besides its value, against the versions before it (`earlier`,
 * newest first): the reason a version that reads like its predecessor is in the history. */
export function historyChange(h: MemoryHistoryEntry, earlier: MemoryHistoryEntry[]): string[] {
  const prev = earlier[0];
  if (!prev) return [];
  const out: string[] = [];

  const status = h.status ?? "active";
  const conflicts = setDiff(h.conflict_with, prev.conflict_with);
  if (status !== (prev.status ?? "active")) {
    const n = h.conflict_with?.length ?? 0;
    out.push(
      status === "conflicted" && n ? `marked conflicted · ${plural(n, "memory", "memories")}` : `status ${status}`,
    );
  } else if (conflicts.added.length || conflicts.removed.length) {
    const parts = [];
    if (conflicts.added.length) parts.push(`+${plural(conflicts.added.length, "memory", "memories")}`);
    if (conflicts.removed.length) parts.push(`−${plural(conflicts.removed.length, "memory", "memories")}`);
    out.push(`conflicts ${parts.join(" ")}`);
  }

  // Beside a version listed without its text, a lock reason or a tag the history leaves
  // out there that one side lacks is one it does not list: nothing says it changed.
  const unlisted = listedWithoutText(h) || listedWithoutText(prev);
  const compared = (all: readonly string[] | undefined) =>
    unlisted ? all?.filter((t) => !leftOutWithoutText(t)) : all;
  const tags = setDiff(compared(h.tags), compared(prev.tags));
  if (tags.added.length || tags.removed.length) {
    out.push(["tags", ...tags.added.map((t) => `+${t}`), ...tags.removed.map((t) => `−${t}`)].join(" "));
  }

  const by = h.verified_by ? ` by ${h.verified_by}` : "";
  // A revision of an attested text carries no hash, so a new hash is one that differs
  // from the nearest one before it: a revision that restores the attested text carries
  // that text's hash again, and nobody attested again.
  const attested = h.verified_sha256;
  const attestedBefore = earlier.find((o) => o.verified_sha256)?.verified_sha256;
  if (!!h.verified_at !== !!prev.verified_at) {
    out.push(h.verified_at ? `verified${by}` : "verification revoked");
  } else if (
    h.verified_at &&
    (h.verified_by !== prev.verified_by ||
      h.verified_at !== prev.verified_at ||
      (!!attested && !!attestedBefore && attested !== attestedBefore))
  ) {
    out.push(`re-verified${by}`);
  }

  const mode = h.lock_mode || "";
  if (mode !== (prev.lock_mode || "")) {
    out.push(mode ? `locked ${mode}` : "unlocked");
  } else if (mode && (h.lock_until ?? null) !== (prev.lock_until ?? null)) {
    const longer = !h.lock_until || (!!prev.lock_until && h.lock_until > prev.lock_until);
    out.push(longer ? (h.lock_until ? "lock extended" : "lock extended indefinitely") : "lock shortened");
  } else if (mode && !unlisted && (h.lock_reason || "") !== (prev.lock_reason || "")) {
    out.push("lock updated");
  }

  if (!!h.pinned !== !!prev.pinned) out.push(h.pinned ? "pinned" : "unpinned");
  if (h.confidence !== undefined && prev.confidence !== undefined && h.confidence !== prev.confidence) {
    out.push(`confidence ${prev.confidence} → ${h.confidence}`);
  }
  if (prev.tombstoned_at && !h.tombstoned_at) out.push("restored");

  // A stored change none of the above reads: say so, not nothing. Two redacted versions
  // carry the marker's hash whatever their texts were, so nothing says the text stayed.
  if (!out.length && !unlisted && h.content_sha256 && h.content_sha256 === prev.content_sha256) {
    out.push("metadata updated");
  }
  return out;
}
