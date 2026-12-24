import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Dropdown } from "@clickhouse/click-ui/Dropdown";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { GatedItem } from "../components/ui/GatedItem";
import { ListRow } from "../components/ui/ListRow";
import { MenuTrigger } from "../components/ui/Menu";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { RowMenu } from "../components/ui/RowMenu";
import { SectionHeading } from "../components/ui/SectionHeading";
import { fieldError } from "../components/ui/fieldError";
import { isRecord } from "../lib/guards";
import type { ProfileRule } from "../lib/sourceProfile";
import type { ProfileRuleKind, ProfileRulePreset } from "./profileRuleKinds";

/** The open dialog: the row it edits (null for a new rule), its JSON and its parse error. */
interface Draft {
  row: number | null;
  text: string;
  error: string;
}

/** A rule's JSON as the dialog shows it. */
const shown = (rule: ProfileRule) => JSON.stringify(rule, null, 2);

/** The rule a dialog's text holds, or the error its field shows. Past the parse only the
 *  name the list gives a row is checked here: the dry run validates the rest, so the
 *  server's rules have one home. */
function parsed(text: string, kind: ProfileRuleKind): ProfileRule | string {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (e) {
    return `Not valid JSON: ${e instanceof Error ? e.message : String(e)}`;
  }
  if (!isRecord(value)) return "Not valid JSON: a rule is one JSON object";
  const rule = value as ProfileRule;
  return kind.name(rule) ? rule : (kind.unnamed ?? "A rule needs an id");
}

export interface ProfileRuleListProps {
  kind: ProfileRuleKind;
  rules: readonly ProfileRule[];
  onChange: (rules: ProfileRule[]) => void;
  /** The refusal text of a dry run, by the row it names. */
  refusals?: ReadonlyMap<number, string>;
  /** Shown without its controls while a dry run or an apply is in flight. */
  disabled?: boolean;
  /** Set: "Add rule" opens a menu of "Inline rule", the template's dialog, and these,
   *  each added as it is. */
  presets?: readonly ProfileRulePreset[];
  /** Set: the dialog offers these field classes for the rule's `field_class`, beside its
   *  JSON, which names any other the deployment defines. */
  fieldClasses?: readonly string[];
}

/** The Select's value for a rule with no field class: no class name, which starts with a
 *  letter, spells it. */
const NO_CLASS = "-";

/** The field class a dialog's text names, or NO_CLASS. */
function classOf(text: string): string {
  try {
    const value: unknown = JSON.parse(text);
    if (isRecord(value) && typeof value.field_class === "string" && value.field_class) return value.field_class;
  } catch {
    // The JSON field shows the parse error once Save is pressed.
  }
  return NO_CLASS;
}

/**
 * One rule key of a source's link profile: a row per rule (its name and the kind's summary)
 * with Edit and Remove in its menu, and "Add rule", which opens the kind's template or, with
 * presets or the kind's templates, a menu of the templates and the presets. Edit and Add
 * open one dialog holding the rule's JSON; Save puts the parsed rule in the list. A single
 * kind's list holds one row.
 */
export function ProfileRuleList({
  kind,
  rules,
  onChange,
  refusals,
  disabled = false,
  presets,
  fieldClasses,
}: ProfileRuleListProps) {
  const headingId = useId();
  const fieldId = useId();
  const [draft, setDraft] = useState<Draft | null>(null);
  const addLabel = `Add rule to ${kind.label}`;
  const openWith = (rule: ProfileRule) => setDraft({ row: null, text: shown(rule), error: "" });
  const openTemplate = () => openWith(kind.template);
  const full = kind.single === true && rules.length > 0;
  const menu = presets !== undefined || kind.templates !== undefined;
  const addButton = (
    <Button
      type="secondary"
      htmlType="button"
      disabled={disabled || full}
      aria-label={addLabel}
      onClick={menu ? undefined : openTemplate}
    >
      Add rule
    </Button>
  );
  /** The dialog's rule with `field_class` set to `value`, or without one for NO_CLASS. */
  const setClass = (value: string) => {
    if (!draft) return;
    const rule = parsed(draft.text, kind);
    if (typeof rule === "string") {
      setDraft({ ...draft, error: rule });
      return;
    }
    const { field_class: _, ...rest } = rule;
    setDraft({ ...draft, text: shown(value === NO_CLASS ? rest : { ...rest, field_class: value }), error: "" });
  };
  const save = () => {
    if (!draft) return;
    const rule = parsed(draft.text, kind);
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
          menu && !disabled && !full ? (
            <Dropdown modal={false}>
              <MenuTrigger>{addButton}</MenuTrigger>
              {/* Radix names the menu after its trigger; the label names it instead. */}
              <Dropdown.Content align="end" aria-label={addLabel} aria-labelledby={undefined}>
                {kind.templates ? (
                  kind.templates.map((t) => (
                    <GatedItem key={t.label} onSelect={() => openWith(t.rule)}>
                      {t.label}
                    </GatedItem>
                  ))
                ) : (
                  <GatedItem onSelect={openTemplate}>Inline rule</GatedItem>
                )}
                {(presets ?? []).map((p) => (
                  <GatedItem key={p.label} onSelect={() => onChange([...rules, p.rule])}>
                    {p.label}
                  </GatedItem>
                ))}
              </Dropdown.Content>
            </Dropdown>
          ) : (
            addButton
          )
        }
      />
      <p className="text-xs text-text-muted">{kind.caption}</p>
      {rules.length === 0 ? (
        <p className="text-xs text-text-muted">No rules.</p>
      ) : (
        <ul className="space-y-1">
          {rules.map((rule, i) => {
            const refusal = refusals?.get(i);
            const name = kind.name(rule);
            return (
              // Ids are unique only once the server checks them: the row's place keys it.
              <li key={i}>
                <ListRow
                  trailing={
                    disabled ? undefined : (
                      <RowMenu
                        name={name}
                        items={[
                          { label: "Edit", onSelect: () => setDraft({ row: i, text: shown(rule), error: "" }) },
                          { label: "Remove", danger: true, onSelect: () => onChange(rules.filter((_, j) => j !== i)) },
                        ]}
                      />
                    )
                  }
                >
                  <div className="break-all font-mono text-[12px]">{name}</div>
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
          title={draft.row === null ? addLabel : `Edit ${kind.name(rules[draft.row] ?? {}) || "rule"}`}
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
          {fieldClasses && (
            <div className="mt-3 space-y-1">
              <Select
                triggerProps={{ "aria-label": "Field class" }}
                value={classOf(draft.text)}
                onSelect={setClass}
                options={[
                  { value: NO_CLASS, label: "No field class" },
                  ...[...new Set([...fieldClasses, classOf(draft.text)])]
                    .filter((c) => c !== NO_CLASS)
                    .sort()
                    .map((c) => ({ value: c, label: c })),
                ]}
              />
              <p className="text-xs text-text-muted">
                A reader whose grant does not list the class reads this field&apos;s values as masked; an admin reads
                every class.
              </p>
            </div>
          )}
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
