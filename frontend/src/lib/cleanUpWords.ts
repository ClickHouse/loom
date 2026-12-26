// The words of Memories → Clean up, each sentence in one place.
import type { CleanUpAction, CleanUpGroup, CleanUpResult } from "../api/cleanUp";
import { memories } from "./bulkChangeWords";
import { parseChTime } from "./chTime";
import { fmtInt } from "./format";

export const CLEAN_UP = "Clean up";
export const CLEAN_UP_ABSENT = "Clean up is not available on this deployment yet.";
export const KEEP_LINE = "To keep a memory, open it and press Verify.";
export const NOTHING = "Nothing to clean up.";
export const NONE = "None";
export const UNREAD = "Could not be read. Try again.";

/** Each group's heading, which is also the reason its changes are recorded under. */
export const GROUP_TITLE: Record<CleanUpGroup, string> = {
  misleading: "Misleading",
  unused: "No use reported",
  not_served: "Not served",
};
/** The group's memories, for a loader and a failed read. */
export const GROUP_THINGS: Record<CleanUpGroup, string> = {
  misleading: "misleading memories",
  unused: "memories with no use reported",
  not_served: "memories not served",
};

// "6 January", as the server's reasons write a day, whatever the reader's locale.
const DAY = { day: "numeric", month: "long" } as const;
const localDay = new Intl.DateTimeFormat("en-GB", DAY);
const utcDay = new Intl.DateTimeFormat("en-GB", { ...DAY, timeZone: "UTC" });
const utcDayAndYear = new Intl.DateTimeFormat("en-GB", { ...DAY, year: "numeric", timeZone: "UTC" });

const DAY_MS = 86_400_000;

/** A UTC day (`2026-11-03`) in words, and with its year once that day has come round again;
 *  a value that is not a day as sent. */
function dayOf(day: string): string {
  const at = parseChTime(day);
  if (!at) return day;
  return (Date.now() - at.getTime() >= 365 * DAY_MS ? utcDayAndYear : utcDay).format(at);
}

/** Why a group that needs 90 days of kept reads is not judged; `since` is "" where the
 *  server keeps none. */
export const readsKept = (since: string) =>
  `This needs 90 days of kept reads. Loom ${since ? `has kept reads since ${dayOf(since)}` : "keeps none"}.`;
export const lastServed = (day: string) => `Last served ${dayOf(day)}`;
/** Under the rows of a group whose report lists fewer than it holds. */
export const LISTED_FIRST = "This report lists the first 1,000. The next one is ready within 10 minutes.";
export const notListed = (key: string) => `${key} is no longer on this list.`;

export const selectAll = (n: number) => `Select all ${fmtInt(n)} shown`;
export const NOTHING_SELECTED = "Select memories first.";
export const NARROWED =
  "This token is narrowed to one user or session, and this needs one that reads the whole namespace.";
export const LOWERED = "Confidence lowered";

const RESTORE_DAYS = 14;
const restoreUntil = (n: number) =>
  `You can restore ${n === 1 ? "it" : "them"} until ${localDay.format(Date.now() + RESTORE_DAYS * DAY_MS)} from Memories > Recently deleted.`;

interface ActionWords {
  /** The button, with the number of memories selected. */
  button: (n: number) => string;
  confirm: (n: number) => { title: string; message: string; confirmLabel: string };
  /** What the action did, for the memories it changed. */
  did: (n: number) => string;
  failed: string;
}

export const ACTION_WORDS: Record<CleanUpAction, ActionWords> = {
  expire: {
    button: (n) => (n === 0 ? "Expire memories" : `Expire ${memories(n)}`),
    confirm: (n) => ({
      title: `Expire ${memories(n)}?`,
      message: `${n === 1 ? "It leaves" : "They leave"} search and recall now. ${restoreUntil(n)}`,
      confirmLabel: "Expire",
    }),
    did: (n) => (n === 0 ? "Expired 0 memories." : `Expired ${memories(n)}. ${restoreUntil(n)}`),
    failed: "Expire failed",
  },
  demote: {
    button: () => "Lower confidence",
    confirm: (n) => ({
      title: `Lower the confidence of ${memories(n)}?`,
      message:
        n === 1
          ? "It stays in search and ranks lower. It stays on this list."
          : "They stay in search and rank lower. They stay on this list.",
      confirmLabel: "Lower confidence",
    }),
    did: (n) => `Lowered the confidence of ${memories(n)}.`,
    failed: "Lower confidence failed",
  },
};

/** What an action did: the memories changed, then the ones left and why. */
export function resultWords(action: CleanUpAction, { applied, changed, same, refused }: CleanUpResult): string {
  const why = new Map<string, number>();
  for (const detail of refused) why.set(detail, (why.get(detail) ?? 0) + 1);
  return [
    ACTION_WORDS[action].did(applied.length),
    changed > 0 && `${fmtInt(changed)} had changed and ${changed === 1 ? "was" : "were"} left.`,
    same > 0 && `${fmtInt(same)} needed no change.`,
    ...[...why].map(([detail, n]) => `${fmtInt(n)} not changed: ${detail}`),
  ]
    .filter(Boolean)
    .join(" ");
}
