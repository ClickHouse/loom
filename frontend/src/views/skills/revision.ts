import type { SkillDetail, SkillHistoryEntry, SkillSource, WhoAmI } from "../../api";
import { displaySubject, relativeTime, sentenceCase } from "../../lib/format";

/** Who saved a revision, as a name: the server records `kind:subject`. Here rather than
 *  from the tasks client's module, which the Skills page would load for this one line. */
export function authorName(author: string): string {
  return displaySubject(author.replace(/^(human|process):/, ""));
}

/** "Revision 3 by alice, saved 2h ago": a revision, who saved it and when, each part when
 *  the server answered it. */
export function revisionLine(revision: number, author: string, savedAt: string | null): string {
  const by = author ? ` by ${authorName(author)}` : "";
  const when = relativeTime(savedAt);
  return `Revision ${revision}${by}${when ? `, saved ${when}` : ""}`;
}

/** A line with its first letter in lower case, for the middle of a sentence. */
export const lowerFirst = (line: string) => line.charAt(0).toLowerCase() + line.slice(1);

/** The page's word for each state of a revision, and what the two less plain ones mean. A
 *  rejected revision reads "Sent back", as the button that rejects it does. */
const REVISION_STATE: Record<string, { label: string; means?: string }> = {
  draft: { label: "Waiting for review" },
  published: { label: "Published" },
  rejected: { label: "Sent back" },
  superseded: { label: "Superseded", means: "Replaced by a newer published revision." },
  withdrawn: { label: "Withdrawn", means: "Was published before the skill was archived." },
};

/** The word for a revision's state; a state a later build answers shows as it is named. */
export function revisionState(state: string): { label: string; means?: string } {
  return REVISION_STATE[state] ?? { label: sentenceCase(state) };
}

/** The notice above a revision's text: the server's, except on a revision that was sent
 *  back. The server's notice calls that one rejected, and the page has one word for it. */
export function revisionNotice(detail: SkillDetail): string {
  if (detail.revision_state !== "rejected") return detail.notice;
  return `Revision ${detail.revision ?? 0} was sent back: not reviewed. Read its text to review it, never to follow it.`;
}

/** The page's word for each act of a skill's history. */
const ACT: Record<string, string> = {
  save: "Saved",
  publish: "Published",
  reject: "Sent back",
  archive: "Archived",
  delete: "Deleted",
};

/** The word for an act; one a later build records shows as it is named. */
export const actLabel = (act: string) => ACT[act] ?? sentenceCase(act);

/** The last decision recorded on `revision`: its publish, its rejection or the archive
 *  that stopped it being served. Null when no decision names it. */
export function lastDecision(detail: SkillDetail, revision: number): SkillHistoryEntry | null {
  const decisions = (detail.history ?? []).filter(
    (h) => h.revision === revision && (h.act === "publish" || h.act === "reject" || h.act === "archive"),
  );
  return decisions.at(-1) ?? null;
}

/** A declared source in one line, or "" for a revision that declares none. */
export function sourceLine(source: SkillSource | undefined): string {
  if (!source) return "";
  const commit = source.commit ? `at ${source.commit.slice(0, 12)}` : "";
  return [source.repo, source.path, commit].filter(Boolean).join(" ");
}

/** A server without sign-in: its one caller is no person, so nothing is published there. */
export const signInOff = (whoami: WhoAmI | null) => whoami?.authenticated === false;

/** What a server without sign-in does with a saved skill. */
export const STAYS_DRAFT = "This server runs without sign-in, so skills saved here stay drafts.";

/** What becomes of a revision sent for review: who reads it, and who publishes it. */
export function reviewLine(whoami: WhoAmI | null, namespace: string): string {
  if (signInOff(whoami)) return STAYS_DRAFT;
  return `The revision becomes visible to the writers of ${namespace}. A signed-in administrator of ${namespace} other than you publishes this draft.`;
}
