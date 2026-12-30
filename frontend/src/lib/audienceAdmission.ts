/** A source's audience admission: the bots a namespace admin enrols on a source read per
 *  item, each bound to the group audiences it reads the copies under, as
 *  `knowledge.source.update` takes and answers it, and the words the source card shows. */

/** One binding as the update sends it. `accountable` left out is the caller. */
export interface AudienceBindingSent {
  group: string;
  conversation?: string;
  host_enforced?: boolean;
  accountable?: string;
}

/** A binding as the source stores it: the accountable person by login handle. */
export interface AudienceBinding {
  group: string;
  conversation: string;
  host_enforced: boolean;
  accountable: string;
}

export interface AudienceEnrolment {
  bot: string;
  bindings: AudienceBinding[];
}

export interface AudienceEnrolmentSent {
  bot: string;
  bindings: AudienceBindingSent[];
}

export interface AudienceBindingPreview extends AudienceBinding {
  bot: string;
  conversation_state: "" | "private" | "not_read_yet" | "members_unread" | "members_over_limit" | "not_readable";
  members: number | null;
  members_within_bounds: boolean;
  members_presenting: number | null;
  accountable_presenting: boolean | null;
  items: number | null;
  items_admitted: number | null;
  items_members: number | null;
  items_accountable: number | null;
  warnings: string[];
}

export interface AudienceBotPreview {
  bot: string;
  isolates_contexts: boolean;
  write_cost: string;
  remedy: string;
}

/** The answer of a call that sent `audience_admission`: the enrolments stored, or as its
 *  dry run would store them with what each binding admits and the hash a confirm sends. */
export interface AudienceAdmission {
  enrolments: AudienceEnrolment[];
  min_members: number;
  max_members: number;
  bindings: AudienceBindingPreview[];
  bots: AudienceBotPreview[];
  preview_sha256: string;
}

/** One row of the draft the card edits: a bot and one of its bindings. */
export interface AudienceRow {
  bot: string;
  group: string;
  conversation: string;
  host_enforced: boolean;
  /** "" for the caller, which the server fills in. */
  accountable: string;
}

export const AUDIENCE_HEADING = "Answer in team channels";
export const AUDIENCE_HINT =
  "An enrolled bot reads this source's per-item items for a team only where every member of the team and the person accountable may read them. Name the private conversation the bot answers the team in, or say its host keeps its answers to the team. Check shows what each binding admits; Save stores the list as shown.";
export const AUDIENCE_NONE = "No bot is enrolled.";
export const CHECK_AUDIENCE = "Check";
export const SAVE_AUDIENCE = "Save bindings";
export const AUDIENCE_SAVED = "Bindings saved.";
export const ADD_BINDING = "Add binding";
export const HOST_ENFORCED_LABEL = "The bot's host keeps its answers to the team";
export const ACCOUNTABLE_HINT = "Leave empty to be accountable yourself.";

/** The stored enrolments as the card's rows, one per binding. */
export function rowsOf(enrolments: readonly AudienceEnrolment[]): AudienceRow[] {
  return enrolments.flatMap((e) => e.bindings.map((b) => ({ bot: e.bot, ...b })));
}

/** A row's group as the update reads it: a group spelled without `group:` given the prefix. */
function groupOf(r: AudienceRow): string {
  const group = r.group.trim();
  return group.startsWith("group:") ? group : `group:${group}`;
}

/** The rows as the update's `audience_admission`: one enrolment per bot, in the order first
 *  named, a group spelled without `group:` given the prefix, and an empty accountable left
 *  out so the server takes the caller. */
export function sentOf(rows: readonly AudienceRow[]): AudienceEnrolmentSent[] {
  const byBot = new Map<string, AudienceBindingSent[]>();
  for (const r of rows) {
    const group = groupOf(r);
    const binding: AudienceBindingSent = r.host_enforced
      ? { group, host_enforced: true }
      : { group, conversation: r.conversation.trim() };
    if (r.accountable.trim()) binding.accountable = r.accountable.trim();
    const bot = r.bot.trim();
    byBot.set(bot, [...(byBot.get(bot) ?? []), binding]);
  }
  return [...byBot].map(([bot, bindings]) => ({ bot, bindings }));
}

/** A row's identity, as the update reads it: two rows with the same key are one binding,
 *  so the draft holds each once. */
export function rowKey(r: AudienceRow): string {
  const where = r.host_enforced ? "host_enforced" : r.conversation.trim();
  return [r.bot.trim(), groupOf(r), where, r.accountable.trim()].join("|");
}

/** Whether a row names what a binding needs: a bot, a group and a conversation unless its
 *  host keeps the answers. */
export function rowComplete(r: AudienceRow): boolean {
  return !!r.bot.trim() && !!r.group.trim() && (r.host_enforced || !!r.conversation.trim());
}

const WARNING_WORDS: Readonly<Record<string, string>> = {
  group_unresolved: "the team's members aren't known from this source within its bound",
  group_too_small: "the team is smaller than a binding allows",
  group_too_large: "the team is larger than a binding allows",
  accountable_reads_fewer: "the accountable person may read fewer of the items than the team",
  accountable_erased: "the accountable person was erased: name another to admit anything",
  accountable_not_presenting: "the accountable person doesn't present their account",
  members_not_presenting: "some members don't present their account",
  conversation_not_read_yet: "the conversation's members haven't been read yet",
  conversation_unreadable: "the conversation's members can't be read, so it admits nothing yet",
  items_uncounted: "the items are too many to count here",
};

/** A previewed binding's line: where the bot answers, the team's size and the items it
 *  admits. */
export function bindingLine(b: AudienceBindingPreview, least: number, most: number): string {
  const where = b.host_enforced ? "host-enforced" : `in ${b.conversation}`;
  const size =
    b.members == null
      ? "members unknown"
      : `${b.members} member${b.members === 1 ? "" : "s"}` +
        (b.members_within_bounds ? "" : ` (a binding allows ${least} to ${most}: admits nothing)`);
  const items =
    b.items_admitted == null ? "items not counted" : `${b.items_admitted} of ${b.items ?? 0} items admitted`;
  return `${b.bot} · ${b.group} ${where}: ${size}; ${items}`;
}

/** A previewed binding's members presenting, on an observed source, and its accountable
 *  person's state, in the words the CLI's dry run prints too; [] when neither is known. */
export function presenceLines(b: AudienceBindingPreview): string[] {
  const lines: string[] = [];
  if (b.members_presenting != null && b.members != null) {
    lines.push(
      `${b.members_presenting} of ${b.members} member${b.members === 1 ? "" : "s"} present; ` +
        `items are admitted only when all of ${b.group} present`,
    );
  }
  if (b.accountable_presenting === false) {
    lines.push(`${b.accountable} presents: no`);
  } else if (b.items_accountable != null) {
    lines.push(`${b.accountable} is on ${b.items_accountable} of ${b.items ?? 0} items' lists`);
  }
  return lines;
}

/** A previewed binding's warnings in words; [] for none. */
export function warningWords(b: AudienceBindingPreview): string[] {
  return b.warnings.map((w) => WARNING_WORDS[w] ?? w);
}

/** A stored row's line. */
export function rowLine(r: AudienceRow): string {
  const where = r.host_enforced ? "host-enforced" : `in ${r.conversation}`;
  const who = r.accountable ? `accountable: ${r.accountable}` : "accountable: you";
  return `${r.bot} · ${r.group} ${where} · ${who}`;
}
