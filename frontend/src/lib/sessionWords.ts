// Plain words for a session's receipt: what began a memory read, what the session cost and
// what the numbers leave out, and why Loom stayed silent. The keys are the server's and the
// plugin's words, held equal by tests/unit/test_session_words.py. Each key starts its own
// line at two spaces ("key: …"), which that test reads.
import type { MemoryRead, ReceiptCoverage, SessionCost, SessionReceipt } from "../api/session";
import { CLIENT_LABELS, isClientId, type AgentClientId } from "./agentUseWords";
import { fmtInt, utcDayWords } from "./format";

export const TRIGGER_TEXT: Record<string, string> = {
  session_start: "At the start of the session",
  first_prompt: "For the first prompt",
  prompt: "For a prompt",
  topic: "Because the topic changed",
  error: "Because a command failed",
  file: "Because the agent opened a file",
  subagent: "For a subagent",
  compaction: "After a compaction",
  agent_search: "The agent searched",
  unknown: "Trigger not recorded",
};

/** Why a cost may leave something out. */
export const PARTIAL_WORDS: Record<string, string> = {
  no_agent_turns: "the client reports no turns",
  starts_before: "the session began before what was read",
  session_open: "the session is still running",
  subagents_not_counted: "subagents are not counted",
  shared_connection: "some background work is shared with another session",
  unpriced_model: "a model has no price",
};
const PARTIAL_OTHER = "something is left out";

export const SILENT_WORDS: Record<string, string> = {
  same_topic: "on the same topic",
  not_confident: "with no confident match",
  limit: "past the limit of 4",
  asked: "after 8 lookups",
  too_soon: "too soon after the last recall",
  nothing_new: "already shown",
  no_task: "with nothing to look up",
  paused: "during a pause",
  no_answer: "without an answer",
};
export const SILENT_OTHER = "for another reason";

export const SAME_SECOND = "Order within this second is not recorded.";
/** A session's client. One that used only memory has the client its run named, in any words
 *  or in none, which is no older plugin's. */
export const sessionClient = (client: string): string =>
  isClientId(client) ? CLIENT_LABELS[client] : client || "Client not named";
/** What a session was served, in the session list and above its timeline. */
export const memoriesServed = (n: number): string => `${fmtInt(n)} ${n === 1 ? "memory" : "memories"} served`;
const NO_MEMORY = "Loom served no memory in this session.";
export const TRUNCATED = "The session has more than was read, so these numbers may be too low.";
export const SESSIONLESS = "Memory calls that named no session are not listed.";

/** The one client whose MCP calls name their session. A memory search that another client's
 *  agent makes is filed under its connection, and in no session's receipt. */
const SESSION_CLIENT: AgentClientId = "claude-code";
export const namesSession = (client: string): boolean => client === SESSION_CLIENT;

/** The clients a sentence can name; the other labels ("SDK or HTTP") name no program. */
const UNNAMED: ReadonlySet<AgentClientId> = new Set(["mcp", "sdk", "dashboard", "unknown"]);

/** `words[code]`, or `other` for a code a newer server or plugin sends. */
const wordsFor = (words: Record<string, string>, code: string, other: string): string =>
  Object.hasOwn(words, code) ? words[code] : other;

/** What began a read, its cause in backticks for `withCode`: the command, or the file's name. */
export function triggerText({ trigger, cause }: Pick<MemoryRead, "trigger" | "cause">): string {
  // A backtick of the cause's own would end its span.
  const named = cause.replaceAll("`", "'");
  if (named && trigger === "error") return `Because \`${named}\` failed`;
  if (named && trigger === "file") return `Because the agent opened \`${named.split("/").at(-1)}\``;
  return wordsFor(TRIGGER_TEXT, trigger, TRIGGER_TEXT.unknown);
}

/** Dollar amounts in cents, and their sum in cents, rounded half up. Each amount is rounded
 *  down and the cents left over go to the largest remainders, so the amounts add up to the
 *  sum. The CLI does the same (tests/fixtures/session_receipt/cents.json holds both). */
export function displayCents(usd: readonly number[]): [cents: number[], total: number] {
  // Whole micro-dollars, the 6 places a cost is kept to, so no sum carries float noise.
  const micros = usd.map((v) => Math.round(v * 1e6));
  const total = Math.floor((micros.reduce((a, b) => a + b, 0) + 5000) / 10000);
  const cents = micros.map((m) => Math.floor(m / 10000));
  const left = total - cents.reduce((a, b) => a + b, 0);
  const byRemainder = micros.map((_, i) => i).sort((a, b) => (micros[b] % 10000) - (micros[a] % 10000));
  for (const i of byRemainder.slice(0, left)) cents[i] += 1;
  return [cents, total];
}

/** Cents as dollars: "4.16", and "under 0.01" for a cost above 0 that shows none. */
export function dollars(cents: number, usd: number, sign = ""): string {
  if (cents === 0 && usd > 0) return `under ${sign}0.01`;
  return sign + (cents / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

/** A token count in three or four characters: "-", "820", "38k", "1.2M". */
export function compactTokens(n: number): string {
  if (n === 0) return "-";
  if (n < 1000) return String(n);
  // 999,500 rounds to 1000k, which is 1.0M.
  return n < 999_500 ? `${Math.round(n / 1000)}k` : `${(Math.round(n / 1e5) / 10).toFixed(1)}M`;
}

/** Why a cost may be more than it says, joined, each said once; "" for no reason. */
export function partialText(reasons: readonly string[]): string {
  return [...new Set(reasons.map((reason) => wordsFor(PARTIAL_WORDS, reason, PARTIAL_OTHER)))].join("; ");
}

/** What the session cost, on one line that leads with what it leaves out. */
export function costLine(cost: SessionCost, client: string): string {
  const { agent_model: agent, loom_requests: requests, loom_background: background } = cost;
  // The missing turns are a sentence of their own.
  const why = partialText(cost.partial.filter((reason) => reason !== "no_agent_turns"));
  const loomUsd = requests.usd + background.usd;
  if (agent === null) {
    const [, loom] = displayCents([requests.usd, background.usd]);
    const who = isClientId(client) && !UNNAMED.has(client) ? CLIENT_LABELS[client] : "The client";
    // "at least under $0.01" says nothing, so a bound is always an amount.
    const spent = why ? `Loom at least ${dollars(loom, 0, "$")}: ${why}.` : `Loom ${dollars(loom, loomUsd, "$")}.`;
    // A client that reports its turns does so as each ends, so a first turn has none yet. The
    // Codex plugin never does.
    return cost.partial.includes("session_open") && client !== "codex"
      ? `${spent} No turn of the agent's own model is reported yet.`
      : `${spent} ${who} does not report what its own model cost.`;
  }
  const [[agentCents, ...loomCents], total] = displayCents([agent.usd, requests.usd, background.usd]);
  const loom = loomCents.reduce((a, b) => a + b, 0);
  const agentCost = dollars(agentCents, agent.usd, "$");
  const loomCost = dollars(loom, loomUsd, "$");
  return why
    ? `At least ${dollars(total, 0, "$")}: ${why}. Agent model ${agentCost}, Loom ${loomCost}.`
    : `Cost ${dollars(total, agent.usd + loomUsd, "$")}: agent model ${agentCost}, Loom ${loomCost}.`;
}

/** How often Loom considered a recall and made none, by reason, the most frequent first;
 *  null when there is nothing to say. */
export function silentLine(receipt: Pick<SessionReceipt, "running" | "silent" | "silent_known">): string | null {
  const { total, by_reason } = receipt.silent;
  if (receipt.running) return "Silent recalls are counted when the session ends.";
  if (!receipt.silent_known || total === 0) return null;
  const counts = new Map<string, number>();
  for (const [reason, n] of Object.entries(by_reason)) {
    const words = wordsFor(SILENT_WORDS, reason, SILENT_OTHER);
    counts.set(words, (counts.get(words) ?? 0) + n);
  }
  const parts = [...counts].sort(([, a], [, b]) => b - a).map(([words, n]) => `${fmtInt(n)} ${words}`);
  return `Loom stayed silent ${fmtInt(total)} ${total === 1 ? "time" : "times"}: ${parts.join(", ")}.`;
}

/** Why a receipt lists no memory read. It holds what the caller may see, so only that of the
 *  caller's `own` session, or of a caller who `seesAll` (sign-in is off), says that none was
 *  served; null when that is not known, as the `client`'s calls name no session. */
export function noMemoryLine(
  receipt: Pick<SessionReceipt, "empty_reason">,
  client: string,
  own: boolean,
  seesAll: boolean,
): string | null {
  if ((own || seesAll) && !receipt.empty_reason) return namesSession(client) ? NO_MEMORY : null;
  const unseen = `You see no ${receipt.empty_reason ? "memory step or cost" : "memory step"} of this session.`;
  if (seesAll) return unseen;
  return `${unseen} You see those of your own calls; an administrator of the memory's namespace sees everyone's.`;
}

/** What the receipt's memory reads may lack, a sentence each. */
export function coverageLines(coverage: ReceiptCoverage): string[] {
  const lines = [];
  if (!coverage.receipts_on) lines.push("Memory reads are not recorded on this server. An operator can turn that on.");
  if (coverage.kept_since) lines.push(`Memory reads before ${utcDayWords(coverage.kept_since)} are no longer kept.`);
  if (coverage.starts_before) lines.push("The session began before what was read; earlier steps are missing.");
  return lines;
}
