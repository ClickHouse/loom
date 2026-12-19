import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  RELATION_DEFAULTS,
  SEED_RELATIONS,
  registerRelation,
  type OntologyEntry,
  type RelationAttribute,
  type RelationAttributeType,
  type RelationAuthority,
  type RelationEntry,
  type RelationFields,
  type RelationRegistration,
} from "../api/structure";
import { docsText, type DocsTextKey } from "../lib/docsText";
import { humanizeError } from "../lib/errorWords";
import { useMounted } from "../lib/hooks";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";

const AUTHORITY: [RelationAuthority, DocsTextKey][] = [
  ["", "ui.structure.relation_authority_policy"],
  ["lead", "ui.structure.relation_authority_lead"],
  ["strong", "ui.structure.relation_authority_strong"],
];
const CARDINALITY: [string, DocsTextKey][] = [
  ["", "ui.structure.relation_cardinality_seed"],
  ["one", "ui.structure.relation_cardinality_one"],
  ["many", "ui.structure.relation_cardinality_many"],
];
const STATUS: [RelationEntry["status"], DocsTextKey][] = [
  ["accepted", "ui.structure.relation_status_accepted"],
  ["pending", "ui.structure.relation_status_pending"],
  ["tombstoned", "ui.structure.relation_retired"],
];
const ATTRIBUTE_TYPES: RelationAttributeType[] = ["keyword", "enum", "number", "datetime", "boolean", "address"];
// A Select item's value cannot be empty: the form's "" travels as this.
const NONE = "-";
// The endpoint types a direction offers when its end allows any.
const ANY_END = ["item", "entity"];
const RELATION_FIELDS = Object.keys(RELATION_DEFAULTS) as (keyof RelationFields)[];

const t = docsText;
const list = (text: string) =>
  text
    .split(",")
    .map((v) => v.trim())
    .filter(Boolean);

/** The form of an entry: a seed relation's or a namespace's, or empty for a new one. It keeps
 *  the entry's status, so a save accepts or retires only when the admin picks that. */
function formOf(entry: OntologyEntry | null): RelationEntry {
  return {
    ...RELATION_DEFAULTS,
    name: entry?.name ?? "",
    description: entry?.description ?? "",
    cardinality: entry?.cardinality ?? "",
    status: (entry?.status ?? "accepted") as RelationEntry["status"],
    inverse: entry?.inverse ?? "",
    direction: entry?.direction ?? "",
    authority_class: entry?.authority_class ?? "",
    from_types: entry?.from_types ?? [],
    to_types: entry?.to_types ?? [],
    attributes: (entry?.attributes ?? []).map((a) => ({ ...a, enum: [...a.enum] })),
    aliases: entry?.aliases ?? [],
  };
}

/** The relation fields of `fields` that differ from the entry as loaded. */
function changed(fields: RelationFields, loaded: RelationFields): Partial<RelationFields> {
  const keys = RELATION_FIELDS.filter((k) => JSON.stringify(fields[k]) !== JSON.stringify(loaded[k]));
  return Object.fromEntries(keys.map((k) => [k, fields[k]])) as Partial<RelationFields>;
}

/** The choices of a direction's end: the types its end allows, else any item or entity, and
 *  the value stored when it is none of those. */
function endChoices(types: string[], current: string): string[] {
  const choices = types.length ? types : ANY_END;
  return current && !choices.includes(current) ? [...choices, current] : choices;
}

/**
 * Settings → Structure: a relation's form, for a new relation (`entry` null), a seed relation
 * or the namespace's own. Save sends the name, description, cardinality and status, and only
 * the relation fields the admin changed: the server keeps the rest, so a description edit of
 * an entry that follows the seed goes on following it, and a changed field of a seed relation
 * makes the namespace's copy. A namespace entry of a seed name can follow the seed again,
 * which sends the relation fields at their defaults. A refusal shows the server's words.
 */
export function RelationDialog({
  scope,
  entry,
  onClose,
  onSaved,
}: {
  scope: { org: string; namespace: string };
  entry: OntologyEntry | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const id = useId();
  const mounted = useMounted();
  // The entry as loaded, which a save compares the form against.
  const [loaded] = useState<RelationEntry>(() => formOf(entry));
  const [form, setForm] = useState(loaded);
  // The comma-separated fields as typed, parsed on save.
  const [fromTypes, setFromTypes] = useState(form.from_types.join(", "));
  const [toTypes, setToTypes] = useState(form.to_types.join(", "));
  const [aliases, setAliases] = useState(form.aliases.join(", "));
  const [values, setValues] = useState(form.attributes.map((a) => a.enum.join(", ")));
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const seed = entry?.origin === "seed";
  const followsSeed = entry?.origin === "namespace" && SEED_RELATIONS.includes(entry.name);
  const [start, end] = form.direction ? form.direction.split("->") : ["", ""];
  const edit = (patch: Partial<RelationEntry>) => setForm((f) => ({ ...f, ...patch }));
  const editAttribute = (i: number, patch: Partial<RelationAttribute>) =>
    edit({ attributes: form.attributes.map((a, j) => (j === i ? { ...a, ...patch } : a)) });

  const save = async (body: RelationRegistration) => {
    setBusy(true);
    setError(null);
    try {
      const r = await registerRelation(scope, body);
      if (!mounted.current) return;
      // A server a release behind stores the entry without its relation fields: the list
      // shows what it stored, and the dialog stays open for another try.
      if (r.ignored_args?.some((f) => Object.hasOwn(RELATION_DEFAULTS, f))) {
        onSaved();
        setError(t("ui.structure.relation_older_server"));
        return;
      }
      toast(t("ui.structure.relation_saved", { name: body.name }), "ok");
      onSaved();
      onClose();
    } catch (e) {
      if (mounted.current) setError(humanizeError(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  const base = {
    name: form.name.trim(),
    description: form.description,
    cardinality: form.cardinality,
    status: form.status,
  };
  const submit = () => {
    const fields: RelationFields = {
      inverse: form.inverse.trim(),
      direction: form.direction,
      authority_class: form.authority_class,
      from_types: list(fromTypes),
      to_types: list(toTypes),
      attributes: form.attributes.map((a, i) => ({ ...a, enum: a.type === "enum" ? list(values[i] ?? "") : [] })),
      aliases: list(aliases),
    };
    void save({ ...base, ...changed(fields, loaded) });
  };
  const followSeed = async () => {
    const confirmed = await confirmAction({
      title: `${t("ui.structure.relation_follow_seed")}?`,
      message: t("ui.structure.relation_follow_seed_confirm", { name: form.name }),
      confirmLabel: t("ui.structure.relation_follow_seed"),
    });
    if (confirmed) void save({ ...base, ...RELATION_DEFAULTS });
  };

  const fromChoices = endChoices(list(fromTypes), start);
  const toChoices = endChoices(list(toTypes), end);
  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={entry ? t("ui.structure.relation_title_edit", { name: entry.name }) : t("ui.structure.relation_title_add")}
      className="w-full max-w-[640px]"
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <div className="space-y-4">
          <TextField
            id={`${id}name`}
            label={t("ui.structure.relation_name")}
            value={form.name}
            onChange={(name) => edit({ name })}
            readOnly={entry !== null}
            maxLength={64}
          />
          <TextAreaField
            id={`${id}description`}
            label={t("ui.structure.relation_description")}
            value={form.description}
            onChange={(description) => edit({ description })}
          />
          <div>
            <TextField
              id={`${id}inverse`}
              label={t("ui.structure.relation_inverse")}
              value={form.inverse}
              onChange={(inverse) => edit({ inverse })}
              aria-describedby={`${id}inverse-help`}
              maxLength={64}
            />
            <p id={`${id}inverse-help`} className="mt-1.5 text-xs text-text-muted">
              {t("ui.structure.relation_inverse_help")}
            </p>
          </div>
          {(["from", "to"] as const).map((side) => (
            <TextField
              key={side}
              id={`${id}${side}-types`}
              label={t(side === "from" ? "ui.structure.relation_from_types" : "ui.structure.relation_to_types")}
              value={side === "from" ? fromTypes : toTypes}
              onChange={side === "from" ? setFromTypes : setToTypes}
              aria-describedby={`${id}types-help`}
            />
          ))}
          <p id={`${id}types-help`} className="-mt-2 text-xs text-text-muted">
            {t("ui.structure.relation_types_help")}
          </p>
          <div>
            <div className="flex flex-wrap gap-2">
              <div className="w-56">
                <Select
                  value={start || NONE}
                  onSelect={(v) => edit({ direction: v === NONE ? "" : `${v}->${end || toChoices[0]}` })}
                  triggerProps={{
                    "aria-label": t("ui.structure.relation_direction_from"),
                    "aria-describedby": `${id}direction-help`,
                  }}
                >
                  <Select.Item value={NONE}>{t("ui.structure.relation_as_stated")}</Select.Item>
                  {fromChoices.map((c) => (
                    <Select.Item key={c} value={c}>
                      {c}
                    </Select.Item>
                  ))}
                </Select>
              </div>
              <div className="w-56">
                <Select
                  value={end || NONE}
                  disabled={!start}
                  onSelect={(v) => edit({ direction: `${start}->${v}` })}
                  triggerProps={{ "aria-label": t("ui.structure.relation_direction_to") }}
                >
                  {!start && <Select.Item value={NONE}>{t("ui.structure.relation_as_stated")}</Select.Item>}
                  {toChoices.map((c) => (
                    <Select.Item key={c} value={c}>
                      {c}
                    </Select.Item>
                  ))}
                </Select>
              </div>
            </div>
            <p id={`${id}direction-help`} className="mt-1.5 text-xs text-text-muted">
              {t("ui.structure.relation_direction_help")}
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <div className="w-56">
              <Select
                value={form.authority_class || NONE}
                onSelect={(v) => edit({ authority_class: (v === NONE ? "" : v) as RelationAuthority })}
                triggerProps={{ "aria-label": t("ui.structure.relation_authority") }}
              >
                {AUTHORITY.map(([value, label]) => (
                  <Select.Item key={label} value={value || NONE}>
                    {t(label)}
                  </Select.Item>
                ))}
              </Select>
            </div>
            <div className="w-44">
              <Select
                value={form.cardinality || NONE}
                onSelect={(v) => edit({ cardinality: v === NONE ? "" : v })}
                triggerProps={{ "aria-label": t("ui.structure.relation_cardinality") }}
              >
                {CARDINALITY.map(([value, label]) => (
                  <Select.Item key={label} value={value || NONE}>
                    {t(label)}
                  </Select.Item>
                ))}
              </Select>
            </div>
            <div className="w-40">
              <Select
                value={form.status}
                onSelect={(v) => edit({ status: v as RelationEntry["status"] })}
                triggerProps={{ "aria-label": t("ui.structure.relation_status") }}
              >
                {STATUS.map(([value, label]) => (
                  <Select.Item key={value} value={value}>
                    {t(label)}
                  </Select.Item>
                ))}
              </Select>
            </div>
          </div>
          <div>
            <TextField
              id={`${id}aliases`}
              label={t("ui.structure.relation_aliases")}
              value={aliases}
              onChange={setAliases}
              aria-describedby={`${id}aliases-help`}
            />
            <p id={`${id}aliases-help`} className="mt-1.5 text-xs text-text-muted">
              {t("ui.structure.relation_aliases_help")}
            </p>
          </div>
          <fieldset className="space-y-2">
            <legend className="text-sm">{t("ui.structure.relation_attributes")}</legend>
            {form.attributes.map((a, i) => {
              const n = String(i + 1);
              return (
                <div key={i} className="flex flex-wrap items-end gap-2">
                  <TextField
                    id={`${id}attribute-${i}`}
                    label={t("ui.structure.relation_attribute_name", { n })}
                    value={a.name}
                    onChange={(name) => editAttribute(i, { name })}
                    maxLength={64}
                  />
                  <div className="w-36">
                    <Select
                      value={a.type}
                      onSelect={(v) => editAttribute(i, { type: v as RelationAttributeType })}
                      triggerProps={{ "aria-label": t("ui.structure.relation_attribute_type", { n }) }}
                    >
                      {ATTRIBUTE_TYPES.map((type) => (
                        <Select.Item key={type} value={type}>
                          {type}
                        </Select.Item>
                      ))}
                    </Select>
                  </div>
                  {a.type === "enum" && (
                    <TextField
                      id={`${id}attribute-${i}-values`}
                      label={t("ui.structure.relation_attribute_values", { n })}
                      value={values[i] ?? ""}
                      onChange={(v) => setValues((all) => all.map((old, j) => (j === i ? v : old)))}
                    />
                  )}
                  <Checkbox
                    label={t("ui.structure.relation_attribute_required")}
                    checked={a.required}
                    onCheckedChange={(c) => editAttribute(i, { required: c === true })}
                  />
                  <Button
                    type="empty"
                    htmlType="button"
                    aria-label={t("ui.structure.relation_attribute_remove", { n })}
                    onClick={() => {
                      edit({ attributes: form.attributes.filter((_, j) => j !== i) });
                      setValues((all) => all.filter((_, j) => j !== i));
                    }}
                  >
                    {t("ui.structure.relation_attribute_remove_short")}
                  </Button>
                </div>
              );
            })}
            <Button
              type="secondary"
              htmlType="button"
              onClick={() => {
                edit({ attributes: [...form.attributes, { name: "", type: "keyword", enum: [], required: false }] });
                setValues((all) => [...all, ""]);
              }}
            >
              {t("ui.structure.relation_attribute_add")}
            </Button>
          </fieldset>
          {seed && <p className="text-sm text-text-muted">{t("ui.structure.relation_seed_copy")}</p>}
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          {followsSeed && (
            <Button type="secondary" htmlType="button" onClick={() => void followSeed()} disabled={busy}>
              {t("ui.structure.relation_follow_seed")}
            </Button>
          )}
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy || !form.name.trim()} loading={busy}>
            {t("ui.structure.relation_save")}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
