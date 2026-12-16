/**
 * Privacy and retention…'s Exclusion rules section, for a namespace admin: every active rule
 * of the source with its Remove…, which counts what comes back before the typed confirm,
 * and Add a rule, previewed before it is saved and confirmed with the source's name when it
 * deletes stored items. A rule's change and its removal go through
 * `knowledge.source.set_rules` alone.
 */
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { Title } from "@clickhouse/click-ui/Title";
import { setSourceRules, type SetRulesResult } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { Alert, Loading, SectionHeading } from "../components/ui";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { ApiError } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { listTimeTitle } from "../lib/format";
import { useMounted } from "../lib/hooks";
import {
  letBackInRuleConfirm,
  PRIVACY_WORDS,
  retentionNotReady,
  ruleLabel,
  type KnowledgeSourceDetail,
  type RuleOut,
} from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/opAbsent";
import {
  occurrenceWindow,
  previewLines,
  removeRuleLine,
  returnsAtNextSync,
  returnsNowLine,
  RULE_CHOICES,
  RULE_WORDS,
  ruleAddedToast,
  rulesInOrder,
  ruleDeleteLines,
  ruleRemovalLine,
  ruleRowLine,
  ruleRowTail,
  type RuleInput,
  type RuleKind,
} from "../lib/sourceRules";
import { ErrorNote } from "./TaskDialogFrame";

/** The `retry_after_s` of the server's rules fleet gate (`require_rules_fleet`). */
const FLEET_WAIT_S = 30;
/** The server's bound on a rule's note (`source_rules.NOTE_CHARS`). */
const NOTE_CHARS = 200;

/** A refused rules call in words, by its code and `detail.reason`; the server's own words
 *  for a value it refused, and the usual sentence for anything else. */
export function rulesErrorLine(e: unknown): string {
  if (isOpAbsent(e) && !(e instanceof ApiError && e.code === "RESOURCE_NOT_FOUND")) return RULE_WORDS.notSupported;
  if (e instanceof ApiError) {
    const reason = e.detail.reason;
    if (e.code === "AUTH_INSUFFICIENT") return RULE_WORDS.adminOnly;
    if (e.code === "OVERLOADED" && e.detail.retry_after_s === FLEET_WAIT_S) return PRIVACY_WORDS.fleet;
    if (e.code === "RULE_UNCHECKABLE") return RULE_WORDS.uncheckable;
    if (e.code === "BAD_CONFIG" && reason === "rule_limit") return RULE_WORDS.limit;
    if (e.code === "PRECONDITION_FAILED" && reason === "preview_stale") return RULE_WORDS.stale;
    if (e.code === "PRECONDITION_FAILED" && reason === "change_unreadable") return PRIVACY_WORDS.changeUnreadable;
    if (e.code === "CONFIRM_REQUIRED") return PRIVACY_WORDS.typeName;
    if (e.code === "HOLDS_UNREADABLE") return PRIVACY_WORDS.holds;
    if ((e.code === "BAD_CONFIG" || e.code === "RESOURCE_NOT_FOUND") && e.serverMessage) return e.serverMessage;
  }
  return humanizeError(e);
}

/** The add form as typed. */
interface Fields {
  text: string;
  attendee: string;
  meetingId: string;
  date: string;
  timezone: string;
  note: string;
}

function emptyFields(): Fields {
  return {
    text: "",
    attendee: "",
    meetingId: "",
    date: "",
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
    note: "",
  };
}

/** The rule the form asks for; null until its value is complete. An attendee with an "@"
 *  is an email, anything else a name as shown in the meeting. */
export function ruleOf(kind: RuleKind | "", f: Fields): RuleInput | null {
  const note = f.note.trim() ? { note: f.note.trim() } : {};
  const meeting = f.meetingId.replace(/\s+/g, "");
  switch (kind) {
    case "title_contains": {
      const text = f.text.trim();
      return text.length >= 3 && text.length <= 64 ? { kind, value: { text }, ...note } : null;
    }
    case "participant": {
      const who = f.attendee.trim();
      if (!who) return null;
      return { kind, value: who.includes("@") ? { email: who } : { speaker_name: who }, ...note };
    }
    case "meeting":
      return /^\d{9,12}$/.test(meeting) ? { kind, value: { meeting_id: meeting }, ...note } : null;
    case "occurrence":
      if (!/^\d{9,12}$/.test(meeting) || !occurrenceWindow(f.date.trim(), f.timezone.trim())) return null;
      return { kind, value: { meeting_id: meeting, date: f.date.trim(), timezone: f.timezone.trim() }, ...note };
  }
  return null;
}

type Step =
  | { kind: "list" }
  | { kind: "form" }
  | { kind: "counting" }
  | { kind: "preview"; rule: RuleInput; out: SetRulesResult; stale: boolean }
  | { kind: "removing"; rules: RuleOut[]; out: SetRulesResult };

export function SourceRulesSection({
  org,
  namespace,
  detail,
  openAt,
  onWritten,
}: {
  org: string;
  namespace: string;
  /** The source as inspect answered an admin: `rules` holds its active rules. */
  detail: KnowledgeSourceDetail & { rules: RuleOut[] };
  /** Opened from a rule's Open the rule: that rule's Remove… takes the focus; an id no
   *  longer listed, or "", the section's heading. */
  openAt?: { rule: string };
  /** The server took a change: the source is read again. */
  onWritten: () => void;
}) {
  const { name, kind } = detail;
  const id = { org, namespace };
  const mounted = useMounted();
  const headingId = useId();
  const stepId = useId();
  const [step, setStep] = useState<Step>({ kind: "list" });
  const [choice, setChoice] = useState<RuleKind | "">("");
  const [fields, setFields] = useState<Fields>(emptyFields);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const removeButtons = useRef(new Map<string, HTMLButtonElement>());
  const rules = rulesInOrder(detail.rules);
  const unreadable = rules.filter((r) => r.kind === "unreadable");
  const choices = RULE_CHOICES[kind];

  // Open the rule: its Remove… takes the focus once the rows are drawn.
  const opened = useRef(false);
  useEffect(() => {
    if (!openAt || opened.current) return;
    opened.current = true;
    const button = openAt.rule ? removeButtons.current.get(openAt.rule) : undefined;
    const target = button ?? document.getElementById(headingId);
    target?.scrollIntoView?.({ block: "nearest" });
    target?.focus();
  }, [openAt, headingId]);

  // A new step takes the focus to what replaced the button that was pressed.
  const moved = useRef(false);
  useEffect(() => {
    if (!moved.current) return;
    moved.current = false;
    document.getElementById(stepId)?.focus();
  }, [step, stepId]);
  const go = (next: Step) => {
    moved.current = true;
    setTyped("");
    setStep(next);
  };
  const back = () => {
    setError(null);
    go({ kind: "list" });
  };

  const preview = async (rule: RuleInput, stale = false) => {
    setError(null);
    go({ kind: "counting" });
    try {
      const out = await setSourceRules(id, name, { add: [rule], dry_run: true });
      if (mounted.current) go({ kind: "preview", rule, out, stale });
    } catch (e) {
      if (!mounted.current) return;
      setError(rulesErrorLine(e));
      go({ kind: "form" });
    }
  };

  const add = async (rule: RuleInput, out: SetRulesResult) => {
    setBusy(true);
    setError(null);
    const would = out.would_delete;
    try {
      const done = await setSourceRules(
        id,
        name,
        would ? { add: [rule], confirm: typed.trim(), preview_sha256: would.preview_sha256 } : { add: [rule] },
      );
      if (!mounted.current) return;
      toast(ruleAddedToast(name, done.pending_changes), "ok");
      onWritten();
    } catch (e) {
      if (!mounted.current) return;
      // The stored items moved since the preview, or a rule that matched nothing now
      // matches: a new preview shows them.
      const stale = e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "preview_stale";
      const asks = e instanceof ApiError && e.code === "CONFIRM_REQUIRED" && !would;
      if (stale || asks) void preview(rule, true);
      else setError(rulesErrorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const startRemoval = async (chosen: RuleOut[]) => {
    setError(null);
    go({ kind: "counting" });
    try {
      const out = await setSourceRules(id, name, { remove: chosen.map((r) => r.rule_id), dry_run: true });
      if (mounted.current) go({ kind: "removing", rules: chosen, out });
    } catch (e) {
      if (!mounted.current) return;
      setError(rulesErrorLine(e));
      go({ kind: "list" });
    }
  };

  const remove = async (chosen: RuleOut[]) => {
    setBusy(true);
    setError(null);
    try {
      const out = await setSourceRules(id, name, { remove: chosen.map((r) => r.rule_id), confirm: typed.trim() });
      if (!mounted.current) return;
      toast(out.removed || `Removed the exclusion rule from ${name}.`, "ok");
      onWritten();
    } catch (e) {
      if (mounted.current) setError(rulesErrorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const typedName = (
    <TextField
      label={
        <>
          Type <span className="font-mono">{name}</span> to confirm
        </>
      }
      value={typed}
      autoComplete="off"
      onChange={setTyped}
    />
  );
  const actions = (children: ReactNode) => <div className="flex flex-wrap justify-end gap-2">{children}</div>;
  const cancel = (
    <Button type="secondary" htmlType="button" disabled={busy} onClick={back}>
      Cancel
    </Button>
  );

  let body: ReactNode;
  switch (step.kind) {
    case "counting":
      body = (
        <div id={stepId} tabIndex={-1}>
          <Loading label="Counting what this rule matches" />
        </div>
      );
      break;
    case "form": {
      const rule = ruleOf(choice, fields);
      body = (
        <div className="space-y-3">
          <Title type="h4" size="sm" id={stepId} tabIndex={-1}>
            {RULE_WORDS.addRule}
          </Title>
          <ChoiceGroup
            label="Rule"
            value={choice}
            onChange={(v) => {
              setError(null);
              setChoice(v);
            }}
            options={(choices ?? []).map((c) => ({ value: c.kind, label: c.label }))}
          />
          {choice && <RuleFields kind={choice} fields={fields} onFields={setFields} />}
          {actions(
            <>
              {cancel}
              <Button type="primary" htmlType="button" disabled={!rule} onClick={() => rule && void preview(rule)}>
                {RULE_WORDS.preview}
              </Button>
            </>,
          )}
        </div>
      );
      break;
    }
    case "preview":
      body = (
        <PreviewStep
          step={step}
          stepId={stepId}
          kind={kind}
          name={name}
          typedName={typedName}
          busy={busy}
          typed={typed}
          cancel={cancel}
          onAdd={() => void add(step.rule, step.out)}
        />
      );
      break;
    case "removing":
      body = (
        <RemovalStep
          step={step}
          stepId={stepId}
          kind={kind}
          name={name}
          typedName={typedName}
          busy={busy}
          typed={typed}
          cancel={cancel}
          onRemove={() => void remove(step.rules)}
        />
      );
      break;
    case "list":
      body = (
        <div className="space-y-3">
          {unreadable.length > 0 ? (
            <div className="space-y-2">
              <Alert state="warning" text={RULE_WORDS.unreadable} />
              <Button type="secondary" htmlType="button" onClick={() => void startRemoval(unreadable)}>
                {RULE_WORDS.removeUnreadable}
              </Button>
            </div>
          ) : (
            detail.sync.reason === "exclusion_rules_unreadable" && (
              <Alert state="warning" text={RULE_WORDS.rulesUnread} />
            )
          )}
          {rules.length === 0 ? (
            <p className="text-sm text-text-muted">{RULE_WORDS.empty}</p>
          ) : (
            <ul className="divide-y divide-border">
              {rules.map((r) => (
                <li key={r.rule_id} className="flex items-start gap-2 py-1.5 text-sm" data-rule={r.rule_id}>
                  <div className="min-w-0 flex-1">
                    <p className="break-words">
                      {r.kind === "document" && !r.note ? (
                        // A rule added from the CLI may have no note: its address, in mono.
                        <>
                          One document: <span className="font-mono break-all">{ruleLabel(r)}</span>
                          {ruleRowTail(r)}
                        </>
                      ) : (
                        ruleRowLine(r)
                      )}
                    </p>
                    {r.kind !== "document" && r.kind !== "unreadable" && (
                      <p className="text-xs text-text-muted">{ruleRemovalLine(r, kind)}</p>
                    )}
                  </div>
                  <Button
                    ref={(el: HTMLButtonElement | null) => {
                      if (el) removeButtons.current.set(r.rule_id, el);
                      else removeButtons.current.delete(r.rule_id);
                    }}
                    type="secondary"
                    htmlType="button"
                    className="shrink-0"
                    aria-label={`Remove rule ${r.rule_id}: ${ruleLabel(r)}`}
                    onClick={() => void startRemoval([r])}
                  >
                    {RULE_WORDS.remove}
                  </Button>
                </li>
              ))}
            </ul>
          )}
          {choices ? (
            actions(
              <Button
                type="secondary"
                htmlType="button"
                onClick={() => {
                  setError(null);
                  setChoice(choices.length === 1 ? choices[0]!.kind : "");
                  setFields(emptyFields());
                  go({ kind: "form" });
                }}
              >
                {RULE_WORDS.addRule}
              </Button>,
            )
          ) : (
            <p className="text-xs text-text-muted">{retentionNotReady(kind)}</p>
          )}
        </div>
      );
      break;
  }

  return (
    <section className="space-y-3">
      <SectionHeading label={RULE_WORDS.heading} level={3} id={headingId} focusable />
      {body}
      {error && <ErrorNote>{error}</ErrorNote>}
    </section>
  );
}

/** The fields of one rule kind. */
function RuleFields({ kind, fields, onFields }: { kind: RuleKind; fields: Fields; onFields: (f: Fields) => void }) {
  const hintId = useId();
  const noteId = useId();
  const set = (patch: Partial<Fields>) => onFields({ ...fields, ...patch });
  const window = kind === "occurrence" ? occurrenceWindow(fields.date.trim(), fields.timezone.trim()) : "";
  return (
    <div className="space-y-3">
      {kind === "title_contains" && (
        <div>
          <TextField
            label="Title contains"
            value={fields.text}
            maxLength={64}
            onChange={(v) => set({ text: v })}
            aria-describedby={hintId}
          />
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {RULE_WORDS.titleHelp}
          </p>
        </div>
      )}
      {kind === "participant" && (
        <div>
          <TextField
            label="Attendee's email or name"
            value={fields.attendee}
            onChange={(v) => set({ attendee: v })}
            aria-describedby={hintId}
          />
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {RULE_WORDS.attendeeHelp}
          </p>
        </div>
      )}
      {(kind === "meeting" || kind === "occurrence") && (
        <div>
          <TextField
            label="Meeting ID"
            value={fields.meetingId}
            inputMode="numeric"
            onChange={(v) => set({ meetingId: v })}
            aria-describedby={hintId}
          />
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {RULE_WORDS.meetingIdHelp}
          </p>
        </div>
      )}
      {kind === "occurrence" && (
        <>
          <TextField
            label="Date (YYYY-MM-DD)"
            value={fields.date}
            placeholder="2026-12-20"
            onChange={(v) => set({ date: v })}
          />
          <TextField label="Time zone" value={fields.timezone} onChange={(v) => set({ timezone: v })} />
          {window && <p className="text-xs text-text-muted">The day reads {window}.</p>}
        </>
      )}
      <div>
        <TextField
          label="Note (optional)"
          value={fields.note}
          maxLength={NOTE_CHARS}
          onChange={(v) => set({ note: v })}
          aria-describedby={noteId}
        />
        <p id={noteId} className="mt-1 text-xs text-text-muted">
          {RULE_WORDS.noteHelp}
        </p>
      </div>
    </div>
  );
}

/** An added rule's dry run: what it matches, then Add rule, or its typed confirm when it
 *  deletes stored items. */
function PreviewStep({
  step,
  stepId,
  kind,
  name,
  typedName,
  typed,
  busy,
  cancel,
  onAdd,
}: {
  step: Extract<Step, { kind: "preview" }>;
  stepId: string;
  kind: string;
  name: string;
  typedName: ReactNode;
  typed: string;
  busy: boolean;
  cancel: ReactNode;
  onAdd: () => void;
}) {
  const { out, rule } = step;
  const first = out.previews[0];
  const would = out.would_delete;
  const repeats = !!first?.rule_id && !would;
  return (
    <div className="space-y-3">
      {would ? (
        <Title type="h4" size="sm" id={stepId} tabIndex={-1} className="wrap-anywhere">
          Add this exclusion rule to <span className="font-mono">{name}</span>?
        </Title>
      ) : (
        <Title type="h4" size="sm" id={stepId} tabIndex={-1} className="wrap-anywhere">
          {ruleLabel(rule)}
        </Title>
      )}
      {step.stale && <Alert state="warning" text={RULE_WORDS.stale} />}
      {first &&
        previewLines(first, kind, rule).map((line) => (
          <p key={line} className="text-sm">
            {line}
          </p>
        ))}
      {!!first?.sample.length && (
        <ul className="max-h-48 overflow-y-auto divide-y divide-border text-xs">
          {first.sample.map((s, i) => (
            <li key={`${s.title}:${i}`} className="py-1">
              <span className="block break-words">{s.title}</span>
              <span className="block text-text-muted break-words">
                {[
                  s.first_line && s.first_line !== s.title ? s.first_line : "",
                  listTimeTitle(s.item_time),
                  `${s.matched_field}: ${s.matched_text}`,
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </span>
            </li>
          ))}
        </ul>
      )}
      {would &&
        ruleDeleteLines(would, out.previews).map((line) => (
          <p key={line} className="text-sm">
            {line}
          </p>
        ))}
      {would && typedName}
      <div className="flex flex-wrap justify-end gap-2">
        {cancel}
        {!repeats &&
          (would ? (
            <Button type="danger" htmlType="button" loading={busy} disabled={typed.trim() !== name} onClick={onAdd}>
              {RULE_WORDS.deleteAndAdd}
            </Button>
          ) : (
            <Button type="primary" htmlType="button" loading={busy} onClick={onAdd}>
              {RULE_WORDS.add}
            </Button>
          ))}
      </div>
    </div>
  );
}

/** A removal's confirm: what comes back now and from the next sync, then the typed name. A
 *  document rule's asks to let its document back in. */
function RemovalStep({
  step,
  stepId,
  kind,
  name,
  typedName,
  typed,
  busy,
  cancel,
  onRemove,
}: {
  step: Extract<Step, { kind: "removing" }>;
  stepId: string;
  kind: string;
  name: string;
  typedName: ReactNode;
  typed: string;
  busy: boolean;
  cancel: ReactNode;
  onRemove: () => void;
}) {
  const { out, rules } = step;
  const only = rules.length === 1 ? rules[0] : undefined;
  let title: ReactNode;
  let lines: string[];
  let label: string;
  if (only?.kind === "document") {
    const asked = letBackInRuleConfirm(ruleLabel(only), name, kind);
    title = asked.title;
    lines = [asked.message];
    label = asked.confirmLabel;
  } else if (only && only.kind !== "unreadable") {
    title = RULE_WORDS.removeTitle;
    lines = [removeRuleLine(only, kind), returnsNowLine(out.returns_now, out.returns_now_exact, kind)];
    label = RULE_WORDS.removeRule;
  } else {
    title = RULE_WORDS.removeUnreadableConfirm;
    lines = [returnsAtNextSync(out.returns_now, out.returns_now_exact)];
    label = only ? RULE_WORDS.removeRule : RULE_WORDS.removeUnreadable;
  }
  return (
    <div className="space-y-3">
      <Title type="h4" size="sm" id={stepId} tabIndex={-1} className="wrap-anywhere">
        {title}
      </Title>
      {lines.filter(Boolean).map((line) => (
        <p key={line} className="text-sm">
          {line}
        </p>
      ))}
      {typedName}
      <div className="flex flex-wrap justify-end gap-2">
        {cancel}
        <Button type="primary" htmlType="button" loading={busy} disabled={typed.trim() !== name} onClick={onRemove}>
          {label}
        </Button>
      </div>
    </div>
  );
}
