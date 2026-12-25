// The Contract section's two admin writes, each one `knowledge.source.update`: the rung a
// data set is read at and what reads do once the deletion clock is past its bound.
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import type { Identity } from "../../api";
import type { DataSetView, ModeView, RungView } from "../../api/catalog";
import { updateKnowledgeSource, type KnowledgeSourceUpdateChanges } from "../../api/knowledgeSources";
import { ChoiceGroup, described, fieldError } from "../../components/ui";
import { docsText } from "../../lib/docsText";
import { humanizeError } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";
import { useMounted } from "../../lib/hooks";
import { notAppliedLine, refusedField, requireApplied, type AppliedOpts } from "../../lib/notApplied";
import { RUNG_AMOUNT, rungChoice, rungsUpTo, rungWords } from "../../lib/sourceContract";

type Scope = Pick<Identity, "org" | "namespace">;

// The choice's value for "Use computed": no rung has this name.
const COMPUTED = "computed";

/** What a save's failure shows under its control. `unsaved`: the control keeps the value,
 *  which the server did not store. */
interface Failure {
  words: string;
  unsaved: boolean;
}

/** Send one contract field of the update; a failure is a Failure, never thrown. A server
 *  that does not know the field names it in `ignored_args`, or refuses it with a validation
 *  422: not applied, so the control keeps its value. A refusal of the value (BAD_CONFIG)
 *  returns the control to what is stored. */
async function save(
  scope: Scope,
  name: string,
  field: "modes" | "deletion_lag_action",
  changes: KnowledgeSourceUpdateChanges,
  opts: AppliedOpts,
): Promise<Failure | null> {
  try {
    requireApplied("knowledge.source.update", await updateKnowledgeSource(scope, name, changes), [field], opts);
    return null;
  } catch (e) {
    const refused = refusedField(e, [field]);
    if (refused) return { words: notAppliedLine([refused], opts), unsaved: true };
    const value = e instanceof ApiError && e.status === 422;
    return { words: humanizeError(e), unsaved: !value };
  }
}

/** Two rungs, or two absent choices, are the same choice. */
function sameRung(a: RungView | null, b: RungView | null): boolean {
  if (a === null || b === null) return a === b;
  return a.name === b.name && a.days === b.days && a.ttl_s === b.ttl_s;
}

/** The amount a choice of `name` starts with: the admin's choice of that name, else the
 *  capability ceiling's, else none. */
function amountFor(name: string, mode: ModeView): string {
  const of = (rung: RungView | null) =>
    rung?.name !== name ? null : name === "rolling" ? rung.days : name === "cache" ? rung.ttl_s : null;
  const amount = of(mode.admin_choice) ?? of(mode.capability_ceiling);
  return amount == null ? "" : String(amount);
}

/** Each data set's mode: the rung it is read at, its two ceilings and the admin's choice,
 *  then for a source that is not read through a rolling window a choice per data set. */
export function ModeChoices({
  scope,
  name,
  dataSets,
  rolling,
  onChanged,
}: {
  scope: Scope;
  name: string;
  dataSets: DataSetView[];
  /** The source's mode is its rolling window, which the server keeps the rung of. */
  rolling: boolean;
  onChanged: () => void;
}) {
  if (dataSets.length === 0) return null;
  return (
    <div className="space-y-2">
      <table className="w-full text-left text-xs">
        <caption className="sr-only">Mode per data set</caption>
        <thead>
          <tr className="text-text-muted">
            {["Data set", "Mode", "Capability ceiling", "Terms ceiling", "Admin choice"].map((label) => (
              <th key={label} scope="col" className="py-0.5 pr-3 font-normal">
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {dataSets.map(({ name: set, mode }) => (
            <tr key={set}>
              <th scope="row" className="py-0.5 pr-3 font-normal">
                {set}
              </th>
              <td className="py-0.5 pr-3">{rungWords(mode.computed)}</td>
              <td className="py-0.5 pr-3">{rungWords(mode.capability_ceiling)}</td>
              <td className="py-0.5 pr-3">{rungWords(mode.terms_ceiling)}</td>
              <td className="py-0.5">{mode.admin_choice ? rungWords(mode.admin_choice) : "Use computed"}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {rolling ? (
        <p className="m-0 text-xs text-text-muted">Its rolling window sets its mode.</p>
      ) : (
        dataSets.map((set) => (
          // A stored choice that changes starts the control again from it.
          <ModeChoice
            key={`${set.name}:${JSON.stringify(set.mode.admin_choice)}`}
            scope={scope}
            name={name}
            set={set}
            onChanged={onChanged}
          />
        ))
      )}
    </div>
  );
}

/** One data set's choice: Use computed or a rung up to its capability ceiling, with the days
 *  of a rolling rung or the time to live of a cache, and Save. */
function ModeChoice({
  scope,
  name,
  set,
  onChanged,
}: {
  scope: Scope;
  name: string;
  set: DataSetView;
  onChanged: () => void;
}) {
  const mounted = useMounted();
  const helpId = useId();
  const errorId = useId();
  const { mode } = set;
  const stored = mode.admin_choice;
  const [choice, setChoice] = useState(stored?.name ?? "");
  const [amount, setAmount] = useState(amountFor(choice, mode));
  const [failure, setFailure] = useState<Failure | null>(null);
  const [busy, setBusy] = useState(false);

  const rungs = rungsUpTo(mode.capability_ceiling.name);
  // A stored choice above the ceiling now stays shown as chosen.
  if (stored && !rungs.includes(stored.name)) rungs.push(stored.name);
  const bounds = Object.hasOwn(RUNG_AMOUNT, choice) ? RUNG_AMOUNT[choice] : null;
  const n = Number(amount);
  const inRange = amount.trim() !== "" && Number.isInteger(n) && bounds !== null && n >= bounds.min && n <= bounds.max;
  // undefined while the amount the rung needs is not a whole number in its range.
  const next = bounds === null ? rungChoice(choice, null) : inRange ? rungChoice(choice, n) : undefined;
  const changed = next !== undefined && !sameRung(next, stored);

  const reset = (picked: string) => {
    setChoice(picked);
    setAmount(amountFor(picked, mode));
  };
  const pick = (value: string) => {
    reset(value === COMPUTED ? "" : value);
    setFailure(null);
  };
  const submit = async () => {
    if (next === undefined) return;
    setBusy(true);
    setFailure(null);
    const failed = await save(scope, name, "modes", { modes: { [set.name]: next } }, { governance: true });
    if (!mounted.current) return;
    setBusy(false);
    if (!failed) return onChanged();
    setFailure(failed);
    if (!failed.unsaved) reset(stored?.name ?? "");
  };

  return (
    <div className="space-y-2">
      <ChoiceGroup
        label={`Admin choice for ${set.name}`}
        inline
        value={choice || COMPUTED}
        onChange={pick}
        disabled={busy}
        options={[{ value: COMPUTED, label: "Use computed" }, ...rungs.map((rung) => ({ value: rung, label: rung }))]}
      />
      {bounds && (
        <div>
          <NumberField
            label={bounds.label}
            value={amount}
            onChange={(value: string) => {
              setAmount(value);
              setFailure(null);
            }}
            disabled={busy}
            {...described(
              helpId,
              fieldError(errorId, amount.trim() !== "" && !inRange ? `Enter ${bounds.help}.` : null),
            )}
          />
          <p id={helpId} className="m-0 mt-1 text-xs text-text-muted">
            {bounds.help}
          </p>
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="secondary"
          htmlType="button"
          aria-label={`Save the mode of ${set.name}`}
          loading={busy}
          disabled={busy || !changed}
          onClick={submit}
        >
          Save
        </Button>
        {failure?.unsaved && <span className="text-xs text-text-muted">Not saved.</span>}
      </div>
      {failure && <p className="m-0 text-xs text-danger">{failure.words}</p>}
    </div>
  );
}

const ACTIONS = [
  { value: "flag", label: "Flag" },
  { value: "withhold", label: "Withhold" },
];

/** What reads do once the source's deletion clock is past its bound, with the field's
 *  help, and Save. */
export function DeletionAction({
  scope,
  name,
  action,
  onChanged,
}: {
  scope: Scope;
  name: string;
  action: string;
  onChanged: () => void;
}) {
  return <DeletionChoice key={action} scope={scope} name={name} action={action} onChanged={onChanged} />;
}

function DeletionChoice({
  scope,
  name,
  action,
  onChanged,
}: {
  scope: Scope;
  name: string;
  action: string;
  onChanged: () => void;
}) {
  const mounted = useMounted();
  const [choice, setChoice] = useState(action);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [busy, setBusy] = useState(false);
  const submit = async () => {
    if (choice !== "flag" && choice !== "withhold") return;
    setBusy(true);
    setFailure(null);
    const failed = await save(scope, name, "deletion_lag_action", { deletion_lag_action: choice }, {});
    if (!mounted.current) return;
    setBusy(false);
    if (!failed) return onChanged();
    setFailure(failed);
    if (!failed.unsaved) setChoice(action);
  };
  return (
    <div className="space-y-2">
      <ChoiceGroup
        label="Deletion action"
        inline
        value={choice}
        onChange={(value) => {
          setChoice(value);
          setFailure(null);
        }}
        disabled={busy}
        options={ACTIONS}
        description={docsText("ui.contract.deletion_lag_action.help")}
      />
      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="secondary"
          htmlType="button"
          aria-label="Save the deletion action"
          loading={busy}
          disabled={busy || choice === action}
          onClick={submit}
        >
          Save
        </Button>
        {failure?.unsaved && <span className="text-xs text-text-muted">Not saved.</span>}
      </div>
      {failure && <p className="m-0 text-xs text-danger">{failure.words}</p>}
    </div>
  );
}
