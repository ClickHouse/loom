import { useState } from "react";
import { readSourceCard, type ModeAdvice } from "../../api/catalog";
import { ModeAdvicePanel } from "../../components/ModeAdvicePanel";
import { errorRequestId } from "../../lib/errors";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";

/** What the Contract section says until the server describes how the source is read. */
export const CONTRACT_EMPTY = "No contract details for this source yet.";
export const ADVICE_UNREAD = "Mode advice could not be read.";

const ADVICE_FIELDS = ["mode_advice"] as const;

type Advice = { kind: "none" } | { kind: "error"; error: unknown } | { kind: "ready"; advice: ModeAdvice };

/** A source's contract: how it is read and what it proves, empty until the server
 *  describes it. Below it, the card's mode advice, read when the section opens, with Apply
 *  on each move. An applied move reads the advice again and calls `onChanged`. A server
 *  without the catalogue shows no advice, and a failed read says so with its request id. */
export function Contract({
  org,
  namespace,
  name,
  kind,
  onChanged,
}: {
  org: string;
  namespace: string;
  name: string;
  kind: string;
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
  const requestId = read.kind === "error" ? errorRequestId(read.error) : "";
  return (
    <div className="space-y-3">
      <p className="text-sm text-text-muted">{CONTRACT_EMPTY}</p>
      {read.kind === "ready" && (
        <ModeAdvicePanel
          advice={read.advice}
          kind={kind}
          scope={{ org, namespace }}
          name={name}
          onApplied={() => {
            setNonce((n) => n + 1);
            onChanged();
          }}
        />
      )}
      {read.kind === "error" && (
        <div className="text-sm">
          <p className="text-text-muted">{ADVICE_UNREAD}</p>
          {requestId && <p className="font-mono text-xs text-text-muted">{`request id ${requestId}`}</p>}
        </div>
      )}
    </div>
  );
}
