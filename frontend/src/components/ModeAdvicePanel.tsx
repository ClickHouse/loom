import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { Identity } from "../api";
import type { ModeAdvice, ModeMove } from "../api/catalog";
import { updateKnowledgeSource } from "../api/knowledgeSources";
import { moveLine } from "../lib/catalogCard";
import { humanizeError } from "../lib/errorWords";
import { useMounted } from "../lib/hooks";
import { APPLY_LABELS, appliedLine, applyQuestion, moveApply } from "../lib/modeAdvice";
import { notAppliedLine, refusedField, requireApplied, type AppliedOpts } from "../lib/notApplied";
import { toast } from "./Toast";
import { Alert, ListTime, SectionHeading } from "./ui";
import { BusyButton } from "./ui/BusyButton";

type Scope = Pick<Identity, "org" | "namespace">;

// Apply is a governance save: a field the server did not apply fails the open step.
const NOT_APPLIED: AppliedOpts = { governance: true, labels: APPLY_LABELS };

/** What the panel's rows share: the source, and where the focus goes once a move is taken. */
interface PanelProps {
  /** Whether the source's mode is its rolling window, which decides what a move sets. */
  rolling: boolean;
  /** The source's org and namespace. */
  scope: Scope;
  name: string;
  /** The heading that takes the focus once a move is applied: one that outlives the panel,
   *  since the read again drops the move's row, and the panel with its last move. */
  focusAfterId: string;
  onApplied: () => void;
}

/** One move in words, then, for a reader who may set the mode, Apply and its confirm step,
 *  which sends one audited update and stays open with the server's words when it fails. */
function MoveRow({ move, rolling, scope, name, focusAfterId, onApplied }: PanelProps & { move: ModeMove }) {
  const lineId = useId();
  const questionId = useId();
  const mounted = useMounted();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Sent and taken: the row waits for the read that drops it, with no Apply to send twice.
  const [done, setDone] = useState(false);
  const applyRef = useRef<HTMLButtonElement>(null);
  const stepRef = useRef<HTMLFieldSetElement>(null);
  // The focus follows the step: to its question when it opens, back to Apply on Cancel, and
  // to `focusAfterId` once the move is taken.
  const moved = useRef(false);
  useEffect(() => {
    if (!moved.current) return;
    moved.current = false;
    (confirming ? stepRef.current : applyRef.current)?.focus();
  }, [confirming]);
  const toggle = (open: boolean) => {
    moved.current = true;
    setError(null);
    setConfirming(open);
  };
  const apply = moveApply(rolling, move);

  const confirm = async () => {
    if (!apply) return;
    setBusy(true);
    setError(null);
    try {
      const out = await updateKnowledgeSource(scope, name, apply.changes);
      requireApplied("knowledge.source.update", out, [apply.field], NOT_APPLIED);
    } catch (e) {
      if (!mounted.current) return;
      // An older build that knows the field but not what it holds (`kind_options` without
      // `rolling_days`) refuses it with a validation 422: not applied either.
      const refused = refusedField(e, [apply.field]);
      setError(refused ? notAppliedLine([refused], NOT_APPLIED) : humanizeError(e));
      setBusy(false);
      return;
    }
    toast(appliedLine(name, move), "ok");
    if (mounted.current) {
      document.getElementById(focusAfterId)?.focus();
      setDone(true);
    }
    onApplied();
  };

  return (
    <li className="space-y-2 py-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p id={lineId}>{moveLine(move)}</p>
        {apply && !confirming && !done && (
          <Button
            ref={applyRef}
            type="secondary"
            htmlType="button"
            aria-describedby={lineId}
            onClick={() => toggle(true)}
          >
            Apply
          </Button>
        )}
      </div>
      {apply && confirming && !done && (
        <fieldset
          ref={stepRef}
          tabIndex={-1}
          aria-labelledby={questionId}
          className="min-w-0 space-y-2 rounded border border-border p-2"
        >
          <p id={questionId}>{applyQuestion(move)}</p>
          {error && <Alert role="alert" state="danger" text={error} />}
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="secondary" htmlType="button" disabled={busy} onClick={() => toggle(false)}>
              Cancel
            </Button>
            <BusyButton type="primary" htmlType="button" busy={busy} onClick={() => void confirm()}>
              Confirm
            </BusyButton>
          </div>
        </fieldset>
      )}
    </li>
  );
}

/**
 * A source's mode advice: when it was computed and over how many days, then one row per
 * move with its reasons, and their figures when the server sent them (to an admin alone).
 * A move the server marks `applicable` has Apply, which sends the move's `to` unchanged in
 * one `knowledge.source.update` after a confirm step; a viewer reads the advice without
 * it. `onApplied` reads the card again, which no longer holds the move.
 */
export function ModeAdvicePanel({ advice, ...row }: PanelProps & { advice: ModeAdvice }) {
  const id = useId();
  return (
    <section aria-labelledby={id} className="space-y-1 text-sm">
      <SectionHeading label="Mode advice" level={4} id={id} />
      <p className="text-xs text-text-muted">
        {`Advice from the last ${advice.window_days} days, computed `}
        <ListTime time={advice.computed_at} />
      </p>
      <ul className="divide-y divide-border">
        {advice.moves.map((move) => (
          <MoveRow key={move.data_set} move={move} {...row} />
        ))}
      </ul>
    </section>
  );
}
