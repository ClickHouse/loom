import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { Identity } from "../api";
import { amendMemory } from "../api/memoryLifecycle";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { toast } from "./Toast";
import { Alert, fieldError } from "./ui";

/** The codes of a refusal that concerns the corrected text; any other 422 concerns the period. */
const TEXT_CODES = new Set(["CHAR_LIMIT_EXCEEDED", "BLACKLISTED"]);

type Refusal = { field: "period" | "text" | "form"; line: string };

function refusal(err: unknown): Refusal {
  const line = errorLine(err);
  if (!(err instanceof ApiError) || err.status !== 422) return { field: "form", line };
  return { field: TEXT_CODES.has(err.code) ? "text" : "period", line };
}

/**
 * History's "Correct a past period": memory.amend records the corrected text for a past
 * period of the key and keeps the current text. `id` is the row's own identity, so a key
 * live under several writers is not ambiguous. `onAmended` runs once the correction is in.
 */
export function AmendPastPeriod({
  id,
  memoryKey,
  onAmended,
}: {
  id: Identity;
  memoryKey: string;
  onAmended: () => void;
}) {
  const field = useId();
  const [open, setOpen] = useState(false);
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [text, setText] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<Refusal | null>(null);

  if (!open) {
    return (
      <Button type="secondary" htmlType="button" onClick={() => setOpen(true)}>
        Correct a past period
      </Button>
    );
  }
  const ready = from.trim() !== "" && to.trim() !== "" && text.trim() !== "" && !busy;
  const submit = async () => {
    setBusy(true);
    setRefused(null);
    try {
      const answer = await amendMemory(id, memoryKey, { from: from.trim(), to: to.trim() }, text, reason.trim());
      if (!answer.amended) {
        setRefused({ field: "form", line: "No live memory carries this key any more." });
        return;
      }
      toast("Corrected the period", "ok");
      setOpen(false);
      setFrom("");
      setTo("");
      setText("");
      setReason("");
      onAmended();
    } catch (err) {
      setRefused(refusal(err));
    } finally {
      setBusy(false);
    }
  };
  const at = (where: Refusal["field"]) => (refused?.field === where ? refused.line : null);
  return (
    <form
      aria-label="Correct a past period"
      className="space-y-2 rounded-md bg-surface-2 p-2"
      onSubmit={(event) => {
        event.preventDefault();
        if (ready) void submit();
      }}
    >
      <div className="grid gap-2 sm:grid-cols-2">
        <TextField
          id={`${field}-from`}
          label="From"
          placeholder="2030-01-05T00:00:00Z"
          value={from}
          onChange={setFrom}
        />
        <TextField
          id={`${field}-to`}
          label="To (not included)"
          placeholder="2030-01-15T00:00:00Z"
          value={to}
          onChange={setTo}
          {...fieldError(`${field}-period-error`, at("period"))}
        />
      </div>
      <TextAreaField
        id={`${field}-text`}
        label="What held in that period"
        value={text}
        onChange={setText}
        rows={3}
        {...fieldError(`${field}-text-error`, at("text"))}
      />
      <TextField id={`${field}-reason`} label="Reason (optional)" value={reason} onChange={setReason} />
      <p className="text-xs text-text-muted">
        The current text is kept. If the period ends after the current text's start, or the text has no known start,
        that start moves to the end of the period.
      </p>
      {at("form") && <Alert state="danger" text={at("form") ?? ""} />}
      <div className="flex justify-end gap-2">
        <Button type="secondary" htmlType="button" disabled={busy} onClick={() => setOpen(false)}>
          Cancel
        </Button>
        <Button type="primary" htmlType="submit" disabled={!ready}>
          Record correction
        </Button>
      </div>
    </form>
  );
}
