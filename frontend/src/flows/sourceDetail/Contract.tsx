import { useState } from "react";
import { readSourceCard, type ModeAdvice } from "../../api/catalog";
import { ModeAdvicePanel } from "../../components/ModeAdvicePanel";
import { UnreadLine } from "../../components/ReadFailure";
import { useAbortableEffect } from "../../lib/hooks";
import type { KnowledgeSourceTableContract } from "../../lib/knowledgeSources";
import { isOpAbsent } from "../../lib/opAbsent";

/** What the Contract section says until the server describes how the source is read. */
export const CONTRACT_EMPTY = "No contract details for this source yet.";
export const ADVICE_UNREAD = "Mode advice could not be read.";

const ADVICE_FIELDS = ["mode_advice"] as const;

type Advice = { kind: "none" } | { kind: "error"; error: unknown } | { kind: "ready"; advice: ModeAdvice };

const KIND_WORDS: Record<string, string> = { table: "Table", push: "Push" };
const ACCESS_WORDS: Record<string, string> = { namespace: "namespace", per_document: "per document" };
const DELETION_WORDS: Record<string, string> = {
  column: "marked rows",
  snapshot: "snapshot",
  listing: "complete listing",
};

/** The contract line: "Table contract 1 · Access: per document · Deletion: snapshot". A
 *  value this dashboard has no words for is shown as the server wrote it. */
export function contractLine(c: KnowledgeSourceTableContract): string {
  const kind = KIND_WORDS[c.kind] ?? c.kind;
  const access = ACCESS_WORDS[c.access] ?? c.access;
  const deletion = DELETION_WORDS[c.deletion_mode] ?? c.deletion_mode;
  return `${kind} contract ${c.contract} · Access: ${access} · Deletion: ${deletion}`;
}

/** The line under it when the last turn's checks failed: the check and what it found, which
 *  the server answers a namespace admin alone. */
export function failedLine(c: KnowledgeSourceTableContract): string {
  if (!c.kit_check) return "Contract check failed";
  return c.kit_detail
    ? `Contract check failed: ${c.kit_check} — ${c.kit_detail}`
    : `Contract check failed: ${c.kit_check}`;
}

/** A source's contract: how it is read and whether its last turn's checks passed, empty
 *  until the server describes it, as for a source that is not a table or push source and
 *  for an older server. Below it, the card's mode advice, read when the section opens, with
 *  Apply on each move. An applied move hands the focus to the section's heading, reads the
 *  advice again and calls `onChanged`. A server without the catalogue shows no advice, and
 *  a failed read says so with its request id. */
export function Contract({
  org,
  namespace,
  name,
  contract,
  rolling,
  headingId,
  onChanged,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The table contract the source's reader declares (`table_contract`). */
  contract?: KnowledgeSourceTableContract | null;
  /** Whether the source's mode is its rolling window (`isRolling`). */
  rolling: boolean;
  /** The section's heading, which stays when the advice leaves. */
  headingId: string;
  onChanged: () => void;
}) {
  const [read, setRead] = useState<Advice>({ kind: "none" });
  // Bumped by an applied move: the advice is read again.
  const [nonce, setNonce] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      try {
        const card = await readSourceCard({ org, namespace }, name, ADVICE_FIELDS, { signal });
        if (live()) setRead(card?.mode_advice ? { kind: "ready", advice: card.mode_advice } : { kind: "none" });
      } catch (e) {
        if (live()) setRead(isOpAbsent(e) ? { kind: "none" } : { kind: "error", error: e });
      }
    },
    [org, namespace, name, nonce],
  );
  return (
    <div className="space-y-3">
      {contract ? (
        <div className="flex flex-col gap-1 text-sm">
          <p>{contractLine(contract)}</p>
          {contract.kit_passed === false && <p className="text-danger">{failedLine(contract)}</p>}
        </div>
      ) : (
        <p className="text-sm text-text-muted">{CONTRACT_EMPTY}</p>
      )}
      {read.kind === "ready" && (
        <ModeAdvicePanel
          advice={read.advice}
          rolling={rolling}
          scope={{ org, namespace }}
          name={name}
          focusAfterId={headingId}
          onApplied={() => {
            setNonce((n) => n + 1);
            onChanged();
          }}
        />
      )}
      {read.kind === "error" && <UnreadLine line={ADVICE_UNREAD} error={read.error} />}
    </div>
  );
}
