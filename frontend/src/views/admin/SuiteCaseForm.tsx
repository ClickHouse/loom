// One case of a regression suite as a form: the fields the New suite dialog and the case
// dialog share, and the case dialog. What a case may not hold is checked by
// `caseErrors`; every other refusal is the server's at Publish.
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { SuiteCase, SuiteCaseKind } from "../../api/suites";
import { ChoiceGroup, fieldError } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { caseErrors, type CaseErrors } from "../../lib/suiteChanges";

/** A case's kind in words, in the order the counts are read. */
export const KINDS: ReadonlyArray<[SuiteCaseKind, string]> = [
  ["expect", "Expected answer"],
  ["decline", "Should decline"],
  ["must_not_state", "Must not state"],
];
/** A kind this build does not hold shows under the server's name for it. */
export const kindLabel = (kind: string) => KINDS.find(([k]) => k === kind)?.[1] ?? kind;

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
  /** A published revision holds the case: a result names its case by this id. */
  idFixed: boolean;
}) {
  const id = useId();
  const set = (patch: Partial<SuiteCase>) => onChange({ ...value, ...patch });
  return (
    <div className="space-y-4">
      <div>
        <TextField
          id={`${id}id`}
          label="Case id"
          value={value.case_id}
          onChange={(v) => set({ case_id: v })}
          readOnly={idFixed}
          {...described(`${id}id-hint`, fieldError(`${id}id-error`, errors.case_id))}
        />
        <p id={`${id}id-hint`} className="mt-1 text-xs text-text-muted">
          {idFixed
            ? "The id of a published case cannot be changed: a result names its case by it."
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
      {value.origin.length > 0 && <OriginRuns origin={value.origin} />}
    </div>
  );
}

/** The origin runs the server served this caller, as text: a run of another namespace is
 *  not a link this page can promise opens. The server sets them; the page does not. */
function OriginRuns({ origin }: { origin: SuiteCase["origin"] }) {
  return (
    <div>
      <div className="text-xs text-text-muted">Origin runs</div>
      <ul aria-label="Origin runs" className="m-0 list-none p-0">
        {origin.map((o) => (
          <li key={`${o.namespace}/${o.run_id}`} className="break-all font-mono text-xs">
            {o.namespace} / {o.run_id}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** The case dialog: a case being added (`suiteCase` null) or edited. Saving records an
 *  unpublished change; nothing is sent before Publish. */
export function SuiteCaseForm({
  suiteCase,
  published,
  others,
  onSave,
  onClose,
}: {
  suiteCase: SuiteCase | null;
  /** A published revision holds the case, so its id is fixed. */
  published: boolean;
  /** The ids of the suite's other cases. */
  others: readonly string[];
  onSave: (next: SuiteCase) => void;
  onClose: () => void;
}) {
  const [draft, setDraft] = useState<SuiteCase>(suiteCase ?? NEW_CASE);
  // Errors show from the first Save on, not while the first value is being typed.
  const [checked, setChecked] = useState(false);
  const next = finished(draft);
  const errors = caseErrors(next, others);
  return (
    <Modal
      open
      onOpenChange={(open) => !open && onClose()}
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
        <CaseFields value={draft} onChange={setDraft} errors={checked ? errors : {}} idFixed={published} />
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
