import { useState } from "react";
import { readSourceCard, type ModeAdvice } from "../../api/catalog";
import { ModeAdvicePanel } from "../../components/ModeAdvicePanel";
import { UnreadLine } from "../../components/ReadFailure";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";

/** What the Contract section says until the server describes how the source is read. */
export const CONTRACT_EMPTY = "No contract details for this source yet.";
export const ADVICE_UNREAD = "Mode advice could not be read.";

const ADVICE_FIELDS = ["mode_advice"] as const;

type Advice = { kind: "none" } | { kind: "error"; error: unknown } | { kind: "ready"; advice: ModeAdvice };

/** A source's contract: how it is read and what it proves, empty until the server
 *  describes it. Below it, the card's mode advice, read when the section opens, with Apply
 *  on each move. An applied move hands the focus to the section's heading, reads the advice
 *  again and calls `onChanged`. A server without the catalogue shows no advice, and a
 *  failed read says so with its request id. */
export function Contract({
  org,
  namespace,
  name,
  rolling,
  headingId,
  onChanged,
}: {
  org: string;
  namespace: string;
  name: string;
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
      <p className="text-sm text-text-muted">{CONTRACT_EMPTY}</p>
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
