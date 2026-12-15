// What the header bell computes from `task.counts`. Its own module so the shell (index
// chunk) carries these functions and not the board's whole vocabulary in `lib/tasks.ts`.
// A count row is summed, never keyed: `for_me` splits one inbox × status group into two rows.
import type { InboxCount, QuestionCountRow } from "../api/tasks";

/** A question inbox's name starts with this (`server/tasks/domain/questions.py`). */
export const QUESTION_INBOX_PREFIX = "questions-";

export const isQuestionInbox = (inbox: string) => inbox.startsWith(QUESTION_INBOX_PREFIX);

/** A task that waits on a person: a review item in triage, or one blocked on a human. A
 *  question is counted as a question, never twice. */
function waitsOnPerson(c: InboxCount): boolean {
  if (isQuestionInbox(c.inbox)) return false;
  return c.status === "triage" || (c.status === "blocked" && c.blocked_on === "human");
}

/** The bell's two task parts over the namespace's inboxes: review items in triage, and
 *  tasks blocked on a person. A task blocked on its sender or an external event waits on
 *  someone else and is not counted. */
export function bellParts(counts: readonly InboxCount[]): { triage: number; blocked: number } {
  let triage = 0;
  let blocked = 0;
  for (const c of counts) {
    if (!waitsOnPerson(c)) continue;
    if (c.status === "triage") triage += c.n;
    else blocked += c.n;
  }
  return { triage, blocked };
}

export interface InboxAttention {
  inbox: string;
  triage: number;
  /** Blocked on a person — in the badge. */
  blockedHuman: number;
  /** Blocked on the sender or an external event — listed, not counted. */
  blockedOther: number;
  oldest: string | null;
}

/** Per inbox, what the bell lists — inboxes with nothing waiting on a person are left out,
 *  even when they hold tasks blocked on a sender, and so are question inboxes, which the
 *  bell lists as questions. */
export function attentionByInbox(counts: readonly InboxCount[]): InboxAttention[] {
  const by = new Map<string, InboxAttention>();
  for (const c of counts) {
    if ((c.status !== "triage" && c.status !== "blocked") || isQuestionInbox(c.inbox)) continue;
    let a = by.get(c.inbox);
    if (!a) {
      a = { inbox: c.inbox, triage: 0, blockedHuman: 0, blockedOther: 0, oldest: null };
      by.set(c.inbox, a);
    }
    if (c.status === "triage") a.triage += c.n;
    else if (c.blocked_on === "human") a.blockedHuman += c.n;
    else a.blockedOther += c.n;
    if (waitsOnPerson(c) && c.oldest && (!a.oldest || c.oldest < a.oldest)) a.oldest = c.oldest;
  }
  return [...by.values()].filter((a) => a.triage + a.blockedHuman > 0).sort((x, y) => x.inbox.localeCompare(y.inbox));
}

export interface QuestionInboxCount {
  namespace: string;
  inbox: string;
  forMe: number;
  all: number;
  oldestForMe: string | null;
}

export interface QuestionCounts {
  forMe: number;
  all: number;
  oldestForMe: string | null;
  /** Inboxes with a question for the caller first, then the oldest question first. */
  inboxes: QuestionInboxCount[];
}

const older = (a: string | null, b: string | null) => (a && (!b || a < b) ? a : b);
/** The older time first, none last. */
const byAge = (a: string | null, b: string | null) => (a === b ? 0 : a === null ? 1 : b === null ? -1 : a < b ? -1 : 1);

/** The open questions of `task.counts`' `questions` rows, per namespace and inbox. */
export function questionCounts(rows: readonly QuestionCountRow[]): QuestionCounts {
  const by = new Map<string, QuestionInboxCount>();
  for (const r of rows) {
    const key = `${r.namespace}\u0000${r.inbox}`;
    let q = by.get(key);
    if (!q) {
      q = { namespace: r.namespace, inbox: r.inbox, forMe: 0, all: 0, oldestForMe: null };
      by.set(key, q);
    }
    q.all += r.n;
    if (r.for_me) {
      q.forMe += r.n;
      q.oldestForMe = older(r.oldest, q.oldestForMe);
    }
  }
  const inboxes = [...by.values()].sort(
    (a, b) => Number(b.forMe > 0) - Number(a.forMe > 0) || byAge(a.oldestForMe, b.oldestForMe),
  );
  return {
    forMe: inboxes.reduce((n, q) => n + q.forMe, 0),
    all: inboxes.reduce((n, q) => n + q.all, 0),
    oldestForMe: inboxes.reduce<string | null>((o, q) => older(q.oldestForMe, o), null),
    inboxes,
  };
}

const counted = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** The bell's accessible name: "2 questions for you, 1 task in triage, 1 task blocked on a
 *  person", each part only when there is one; "Tasks waiting for a person" with none. */
export function bellLabel(p: { triage: number; blocked: number }, questionsForMe: number): string {
  const parts = [
    questionsForMe > 0 ? counted(questionsForMe, "question for you", "questions for you") : "",
    p.triage > 0 ? counted(p.triage, "task in triage", "tasks in triage") : "",
    p.blocked > 0 ? counted(p.blocked, "task blocked on a person", "tasks blocked on a person") : "",
  ].filter(Boolean);
  return parts.length > 0 ? parts.join(", ") : "Tasks waiting for a person";
}
