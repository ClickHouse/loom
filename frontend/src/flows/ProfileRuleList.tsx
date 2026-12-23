import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { ListRow } from "../components/ui/ListRow";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { RowMenu } from "../components/ui/RowMenu";
import { SectionHeading } from "../components/ui/SectionHeading";
import { fieldError } from "../components/ui/fieldError";
import { isRecord } from "../lib/guards";
import type { ProfileRule } from "../lib/sourceProfile";
import type { ProfileRuleKind } from "./profileRuleKinds";

/** The open dialog: the row it edits (null for a new rule), its JSON and its parse error. */
interface Draft {
  row: number | null;
  text: string;
  error: string;
}

/** A rule's JSON as the dialog shows it. */
const shown = (rule: ProfileRule) => JSON.stringify(rule, null, 2);

/** The rule a dialog's text holds, or the error its field shows. Past the parse only the
 *  string `id` the list names a row by is checked here: the dry run validates the rest, so
 *  the server's rules have one home. */
function parsed(text: string): ProfileRule | string {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (e) {
    return `Not valid JSON: ${e instanceof Error ? e.message : String(e)}`;
  }
  if (!isRecord(value)) return "Not valid JSON: a rule is one JSON object";
  return typeof value.id === "string" ? (value as ProfileRule) : "A rule needs an id";
}

export interface ProfileRuleListProps {
  kind: ProfileRuleKind;
  rules: readonly ProfileRule[];
  onChange: (rules: ProfileRule[]) => void;
  /** The refusal text of a dry run, by the row it names. */
  refusals?: ReadonlyMap<number, string>;
  /** Shown without its controls while a dry run or an apply is in flight. */
  disabled?: boolean;
}

/**
 * One list key of a source's link profile: a row per rule (its id and the kind's summary)
 * with Edit and Remove in its menu, and "Add rule", which opens the kind's template. Edit
 * and Add open one dialog holding the rule's JSON; Save puts the parsed rule in the list.
 */
export function ProfileRuleList({ kind, rules, onChange, refusals, disabled = false }: ProfileRuleListProps) {
  const headingId = useId();
  const fieldId = useId();
  const [draft, setDraft] = useState<Draft | null>(null);
  const save = () => {
    if (!draft) return;
    const rule = parsed(draft.text);
    if (typeof rule === "string") {
      setDraft({ ...draft, error: rule });
      return;
    }
    onChange(draft.row === null ? [...rules, rule] : rules.map((r, i) => (i === draft.row ? rule : r)));
    setDraft(null);
  };
  return (
    <section aria-labelledby={headingId} className="space-y-1">
      <SectionHeading
        id={headingId}
        label={kind.label}
        level={4}
        count={rules.length}
        actions={
          <Button
            type="secondary"
            htmlType="button"
            disabled={disabled}
            aria-label={`Add rule to ${kind.label}`}
            onClick={() => setDraft({ row: null, text: shown(kind.template), error: "" })}
          >
            Add rule
          </Button>
        }
      />
      <p className="text-xs text-text-muted">{kind.caption}</p>
      {rules.length === 0 ? (
        <p className="text-xs text-text-muted">No rules.</p>
      ) : (
        <ul className="space-y-1">
          {rules.map((rule, i) => {
            const refusal = refusals?.get(i);
            return (
              // Ids are unique only once the server checks them: the row's place keys it.
              <li key={i}>
                <ListRow
                  trailing={
                    disabled ? undefined : (
                      <RowMenu
                        name={rule.id}
                        items={[
                          { label: "Edit", onSelect: () => setDraft({ row: i, text: shown(rule), error: "" }) },
                          { label: "Remove", danger: true, onSelect: () => onChange(rules.filter((_, j) => j !== i)) },
                        ]}
                      />
                    )
                  }
                >
                  <div className="break-all font-mono text-[12px]">{rule.id}</div>
                  <div className="break-all text-xs text-text-muted">{kind.summary(rule)}</div>
                  {refusal && <p className="mt-1 text-xs text-danger">{refusal}</p>}
                </ListRow>
              </li>
            );
          })}
        </ul>
      )}
      {draft && (
        <Modal
          open
          layer="confirm"
          onOpenChange={(open) => !open && setDraft(null)}
          title={draft.row === null ? `Add rule to ${kind.label}` : `Edit ${rules[draft.row]?.id ?? "rule"}`}
          className="w-full max-w-[560px]"
        >
          <TextAreaField
            id={fieldId}
            label="Rule JSON"
            value={draft.text}
            onChange={(text) => setDraft({ ...draft, text, error: "" })}
            rows={10}
            className="font-mono"
            {...fieldError(`${fieldId}-error`, draft.error)}
          />
          <ModalFooter>
            <Button type="secondary" htmlType="button" onClick={() => setDraft(null)}>
              Cancel
            </Button>
            <Button type="primary" htmlType="button" onClick={save}>
              Save
            </Button>
          </ModalFooter>
        </Modal>
      )}
    </section>
  );
}
