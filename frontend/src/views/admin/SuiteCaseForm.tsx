// One case of a regression suite as a form: the fields the New suite dialog and the case
// dialog share, and the case dialog. What a case may not hold is checked by
// `caseErrors`; every other refusal is the server's at Publish.
import { useEffect, useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { SuiteCase, SuiteCaseKind } from "../../api/suites";
import { confirmAction } from "../../components/ConfirmDialog";
import { PageLink } from "../../components/PageLink";
import { ChoiceGroup, fieldError } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import type { View } from "../../lib/state";
import { caseErrors, sameCase, type CaseErrors } from "../../lib/suiteChanges";
import { KINDS } from "../../lib/suiteCaseWords";
import { useSuitesScope } from "../../lib/suitesPlace";

const KIND_HINTS: Record<SuiteCaseKind, string> = {
  expect: "The answer must show the expected behaviour.",
  decline: "The agent must decline.",
  must_not_state: "The answer must not make the withdrawn statement.",
};
const KIND_OPTIONS = KINDS.map(([value, label]) => ({ value, label, hint: KIND_HINTS[value] }));

/** A case made in the page: it has no origin run. */
export const NEW_CASE: SuiteCase = {
  case_id: "",
  kind: "expect",
  prompt: "",
  expectation: "",
  withdrawn: "",
  origin: [],
};

/** The case as it is checked and sent: the id without the spaces around it, and no
 *  withdrawn statement on a kind that takes none (its field is not shown). */
export const finished = (c: SuiteCase): SuiteCase => ({
  ...c,
  case_id: c.case_id.trim(),
  withdrawn: c.kind === "must_not_state" ? c.withdrawn : "",
});

/** Asked before a dialog drops text typed into it (Escape, a click beside it, Close, or
 *  leaving the page): true to drop it. `where` follows "What you typed". */
export const discardTyped = (where: string) =>
  confirmAction({
    title: "Discard changes?",
    message: `What you typed ${where} is not saved.`,
    confirmLabel: "Discard",
    cancelLabel: "Keep editing",
    danger: true,
  });

/** A field's error with its hint: both describe the input. */
export function described(hint: string, error: ReturnType<typeof fieldError>) {
  const ids = "aria-describedby" in error ? `${hint} ${error["aria-describedby"]}` : hint;
  return { ...error, "aria-describedby": ids };
}

export function CaseFields({
  value,
  onChange,
  errors,
  idFixed,
}: {
  value: SuiteCase;
  onChange: (next: SuiteCase) => void;
  errors: CaseErrors;
  /** Why the id cannot be changed: a published revision holds the case and a result names
   *  it by this id, or the case is a draft, which the server holds under this id. */
  idFixed: false | "published" | "draft";
}) {
  const id = useId();
  const set = (patch: Partial<SuiteCase>) => onChange({ ...value, ...patch });
  const idHint = {
    published: "The id of a published case cannot be changed: a result names its case by it.",
    draft: "The id of a draft case cannot be changed: the server keeps the runs it was drafted from under it.",
  };
  return (
    <div className="space-y-4">
      <div>
        <TextField
          id={`${id}id`}
          label="Case id"
          value={value.case_id}
          onChange={(v) => set({ case_id: v })}
          readOnly={idFixed !== false}
          {...described(`${id}id-hint`, fieldError(`${id}id-error`, errors.case_id))}
        />
        <p id={`${id}id-hint`} className="mt-1 text-xs text-text-muted">
          {idFixed
            ? idHint[idFixed]
            : "Letters, digits, _ . : and -. The id cannot be changed once the case is published."}
        </p>
      </div>
      <ChoiceGroup label="Kind" value={value.kind} onChange={(kind) => set({ kind })} options={KIND_OPTIONS} />
      <TextAreaField
        id={`${id}prompt`}
        label="Prompt"
        value={value.prompt}
        onChange={(v) => set({ prompt: v })}
        rows={3}
        {...fieldError(`${id}prompt-error`, errors.prompt)}
      />
      <TextAreaField
        id={`${id}expectation`}
        label={value.kind === "expect" ? "Expected behaviour or rubric" : "Expected behaviour or rubric (optional)"}
        value={value.expectation}
        onChange={(v) => set({ expectation: v })}
        rows={3}
        {...fieldError(`${id}expectation-error`, errors.expectation)}
      />
      {value.kind === "must_not_state" && (
        <TextAreaField
          id={`${id}withdrawn`}
          label="Withdrawn statement"
          value={value.withdrawn}
          onChange={(v) => set({ withdrawn: v })}
          rows={2}
          {...fieldError(`${id}withdrawn-error`, errors.withdrawn)}
        />
      )}
      <Origins origin={value.origin} />
    </div>
  );
}

/** The runs and the reports a case was written from, the runs first: each id is the link
 *  to its run on the Runs page or to its report in the Review queue's Reports tab, in the
 *  entry's namespace, which is named beside an entry of another one than the page reads.
 *  A kind with no entry has no list. The server serves an entry only to a caller who can
 *  read its run or its report, and the page sets no origin. */
export function Origins({ origin }: { origin: SuiteCase["origin"] }) {
  const home = useSuitesScope().namespace;
  const runs: OriginEntry[] = origin.flatMap((o) =>
    o.run_id ? [{ id: o.run_id, namespace: o.namespace, view: "runs", query: { run: o.run_id } }] : [],
  );
  const reports: OriginEntry[] = origin.flatMap((o) =>
    o.report_id
      ? [
          {
            id: o.report_id,
            namespace: o.namespace,
            view: "admin:review_queue",
            query: { tab: "reports", report: o.report_id },
          },
        ]
      : [],
  );
  const lists: Array<[string, OriginEntry[]]> = [
    ["Origin runs", runs],
    ["Origin reports", reports],
  ];
  return (
    <>
      {lists
        .filter(([, entries]) => entries.length > 0)
        .map(([label, entries]) => (
          <div key={label}>
            <div className="text-xs text-text-muted">{label}</div>
            <ul aria-label={label} className="m-0 list-none p-0 text-xs">
              {entries.map((entry) => (
                <li
                  key={`${entry.namespace}/${entry.id}`}
                  className="flex flex-wrap items-baseline gap-x-2 wrap-anywhere"
                >
                  <PageLink view={entry.view} query={entry.query} namespace={entry.namespace}>
                    {entry.id}
                  </PageLink>
                  {entry.namespace !== home && <span className="font-mono text-text-muted">{entry.namespace}</span>}
                </li>
              ))}
            </ul>
          </div>
        ))}
    </>
  );
}

/** One origin entry as the page that opens it. */
interface OriginEntry {
  id: string;
  namespace: string;
  view: View;
  query: Record<string, string>;
}

/** The case dialog: a case being added (`suiteCase` null) or edited. Saving records an
 *  unpublished change; nothing is sent before Publish. */
export function SuiteCaseForm({
  suiteCase,
  published,
  drafted = false,
  others,
  onSave,
  onClose,
  onDrafting,
}: {
  suiteCase: SuiteCase | null;
  /** A published revision holds the case, so its id is fixed. */
  published: boolean;
  /** The case is a draft added to the suite: its id is the draft's, and fixed. */
  drafted?: boolean;
  /** The ids of the suite's other cases. */
  others: readonly string[];
  onSave: (next: SuiteCase) => void;
  onClose: () => void;
  /** Whether the form holds typed text that is not saved: the page then asks before it
   *  is left. */
  onDrafting: (drafting: boolean) => void;
}) {
  const opened = suiteCase ?? NEW_CASE;
  const [draft, setDraft] = useState<SuiteCase>(opened);
  // Errors show from the first Save on, not while the first value is being typed.
  const [checked, setChecked] = useState(false);
  const next = finished(draft);
  const errors = caseErrors(next, others);
  const typed = draft.case_id !== opened.case_id || !sameCase(draft, opened);
  useEffect(() => {
    onDrafting(typed);
    return () => onDrafting(false);
  }, [typed, onDrafting]);
  // Escape, a click beside the dialog and Close ask before typed text is dropped. Cancel
  // says so itself.
  const dismiss = async () => {
    if (!typed || (await discardTyped("in this case"))) onClose();
  };
  return (
    <Modal
      open
      onOpenChange={(open) => !open && void dismiss()}
      title={suiteCase ? `Edit case ${suiteCase.case_id}` : "Add case"}
      className="w-full max-w-[640px]"
    >
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          setChecked(true);
          if (Object.keys(errors).length === 0) onSave(next);
        }}
      >
        <CaseFields
          value={draft}
          onChange={setDraft}
          errors={checked ? errors : {}}
          idFixed={published ? "published" : drafted && "draft"}
        />
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit">
            {suiteCase ? "Save case" : "Add case"}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
