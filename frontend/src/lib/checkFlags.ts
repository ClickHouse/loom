import type { DecisionCheckFlag } from "../api";

// A meeting decision's check flags as people read them: one chip per marked text, its
// category from the flag that is not a near-term match ("Russia · name · may be 'Rusk'"),
// and the quote's flagged spans, each in a wrapper a chip names. Agent text and the CLI
// print the same grouping as `Check …` lines.

/** The flags on one text, whitespace and case aside. */
export interface FlagGroup {
  key: string;
  flags: DecisionCheckFlag[];
  /** The flag that names the category: the first that is no near-term match. */
  lead: DecisionCheckFlag;
  /** A near-term flag's glossary term; '' without one. */
  suggestion: string;
  /** A person confirmed or edited the decision at its current content. */
  reviewed: boolean;
  /** Where to listen, as the server serves the first flag's; '' with no offset. */
  offsetText: string;
}

/** A flagged span of a quote's words, in the wrapper `id` its chips name. */
export interface FlagSpan {
  start: number;
  end: number;
  flags: DecisionCheckFlag[];
  id: string;
}

function textKey(text: string): string {
  return text.split(/\s+/).filter(Boolean).join(" ").toLowerCase();
}

/** The flags grouped by their text, in the order the server serves them. */
export function flagGroups(flags: DecisionCheckFlag[]): FlagGroup[] {
  const groups = new Map<string, DecisionCheckFlag[]>();
  for (const f of flags) {
    const key = textKey(f.text);
    groups.set(key, [...(groups.get(key) ?? []), f]);
  }
  return [...groups].map(([key, on]) => ({
    key,
    flags: on,
    lead: on.find((f) => f.category !== "term_near") ?? on[0],
    suggestion: on.find((f) => f.category === "term_near")?.suggestion ?? "",
    reviewed: on.every((f) => f.reviewed),
    offsetText: on[0].offset_text ?? "",
  }));
}

/** "number", "name" or "term": a near-term flag reads as a term. */
export function categoryWord(flag: DecisionCheckFlag): string {
  return flag.category === "term_near" ? "term" : flag.category;
}

/** "18 · number", "Russia · name · may be 'Rusk'". */
export function chipLabel(g: FlagGroup): string {
  const parts = [g.lead.text, categoryWord(g.lead)];
  if (g.suggestion) parts.push(`may be '${g.suggestion}'`);
  return parts.join(" · ");
}

/** The words a flagged span's hidden note says: "check flag: number", with ", may be Rusk"
 *  when a flag on it names a suggestion. */
export function flagNote(flags: DecisionCheckFlag[]): string {
  const kind = flags[0] ? categoryWord(flags[0]) : "word";
  const suggestion = flags.find((f) => f.suggestion)?.suggestion;
  return `check flag: ${kind}${suggestion ? `, may be ${suggestion}` : ""}`;
}

/** The flagged spans of quote `quoteIndex`'s words (`length` code points), by start, an
 *  overlapping span dropped, each in the wrapper `flag-<memory_id>-<n>`. */
export function flagSpans(memoryId: string, flags: DecisionCheckFlag[], length: number, quoteIndex = 0): FlagSpan[] {
  const on = flags.filter((f) => f.field === "quote" && f.quote_index === quoteIndex);
  const spans: FlagSpan[] = [];
  let at = 0;
  const starts = [...new Map(on.map((f) => [`${f.char_start}:${f.char_end}`, f])).values()]
    .filter((f) => f.char_start < f.char_end && f.char_end <= length)
    .sort((a, b) => a.char_start - b.char_start);
  for (const f of starts) {
    if (f.char_start < at) continue;
    spans.push({
      start: f.char_start,
      end: f.char_end,
      flags: on.filter((g) => g.char_start === f.char_start && g.char_end === f.char_end),
      id: `flag-${memoryId}-${spans.length}`,
    });
    at = f.char_end;
  }
  return spans;
}

/** The span on screen that holds one of the group's flags; undefined when none does. */
export function spanOf(g: FlagGroup, spans: FlagSpan[]): FlagSpan | undefined {
  return spans.find((s) => s.flags.some((f) => g.flags.includes(f)));
}
