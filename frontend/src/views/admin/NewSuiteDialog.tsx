// The New suite dialog: a name, what the suite covers and its first case, published as
// the suite's first revision. More cases are added on the suite's page.
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { publishSuite, type SuiteCase } from "../../api/suites";
import { Alert, fieldError } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { errorLine } from "../../lib/errorWords";
import { useIdentity } from "../../lib/state";
import { caseErrors, SUITE_NAME } from "../../lib/suiteChanges";
import { CaseFields, described, finished, NEW_CASE } from "./SuiteCaseForm";
import { SelectionField } from "./SuiteSelection";

const without = (names: string[], name: string) => names.filter((n) => n !== name);

export function NewSuiteDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  /** The suite exists: its name and the revision the server answered. */
  onCreated: (suite: string, revision: number) => void;
}) {
  const identity = useIdentity();
  const id = useId();
  const [name, setName] = useState("");
  const [keys, setKeys] = useState<string[]>([]);
  const [prefixes, setPrefixes] = useState<string[]>([]);
  const [first, setFirst] = useState<SuiteCase>(NEW_CASE);
  // Errors show from the first Create on.
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  // What the server answered in place of a new suite: the name is taken, or its refusal.
  const [refusal, setRefusal] = useState<string | null>(null);

  const suite = name.trim();
  const firstCase = finished(first);
  const errors = caseErrors(firstCase, []);
  const nameError = SUITE_NAME.test(suite) ? null : "Use lower-case letters, digits, _ . and -, at most 64 characters.";
  const coverError = keys.length + prefixes.length > 0 ? null : "Add at least one memory key or key prefix.";

  const create = async () => {
    setChecked(true);
    if (busy || nameError || coverError || Object.keys(errors).length > 0) return;
    setBusy(true);
    setRefusal(null);
    try {
      const answer = await publishSuite(identity, suite, 0, {
        memory_keys: keys,
        memory_key_prefixes: prefixes,
        cases: [firstCase],
      });
      // A suite of this name with another document: nothing was written.
      if (answer.conflict) setRefusal(`A suite named ${suite} already exists in this namespace. Choose another name.`);
      else onCreated(suite, answer.revision);
    } catch (e) {
      setRefusal(`Couldn't create the suite: ${errorLine(e)}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal open onOpenChange={(open) => !open && !busy && onClose()} title="New suite" className="w-full max-w-[640px]">
      <form
        noValidate
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void create();
        }}
      >
        <div>
          <TextField
            id={`${id}name`}
            label="Name"
            value={name}
            onChange={setName}
            placeholder="finance"
            {...described(`${id}name-hint`, fieldError(`${id}name-error`, checked && nameError))}
          />
          <p id={`${id}name-hint`} className="mt-1 text-xs text-text-muted">
            Lower-case letters, digits, _ . and -, at most 64 characters. The name cannot be changed.
          </p>
        </div>
        <div className="space-y-3">
          <SelectionField
            label="Memory keys"
            addLabel="Add a memory key"
            names={keys}
            onAdd={(n) => setKeys((was) => [...without(was, n), n])}
            onRemove={(n) => setKeys((was) => without(was, n))}
          />
          <SelectionField
            label="Key prefixes"
            addLabel="Add a key prefix"
            names={prefixes}
            onAdd={(n) => setPrefixes((was) => [...without(was, n), n])}
            onRemove={(n) => setPrefixes((was) => without(was, n))}
          />
          {checked && coverError && <Alert role="alert" state="danger" text={coverError} />}
        </div>
        <fieldset className="m-0 min-w-0 border-0 p-0">
          <legend className="mb-2 p-0 text-sm font-semibold">First case</legend>
          <CaseFields value={first} onChange={setFirst} errors={checked ? errors : {}} idFixed={false} />
        </fieldset>
        {refusal && <Alert role="alert" state="danger" text={refusal} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" loading={busy}>
            Create suite
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
