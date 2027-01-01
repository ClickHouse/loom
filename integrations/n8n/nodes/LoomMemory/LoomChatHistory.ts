import { randomBytes } from "node:crypto";
import type { Agent } from "@clickhouse/loom";
import { BaseListChatMessageHistory } from "@langchain/core/chat_history";
import {
  type BaseMessage,
  type StoredMessage,
  mapChatMessagesToStoredMessages,
  mapStoredMessagesToChatMessages,
} from "@langchain/core/messages";
import type { INode } from "n8n-workflow";
import { historySession, mirrored, type Protection, remember } from "../client";

type Row = { memory_key: string; value?: unknown; value_truncated?: boolean };
type WayForward = { route?: string; change?: string; link?: string };
type Withheld = { kept_in?: { namespace?: string; user_id?: string }; ways_forward?: WayForward[] };
const PREFIX = "n8n-history/";
const ITEM = /^\d{20}-[0-9a-f]{8}$/;
let lastStamp = 0n;

/** What the history's reads ask of per-item content, sent as `include_per_item`. */
export type PerItem = boolean | "own";

/**
 * How the history reads its own turns back and reports a turn it does not read back. Every
 * read takes `perItem`, the listing behind `clear()` included, so `clear()` deletes only the
 * turns the setting reads back.
 */
export interface HistoryReads {
  node: INode;
  itemIndex: number;
  /** Sends the reads, each marked as one the client makes on its own (`X-Loom-Read: automatic`). */
  reader: Agent;
  perItem: PerItem;
  /** Reports `message` of the memory's `action`: loading the history, or saving a turn. */
  warn(message: string, action: "loadMemoryVariables" | "saveContext"): void;
  /**
   * The conversations whose turns are no longer read or saved: a read of the history whose
   * answer carries `mirrored` marks its own, as the Loom node marks the conversation it
   * answers in.
   */
  protection: Protection;
}

/** What the history reports in a protected conversation, whose turns it neither reads nor saves. */
export const PROTECTED_MESSAGE =
  "Loom Chat Memory: this conversation read content served through a document's own access list, " +
  "so its turns are no longer read or saved";

/**
 * What to report of a save whose answer kept the turn where the history, whose reads send
 * `perItem`, does not read it back; undefined when it did not. Under None that is any kept
 * turn: a kept turn carries the items it was drawn from, and no read under None serves one.
 * Under Own Only and All Readable the history's reads, made on the client's own, serve the
 * token's own kept turns whatever user they name, so it is one whose `withheld.kept_in`
 * names another namespace than `namespace`. The SDK's `keptElsewhere` and `keptMessage`
 * make the same check and say the same, but the published SDK this node bundles does not
 * export them.
 */
export function keptWarning(answer: unknown, namespace: string, perItem: PerItem): string | undefined {
  const withheld = (answer as { withheld?: Withheld } | null | undefined)?.withheld;
  const keptIn = withheld?.kept_in;
  if (!keptIn || typeof keptIn !== "object") return undefined;
  if (perItem !== false && keptIn.namespace === namespace) return undefined;
  const ways = (Array.isArray(withheld.ways_forward) ? withheld.ways_forward : [])
    .filter((way) => way?.route)
    .map((way) => (way.link || way.change ? `${way.route} (${way.link || way.change})` : String(way.route)));
  const text =
    `Loom Chat Memory: 1 saved row was kept in namespace '${keptIn.namespace}' under user ` +
    `'${keptIn.user_id}', a scope it does not read back`;
  return ways.length ? `${text}; ways forward: ${ways.join(", ")}` : text;
}

export class LoomChatHistory extends BaseListChatMessageHistory {
  lc_namespace = ["loom", "n8n", "history"];
  private readonly scope: { userId?: string; sessionId: string };
  // The memory saves a turn's messages one at a time, so the history reports its refused saves
  // once rather than once for each message.
  private saveRefused = false;

  constructor(
    private readonly agent: Agent,
    sessionId: string,
    userId: string | undefined,
    private readonly reads: HistoryReads,
  ) {
    super();
    if (!sessionId.trim()) throw new Error("Session ID must not be empty");
    this.scope = { userId, sessionId: historySession(sessionId, userId) };
  }

  // The reads' include_per_item, which the client's generated input types do not name.
  private perItem(): { include_per_item: PerItem } {
    return { include_per_item: this.reads.perItem };
  }

  // The answer to a read of the history; one that carries `mirrored` protects the conversation.
  private observed<T>(answer: T): T {
    if (mirrored(answer)) this.reads.protection.protect(this.scope.sessionId);
    return answer;
  }

  // Whether the conversation is protected, so its turns are neither read nor saved; the refusal
  // is a use, which is recorded.
  private refused(): boolean {
    const { protection } = this.reads;
    if (!protection.isProtected(this.scope.sessionId)) return false;
    protection.recordUse(this.scope.sessionId);
    return true;
  }

  private async rows(): Promise<Row[]> {
    const rows = new Map<string, Row>();
    let offset = 0;
    for (;;) {
      const page = this.observed(
        await this.reads.reader.call(
          "memory.list",
          {
            ...this.perItem(),
            prefix: PREFIX,
            memory_type: "episodic",
            limit: 500,
            offset,
            fields: ["memory_key", "value", "value_truncated"],
          },
          this.scope,
        ),
      );
      const entries = page.entries as Row[];
      for (const row of entries) {
        if (ITEM.test(row.memory_key.slice(PREFIX.length))) rows.set(row.memory_key, row);
      }
      if (!page.truncated) break;
      offset += Math.max(1, entries.length);
    }
    return [...rows.values()].sort((a, b) => (a.memory_key < b.memory_key ? -1 : a.memory_key > b.memory_key ? 1 : 0));
  }

  async getMessages(): Promise<BaseMessage[]> {
    // A protected conversation's turns are read no more, as they are saved no more; the read
    // that protected it returned what it read, once its mark was recorded.
    if (this.refused()) {
      this.reads.warn(PROTECTED_MESSAGE, "loadMemoryVariables");
      return [];
    }
    const messages: StoredMessage[] = [];
    for (const row of await this.rows()) {
      let value = row.value;
      if (row.value_truncated || value === undefined || value === null) {
        const full = this.observed(
          await this.reads.reader.call("memory.get", { ...this.perItem(), memory_key: row.memory_key }, this.scope),
        );
        value = full.value;
      }
      if (value === undefined || value === null) throw new Error("A conversation item is missing");
      messages.push((typeof value === "string" ? JSON.parse(value) : value) as StoredMessage);
    }
    return mapStoredMessagesToChatMessages(messages);
  }

  async addMessage(message: BaseMessage): Promise<void> {
    if (this.refused()) {
      if (!this.saveRefused) this.reads.warn(PROTECTED_MESSAGE, "saveContext");
      this.saveRefused = true;
      return;
    }
    const stamp = BigInt(Date.now()) * 1_000_000n;
    lastStamp = stamp > lastStamp ? stamp : lastStamp + 1n;
    const answer = await remember(
      this.agent,
      {
        memory_key: `${PREFIX}${lastStamp.toString().padStart(20, "0")}-${randomBytes(4).toString("hex")}`,
        value: JSON.stringify(mapChatMessagesToStoredMessages([message])[0]),
        memory_type: "episodic",
      },
      this.scope,
      this.reads,
    );
    const kept = keptWarning(answer, this.agent.namespace, this.reads.perItem);
    if (kept) this.reads.warn(kept, "saveContext");
  }

  async clear(): Promise<void> {
    for (const row of await this.rows()) {
      await this.agent.call("memory.delete", { memory_key: row.memory_key }, this.scope);
    }
  }
}
