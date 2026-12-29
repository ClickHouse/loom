// A github source's boards: the numbers its repository items select, what its board rules
// propose, and how each selected board's last listing went, as knowledge.source.inspect
// answers them.
import { ApiError } from "./errors";
import { fmtInt } from "./format";

/** How a selected board's last listing went. */
export type KnowledgeSourceBoardStatus = "ok" | "pending" | "no_permission" | "no_access" | "too_large" | "failed";

/** One board a github source's repository items select, as its last listing left it. */
export interface KnowledgeSourceBoard {
  /** `<owner>/<number>`, the owner lower-cased. */
  board: string;
  /** Its title as last listed; "" before the first complete listing. */
  title: string;
  status: KnowledgeSourceBoardStatus;
  /** Why the last listing or its links failed; "" otherwise. */
  error: string;
  /** When the last complete listing started, ISO UTC; "" before the first. */
  listed_at: string;
  /** Each carried field's name by its id: a link carries Status as `status`, others as `field.<id>`. */
  fields: Record<string, string>;
  /** The last complete listing's items: member, withheld, not_indexed, drafts, pending. */
  counts: Record<string, number>;
  /** The withheld items of each repository outside the installation the board names. */
  withheld_by_repository: Record<string, number>;
}

/** A board one of the source's board rules matched that no repository item selects. */
export interface KnowledgeSourceProposedBoard {
  /** The repository owner's login, lower-cased. */
  owner: string;
  number: number;
  title: string;
  /** The rule that matched its title. */
  rule: string;
  /** When it was first proposed, ISO UTC. */
  first_seen: string;
}

/** The highest board number GitHub gives: the server's MAX_BOARD_NUMBER. */
export const MAX_BOARD_NUMBER = 2 ** 31 - 1;
/** A source's board rules, at most, and each rule's length: the wire's bounds. */
export const BOARD_RULES_MAX = 20;
export const BOARD_RULE_CHARS = 100;

/** Under the proposed boards: how a proposal stays and goes. */
export const BOARD_PROPOSAL_HELP =
  "A board stays proposed while it is open and its title matches a rule. To drop a proposal, narrow the rule.";

/** The board numbers a repository item selects, as stored. */
export function itemBoards(item: Record<string, unknown>): number[] {
  return Array.isArray(item.boards) ? item.boards.filter((n): n is number => Number.isInteger(n)) : [];
}

/** A board's key as the server names it. */
export function boardKey(owner: string, number: number): string {
  return `${owner.toLowerCase()}/${number}`;
}

/** The index of the first repository item of `owner` in item order; -1 when none is. */
export function repositoryOf(items: readonly Record<string, unknown>[], owner: string): number {
  const want = owner.toLowerCase();
  return items.findIndex((item) => item.type === "repository" && String(item.owner ?? "").toLowerCase() === want);
}

/** Two board lists name the same boards. */
export function sameBoards(a: readonly number[], b: readonly number[]): boolean {
  const x = [...new Set(a)].sort((m, n) => m - n);
  const y = [...new Set(b)].sort((m, n) => m - n);
  return x.length === y.length && x.every((n, i) => n === y[i]);
}

/** A typed board number, or null when it is none. */
export function boardNumber(text: string): number | null {
  const t = text.trim();
  if (!/^\d+$/.test(t)) return null;
  const n = Number(t);
  return n >= 1 && n <= MAX_BOARD_NUMBER ? n : null;
}

/** The board rules a text field holds, one per line, each once. */
export function boardRulesOf(text: string): string[] {
  return [
    ...new Set(
      text
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean),
    ),
  ];
}

/** What keeps the typed board rules from being saved. */
export function boardRuleProblems(rules: readonly string[]): string[] {
  const problems: string[] = [];
  if (rules.length > BOARD_RULES_MAX) problems.push(`A source takes at most ${BOARD_RULES_MAX} board rules.`);
  if (rules.some((r) => r.length > BOARD_RULE_CHARS))
    problems.push(`Each board rule is at most ${BOARD_RULE_CHARS} characters.`);
  return problems;
}

const STATUS_WORDS: Record<KnowledgeSourceBoardStatus, string> = {
  ok: "Read",
  pending: "Not read yet",
  no_permission: "Not read: the GitHub App installation needs the Organization projects: read permission",
  no_access: "No access",
  too_large: "Too large to read",
  failed: "Listing failed",
};

/** A board's status in words, with why its listing failed. */
export function boardStatusWords(b: Pick<KnowledgeSourceBoard, "status" | "error">): string {
  const words = STATUS_WORDS[b.status] ?? b.status;
  return b.error ? `${words}: ${b.error}` : words;
}

const COUNT_WORDS: [string, string, string][] = [
  ["member", "member", "members"],
  ["withheld", "withheld", "withheld"],
  ["not_indexed", "not indexed", "not indexed"],
  ["drafts", "draft", "drafts"],
  ["pending", "pending", "pending"],
];

/** One board's line in the source's details: its status, then its last listing's counts. */
export function boardLine(b: KnowledgeSourceBoard): string {
  const counts = COUNT_WORDS.flatMap(([key, one, many]) => {
    const n = b.counts[key] ?? 0;
    return n || key === "member" ? [`${fmtInt(n)} ${n === 1 ? one : many}`] : [];
  });
  return [boardStatusWords(b), ...(b.listed_at ? [counts.join(", ")] : [])].join("; ");
}

/** The repositories outside the installation a board names, with their withheld items. */
export function withheldLine(b: KnowledgeSourceBoard): string {
  const named = Object.entries(b.withheld_by_repository);
  if (!named.length) return "";
  const parts = named.map(([repository, n]) => `${repository} (${fmtInt(n)})`);
  return `Withheld, outside the installation: ${parts.join(", ")}`;
}

/** A refused update that selects more boards than a source reads (`BOARDS_MAX`): the line
 *  that says so; null for any other error. */
export function boardsMaxLine(e: unknown): string | null {
  if (!(e instanceof ApiError) || e.code !== "BOARDS_MAX") return null;
  const selected = Number(e.detail.selected);
  const limit = Number(e.detail.limit);
  if (!Number.isFinite(selected) || !Number.isFinite(limit)) return e.message;
  return `These changes select ${fmtInt(selected)} boards, and a source reads at most ${fmtInt(limit)}. Remove some boards before saving.`;
}
