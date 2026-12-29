import { useEffect, useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { Alert, SectionHeading } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import {
  ACCOUNTABLE_HINT,
  ADD_BINDING,
  AUDIENCE_HEADING,
  AUDIENCE_HINT,
  AUDIENCE_NONE,
  AUDIENCE_SAVED,
  type AudienceAdmission as Admission,
  type AudienceEnrolment,
  type AudienceRow,
  bindingLine,
  CHECK_AUDIENCE,
  HOST_ENFORCED_LABEL,
  presenceLines,
  rowComplete,
  rowKey,
  rowLine,
  rowsOf,
  SAVE_AUDIENCE,
  sentOf,
  warningWords,
} from "../../lib/audienceAdmission";
import { humanizeError } from "../../lib/errorWords";
import { requireApplied } from "../../lib/notApplied";

const EMPTY_ROW: AudienceRow = { bot: "", group: "", conversation: "", host_enforced: false, accountable: "" };

/**
 * Answer in team channels: the bots enrolled on a source read per item and the team each
 * answers, for the place's administrator. The card edits a draft of every binding; Check
 * sends it as `audience_admission` with `dry_run` and shows what each binding admits and
 * what each bot's writes then cost, and Save sends the same list with the check's
 * `preview_sha256`, so what is stored is what was checked. A change of the draft after a
 * check needs a new one. A server that ignores the field stored nothing, which shows as not
 * applied.
 */
export function AudienceAdmission({
  org,
  namespace,
  name,
  enrolments,
  onSaved,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The enrolments as stored. */
  enrolments: AudienceEnrolment[];
  /** The server stored the list. */
  onSaved: () => void;
}) {
  const id = useId();
  const [rows, setRows] = useState(() => rowsOf(enrolments));
  const [adding, setAdding] = useState<AudienceRow>(EMPTY_ROW);
  const [checked, setChecked] = useState<Admission | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [saved, setSaved] = useState(false);
  // A reloaded list replaces the draft only when what is stored changed: a reload after
  // another setting's save answers an equal list, which keeps the draft and its check.
  const stored = JSON.stringify(enrolments);
  useEffect(() => {
    setRows(rowsOf(JSON.parse(stored) as AudienceEnrolment[]));
    setChecked(null);
  }, [stored]);

  const edit = (next: AudienceRow[]) => {
    setRows(next);
    setChecked(null);
    setSaved(false);
  };

  const send = async (dryRun: boolean) => {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const answer = await updateKnowledgeSource(
        { org, namespace },
        name,
        dryRun
          ? { audience_admission: sentOf(rows), dry_run: true }
          : { audience_admission: sentOf(rows), preview_sha256: checked?.preview_sha256 ?? "" },
      );
      requireApplied("knowledge.source.update", answer, ["audience_admission"]);
      if (dryRun) {
        setChecked(answer.audience_admission ?? null);
      } else {
        setChecked(null);
        setSaved(true);
        onSaved();
      }
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  const field = (key: "bot" | "group" | "conversation" | "accountable", label: string, described = false) => (
    <TextField
      id={`${id}${key}`}
      label={label}
      value={adding[key]}
      disabled={key === "conversation" && adding.host_enforced}
      aria-describedby={described ? `${id}${key}hint` : undefined}
      onChange={(value) => setAdding({ ...adding, [key]: value })}
    />
  );

  return (
    <section className="space-y-2">
      <SectionHeading label={AUDIENCE_HEADING} level={4} />
      <p className="text-xs text-text-muted">{AUDIENCE_HINT}</p>
      {rows.length === 0 ? (
        <p className="text-sm text-text-muted">{AUDIENCE_NONE}</p>
      ) : (
        <ul className="divide-y divide-border">
          {rows.map((r, i) => (
            <li key={rowKey(r)} className="flex items-center gap-2 py-1.5 text-xs">
              <span className="min-w-0 flex-1 break-words">{rowLine(r)}</span>
              <Button
                type="secondary"
                htmlType="button"
                aria-label={`Remove ${rowLine(r)}`}
                onClick={() => edit(rows.filter((_, j) => j !== i))}
              >
                Remove
              </Button>
            </li>
          ))}
        </ul>
      )}
      <div className="grid gap-2 sm:grid-cols-2">
        {field("bot", "Bot")}
        {field("group", "Team (group:<id>)")}
        {field("conversation", "Conversation id")}
        {field("accountable", "Accountable person", true)}
      </div>
      <p id={`${id}accountablehint`} className="text-xs text-text-muted">
        {ACCOUNTABLE_HINT}
      </p>
      <Checkbox
        label={HOST_ENFORCED_LABEL}
        checked={adding.host_enforced}
        onCheckedChange={(c) => setAdding({ ...adding, host_enforced: c === true, conversation: "" })}
      />
      <Button
        type="secondary"
        htmlType="button"
        aria-disabled={!rowComplete(adding) || undefined}
        onClick={() => {
          if (!rowComplete(adding)) return;
          // A binding the draft already holds is listed once.
          if (!rows.some((r) => rowKey(r) === rowKey(adding))) edit([...rows, adding]);
          setAdding(EMPTY_ROW);
        }}
      >
        {ADD_BINDING}
      </Button>
      {checked && (
        <div className="space-y-1 text-sm" role="status" aria-live="polite">
          {checked.bindings.map((b) => (
            <div key={`${b.bot}|${b.group}|${b.conversation}|${b.accountable}`}>
              <div>{bindingLine(b, checked.min_members, checked.max_members)}</div>
              {presenceLines(b).map((line) => (
                <div key={line}>{line}</div>
              ))}
              {warningWords(b).map((w) => (
                <div key={w} className="text-text-muted">
                  {w}
                </div>
              ))}
            </div>
          ))}
          {checked.bots.map((b) => (
            <div key={b.bot} className="text-text-muted">
              {b.bot}: {b.write_cost} {b.remedy}
            </div>
          ))}
        </div>
      )}
      {!!error && <Alert role="alert" state="danger" text={humanizeError(error)} />}
      <div className="flex items-center gap-3">
        <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void send(true)}>
          {CHECK_AUDIENCE}
        </BusyButton>
        <BusyButton
          type="primary"
          htmlType="button"
          busy={busy}
          aria-disabled={!checked || undefined}
          onClick={() => {
            if (checked) void send(false);
          }}
        >
          {SAVE_AUDIENCE}
        </BusyButton>
        {saved && (
          <span role="status" className="text-sm text-text-muted">
            {AUDIENCE_SAVED}
          </span>
        )}
      </div>
    </section>
  );
}
