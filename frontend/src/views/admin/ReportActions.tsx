import { useEffect, useId, useLayoutEffect, useRef, useState, type FocusEvent, type FormEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { addEvidence, updateReport, type ReportDetail, type ReportState } from "../../api/reports";
import { toast } from "../../components/Toast";
import { ChoiceGroup, fieldError, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { OPEN_STATES } from "../../lib/reportWords";
import { useOpReason } from "../../lib/useOpReason";

/** What an opened report offers: a maintainer's five actions, a link to another report,
 *  and the reporter's evidence. */
type Control = "take" | "release" | "request_evidence" | "dismiss" | "reopen" | "link" | "evidence";
type Reasoned = "request_evidence" | "dismiss" | "reopen";
type EvidenceKind = "run" | "gap";

/** The maintainer's controls in the order they are drawn, each with the states it is
 *  offered in (null for every state). The server holds the rule
 *  (`server/knowledge/domain/reports.py`): this only keeps a button it would refuse out of
 *  view, and a state this build does not know is offered none of the five actions. Take is
 *  left off a taken report, where the server would write a version that changes nothing
 *  for its assignee. */
const MAINTAINER: readonly [Exclude<Control, "evidence">, readonly ReportState[] | null][] = [
  ["take", ["open", "needs_evidence"]],
  ["release", ["taken"]],
  ["request_evidence", OPEN_STATES],
  ["dismiss", OPEN_STATES],
  ["reopen", ["resolved", "dismissed"]],
  ["link", null],
];

const LABEL: Record<Control, string> = {
  take: "Take",
  release: "Release",
  request_evidence: "Ask for evidence",
  dismiss: "Dismiss",
  reopen: "Reopen",
  link: "Link a related report",
  evidence: "Add evidence",
};

const DONE: Record<Control, string> = {
  take: "Taken",
  release: "Released",
  request_evidence: "Evidence requested",
  dismiss: "Dismissed",
  reopen: "Reopened",
  link: "Linked",
  evidence: "Evidence added",
};

const REASON_LABEL: Record<Reasoned, string> = {
  dismiss: "Why is this dismissed?",
  request_evidence: "What evidence is needed?",
  reopen: "Why is this reopened?",
};

/** The send button of each form, named apart from the control that opens the form. */
const SEND: Record<Reasoned | "link" | "evidence", string> = {
  dismiss: "Dismiss report",
  request_evidence: "Send request",
  reopen: "Reopen report",
  link: "Link report",
  evidence: "Send evidence",
};

/** The op's bounds: `reason` and `report_id` of `knowledge.reports.update`. */
const REASON_MAX = 2000;
const REPORT_ID_MAX = 64;

/** The server's rule for the id of an evidence reference. */
const EVIDENCE_ID = /^[A-Za-z0-9._:-]{1,128}$/;
const EVIDENCE_ID_WORDS = "An id is 1 to 128 letters, digits, '.', '_', ':' or '-'.";
const EVIDENCE_KINDS = [
  { value: "run", label: "Run" },
  { value: "gap", label: "Knowledge gap" },
] as const;

/** Why every other control is unavailable while one write runs. */
const WRITING = "Wait for the change that is being made.";
const CHANGED_ELSEWHERE = "This report changed elsewhere. Check it and try again.";
const GONE_REASON = "The reason will not be shown while the item is gone.";

const isReasoned = (control: Control): control is Reasoned => control in REASON_LABEL;

/** The reference of one piece of evidence, or null for an id the server would refuse. A
 *  pasted reference of the chosen kind loses its prefix once, so it is not doubled. */
function evidenceReference(kind: EvidenceKind, typed: string): string | null {
  const text = typed.trim();
  const id = text.startsWith(`${kind}:`) ? text.slice(kind.length + 1) : text;
  return EVIDENCE_ID.test(id) ? `${kind}:${id}` : null;
}

export interface ReportActionsProps {
  org: string;
  namespace: string;
  /** The report as the dialog read it. */
  report: ReportDetail;
  /** Read the report again; settles when the read does. */
  onReread: () => Promise<void>;
  /** A write was made: read the report again, and the list behind it. */
  onWritten: () => Promise<void>;
}

/**
 * The acts on one opened report: a row of buttons and at most one open form. An
 * administrator takes, releases, asks for evidence on, dismisses and reopens the report and
 * links another to it; its reporter adds evidence while the report waits for it.
 *
 * The server holds every rule. A button is in view for what the report's state allows, and
 * the reporter's for a report the server says the caller filed (`filed_by_me`): no name is
 * compared here. A control the caller's role cannot use stays in view with its reason.
 * Every update names the version that was read, so a report another person changed is read
 * again and shown, never written over. One write runs at a time, with the other controls
 * in view and unavailable so the keyboard keeps its place; nothing is sent again without a
 * press; and a refusal is one line in the server's words under the form, which keeps what
 * was typed. The report on screen is always one the server answered: after a write it is
 * read again, and nothing is drawn ahead of that read. A refusal that is no version
 * conflict reads nothing again, so the next press still names the version on screen and a
 * change made meanwhile is refused and shown, not written over.
 */
export function ReportActions({ org, namespace, report, onReread, onWritten }: ReportActionsProps) {
  const updateReason = useOpReason("knowledge.reports.update", namespace);
  const evidenceReason = useOpReason("knowledge.reports.evidence", namespace);
  const [form, setForm] = useState<Exclude<Control, "take" | "release"> | null>(null);
  const [text, setText] = useState("");
  const [kind, setKind] = useState<EvidenceKind>("run");
  const [invalid, setInvalid] = useState(false);
  const [line, setLine] = useState<string | null>(null);
  // The control whose write, or the read after it, is running.
  const [sending, setSending] = useState<Control | null>(null);
  // Set before the first render that shows `sending`: a second press in the same turn sends nothing.
  const inFlight = useRef(false);
  const group = useRef<HTMLFieldSetElement>(null);
  // The control or form the keyboard was last in, while it is inside this component.
  const held = useRef<string | null>(null);
  const formId = useId();
  const hintId = useId();
  const errorId = useId();

  const state = report.state;
  const maintainer = MAINTAINER.filter(([, states]) => states === null || states.includes(state)).map(([c]) => c);
  // The reporter is whom the server says, and only while the report waits for evidence.
  const reporter = state === "needs_evidence" && report.filed_by_me === true;
  const offered: Control[] = reporter ? [...maintainer, "evidence"] : maintainer;
  // A form whose action the report no longer offers is closed, with its text.
  const open = form !== null && offered.includes(form) ? form : null;
  useEffect(() => {
    if (form !== null && open === null) {
      setForm(null);
      setText("");
    }
  }, [form, open]);

  // The field of a form that opened takes the focus.
  useEffect(() => {
    if (open)
      group.current?.querySelector<HTMLElement>("[data-form] textarea, [data-form] input[type='text']")?.focus();
  }, [open]);
  // A control or a form that left while it held the focus hands it on: a form to the
  // control that opened it, a control that is gone to the row.
  useLayoutEffect(() => {
    const row = group.current;
    if (!row || held.current === null) return;
    if (document.activeElement && document.activeElement !== document.body) return;
    (row.querySelector<HTMLElement>(`button[data-control="${held.current}"]`) ?? row).focus();
  });
  const noteFocus = (e: FocusEvent<HTMLElement>) => {
    const at = e.target.closest<HTMLElement>("[data-control], [data-form]");
    held.current = at?.dataset.control ?? at?.dataset.form ?? "";
  };
  const noteBlur = (e: FocusEvent<HTMLElement>) => {
    // Focus that went elsewhere is not handed back; focus that went nowhere may be a
    // control that was removed.
    if (e.relatedTarget instanceof Node && !e.currentTarget.contains(e.relatedTarget)) held.current = null;
  };

  const show = (control: Exclude<Control, "take" | "release">) => {
    setForm(open === control ? null : control);
    setText("");
    setInvalid(false);
    setLine(null);
  };

  const send = async (control: Control) => {
    if (inFlight.current) return;
    const scope = { org, namespace };
    const typed = text.trim();
    let write: () => Promise<unknown>;
    if (control === "evidence") {
      if (!typed) return;
      const reference = evidenceReference(kind, typed);
      if (reference === null) return void setInvalid(true);
      write = () => addEvidence(scope, report.report_id, [reference]);
    } else {
      if (control !== "take" && control !== "release" && !typed) return;
      const change =
        control === "link"
          ? { related: [typed] }
          : isReasoned(control)
            ? { action: control, reason: typed }
            : { action: control };
      write = () => updateReport(scope, report.report_id, { ...change, expected_version: report.version });
    }
    inFlight.current = true;
    setSending(control);
    setLine(null);
    try {
      await write();
      setForm(null);
      setText("");
      toast(DONE[control], "ok");
      await onWritten();
    } catch (e) {
      // The report is at another version: it is read again and shown, and nothing is resent.
      if (e instanceof ApiError && e.status === 409 && e.code === "PRECONDITION_FAILED") {
        setLine(CHANGED_ELSEWHERE);
        await onReread();
      } else {
        setLine(errorLine(e));
        // The read says, in the dialog's own way, that the report is not there.
        if (e instanceof ApiError && e.status === 404) await onReread();
      }
    } finally {
      inFlight.current = false;
      setSending(null);
    }
  };

  const locked = sending !== null;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (open) void send(open);
  };
  const reasonOf = (control: Control) => (control === "evidence" ? evidenceReason : updateReason);
  const typed = (value: string) => {
    setText(value);
    setInvalid(false);
  };

  return (
    // biome-ignore lint/a11y/noNoninteractiveElementInteractions: the group only notes where the focus is, to hand it on; it takes no press and no key
    <fieldset
      ref={group}
      aria-label="Report actions"
      tabIndex={-1}
      className="m-0 min-w-0 space-y-3 border-0 p-0"
      onFocus={noteFocus}
      onBlur={noteBlur}
    >
      <div className="flex flex-wrap gap-2">
        {offered.map((control) =>
          control === "take" || control === "release" ? (
            <Unavailable key={control} reason={reasonOf(control) ?? (locked && sending !== control ? WRITING : null)}>
              <BusyButton
                type="secondary"
                htmlType="button"
                data-control={control}
                busy={sending === control}
                onClick={() => void send(control)}
              >
                {LABEL[control]}
              </BusyButton>
            </Unavailable>
          ) : (
            <Unavailable key={control} reason={reasonOf(control) ?? (locked ? WRITING : null)}>
              <Button
                type="secondary"
                htmlType="button"
                data-control={control}
                aria-expanded={open === control}
                aria-controls={open === control ? formId : undefined}
                onClick={() => show(control)}
              >
                {LABEL[control]}
              </Button>
            </Unavailable>
          ),
        )}
      </div>
      {open && (
        <form id={formId} data-form={open} className="space-y-3" onSubmit={submit} noValidate>
          {open === "evidence" && updateReason === null && (
            <ChoiceGroup
              label="Reference"
              value={kind}
              onChange={(next) => {
                setKind(next);
                setInvalid(false);
              }}
              options={EVIDENCE_KINDS}
              disabled={locked}
              inline
            />
          )}
          {isReasoned(open) ? (
            <div>
              <TextAreaField
                label={REASON_LABEL[open]}
                value={text}
                onChange={typed}
                readOnly={locked}
                maxLength={REASON_MAX}
                rows={3}
                aria-describedby={open === "dismiss" && report.target_readable === false ? hintId : undefined}
              />
              {open === "dismiss" && report.target_readable === false && (
                <p id={hintId} className="m-0 mt-1 text-xs text-text-muted">
                  {GONE_REASON}
                </p>
              )}
            </div>
          ) : open === "link" ? (
            <TextField
              type="text"
              label="Report id"
              value={text}
              onChange={typed}
              readOnly={locked}
              maxLength={REPORT_ID_MAX}
              autoComplete="off"
              spellCheck={false}
            />
          ) : (
            <TextField
              type="text"
              label={kind === "gap" ? "Gap id" : "Run id"}
              value={text}
              onChange={typed}
              readOnly={locked}
              autoComplete="off"
              spellCheck={false}
              {...fieldError(errorId, invalid ? EVIDENCE_ID_WORDS : null)}
            />
          )}
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="secondary" htmlType="button" disabled={locked} onClick={() => show(open)}>
              Cancel
            </Button>
            <BusyButton
              type={open === "dismiss" ? "danger" : "primary"}
              htmlType="submit"
              busy={sending === open}
              disabled={!text.trim()}
            >
              {SEND[open]}
            </BusyButton>
          </div>
        </form>
      )}
      {line && (
        <p role="alert" className="m-0 text-sm">
          {line}
        </p>
      )}
    </fieldset>
  );
}
