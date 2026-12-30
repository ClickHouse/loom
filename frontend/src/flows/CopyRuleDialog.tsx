// The copy rule dialog: Add stores a new rule, paused, and Revise replaces the conditions
// of the caller's own rule. The conditions are typed fields only. A rule keeps its name and
// its source for its whole life, so Revise shows both and changes neither.
import { useEffect, useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import { getNamespace, listMine } from "../api";
import type { TeamPromotion } from "../api/admin";
import { setCopyRule, type CopyRule, type CopyRuleConditions } from "../api/copyRules";
import { CopyButton } from "../components/CopyButton";
import { contributionInstructions, LESSONS, PROJECT_LESSONS, validPromotion } from "../lib/teamRules";
import { toast } from "../components/Toast";
import { Alert, fieldError } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import {
  COPY_RULES_ABSENT,
  EMPTY_FORM,
  LIMITS,
  REVISE_ENDS_SCHEDULE,
  RULE_ID,
  RULE_TYPES,
  formOf,
  sameConditions,
  scheduled,
  selects,
  toConditions,
  type ConditionsForm,
} from "../lib/copyRules";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { fmtInt } from "../lib/format";
import { isCollectionName, isOwnPlace } from "../lib/namespace";
import { isOpAbsent } from "../lib/opAbsent";
import { useIdentity } from "../lib/state";
import { SelectionField } from "../views/admin/SuiteSelection";

/** The Type select's value for no type. */
const ANY_TYPE = "any";

/** The field a refusal is about, from the server's own words for it
 *  (`server/memory/app/copy_rules.py`; `CopyRuleDialog.test.tsx` reads them there): another
 *  person's rule holds the name, the caller cannot read the source, or the served-to
 *  condition cannot be checked while read receipts are off. Any other refusal is about the
 *  rule as a whole. */
export const REFUSED_FIELD = {
  name: "another person owns this copy rule",
  source: "cannot copy from it",
  served: "needs read receipts",
} as const;

function refusedField(e: unknown): keyof typeof REFUSED_FIELD | null {
  if (!(e instanceof ApiError)) return null;
  if (e.serverMessage.includes(REFUSED_FIELD.name)) return "name";
  if (e.serverMessage.includes(REFUSED_FIELD.served)) return "served";
  return e.serverMessage.includes(REFUSED_FIELD.source) ? "source" : null;
}

/** Whether `typed` is a whole number from 1 to `max`. */
const within = (typed: string, max: number): boolean =>
  /^\d+$/.test(typed) && Number(typed) >= 1 && Number(typed) <= max;

/** Why the last save stored nothing, on the field it is about. */
interface Refusal {
  field: keyof typeof REFUSED_FIELD | null;
  text: string;
}

export function CopyRuleDialog({
  rule,
  guided = false,
  rules,
  onClose,
  onSaved,
}: {
  /** The rule to revise; null adds one. */
  rule: CopyRule | null;
  /** The namespace's listed rules: a new rule takes a name none of them has. */
  rules: readonly CopyRule[];
  guided?: boolean;
  onClose: () => void;
  /** The rule as the server stored it. */
  onSaved: (rule: CopyRule) => void;
}) {
  const identity = useIdentity();
  const id = useId();
  const [topic, setTopic] = useState<string>(LESSONS[0].topic);
  const [prefix, setPrefix] = useState<string>(LESSONS[0].key_prefix);
  const [publish, setPublish] = useState(false);
  const [suggestion, setSuggestion] = useState<TeamPromotion | null>(null);
  useEffect(() => {
    if (!guided) return;
    const stop = new AbortController();
    getNamespace({ org: identity.org, namespace: identity.namespace }, { signal: stop.signal })
      .then((ns) => {
        const rule = ns?.proposal_policy?.promotion;
        if (!stop.signal.aborted) setSuggestion(rule && rule.topic !== PROJECT_LESSONS.topic ? rule : null);
      })
      .catch(() => {
        // A member can still prepare a paused rule without the team settings.
      });
    return () => stop.abort();
  }, [guided, identity.org, identity.namespace]);
  const [name, setName] = useState(rule?.rule_id ?? "");
  const [source, setSource] = useState(rule?.from_namespace ?? "");
  // Revise is offered only for a rule whose stored conditions the page could word, so
  // they are the typed ones.
  const [form, setForm] = useState<ConditionsForm>(() =>
    rule ? formOf(rule.conditions as CopyRuleConditions) : EMPTY_FORM,
  );
  // The namespaces a new rule may read; null until they are read.
  const [sources, setSources] = useState<string[] | null>(null);
  // Why they could not be read: said under From, never as a caller with none to read.
  const [sourcesError, setSourcesError] = useState<string | null>(null);
  // Errors about what is missing show from the first Save on.
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const set = (patch: Partial<ConditionsForm>) => setForm((was) => ({ ...was, ...patch }));

  // A new rule reads a namespace the caller can read: never this one, and never a
  // collection. The server decides whether the source may be read.
  const adding = rule === null;
  useEffect(() => {
    if (!adding) return;
    let live = true;
    listMine(identity.org)
      .then((rows) =>
        rows
          .filter(
            (r) =>
              r.status !== "pending" &&
              r.namespace !== identity.namespace &&
              (!guided || !r.kind || r.kind === "memory") &&
              r.kind !== "collection" &&
              r.kind !== "personal" &&
              !isCollectionName(r.namespace),
          )
          .map((r) => r.namespace),
      )
      .then(
        (names) => {
          if (live) setSources(names);
        },
        (e: unknown) => {
          if (live) setSourcesError(humanizeError(e, { read: true }));
        },
      );
    return () => {
      live = false;
    };
  }, [adding, guided, identity.org, identity.namespace]);

  const conditions = guided
    ? {
        memory_type: "semantic",
        key_prefix: prefix,
        tags_all: ["share-with-team", topic, ...(publish ? ["auto-publish"] : [])],
      }
    : toConditions(form);
  const invalidLesson = guided && !validPromotion({ topic, key_prefix: prefix, min_passes: 2, min_contributors: 1 });
  const days = form.days.trim();
  // The name is checked as it is typed.
  const nameError = !adding
    ? null
    : name === ""
      ? checked && "Enter a name."
      : !RULE_ID.test(name)
        ? "Use lower-case letters, digits, _ and -, starting with a letter or a digit, at most 64 characters."
        : rules.some((r) => r.rule_id === name) && "This namespace already has a rule with this name.";
  const sourceError = adding && checked && source === "" && "Choose the namespace to read.";
  const daysError =
    days !== "" &&
    !(/^\d+$/.test(days) && Number(days) >= 1 && Number(days) <= LIMITS.days) &&
    `Enter a whole number of days from 1 to ${fmtInt(LIMITS.days)}.`;
  // Served-to takes its two numbers together: one alone states no condition.
  const readers = form.servedReaders.trim();
  const servedDays = form.servedDays.trim();
  const servedError =
    (readers === "") !== (servedDays === "")
      ? "Give both numbers, or leave both empty."
      : readers !== "" &&
        !(within(readers, LIMITS.readers) && within(servedDays, LIMITS.servedDays)) &&
        `Enter 1 to ${fmtInt(LIMITS.readers)} readers and 1 to ${fmtInt(LIMITS.servedDays)} days.`;
  // The second number is missing until it is typed, so that is said from the first Save
  // on; a number out of range is said as it is typed.
  const servedHalf = (readers === "") !== (servedDays === "");
  const servedShown = servedHalf ? checked && servedError : servedError;
  const groupError = !selects(conditions)
    ? "Choose at least one of type, key, tags, pinned or verified."
    : Math.max(form.tagsAll.length, form.tagsAny.length) > LIMITS.tags
      ? `A rule takes at most ${fmtInt(LIMITS.tags)} tags in each list.`
      : null;
  // Changed conditions are a new revision; the same ones keep the rule's.
  const revises = rule !== null && !sameConditions(conditions, rule.conditions);

  const save = async () => {
    setChecked(true);
    if (busy || invalidLesson || name === "" || source === "" || nameError || daysError || servedError || groupError)
      return;
    setBusy(true);
    setRefusal(null);
    try {
      // A new rule is saved paused; a revised one keeps the state it has.
      const answer = await setCopyRule(identity, {
        rule_id: name,
        from_namespace: source,
        conditions,
        enabled: rule?.enabled ?? false,
      });
      if (guided) toast("Saved paused. Check the matches before scheduling.");
      else if (adding) toast("Saved paused. Enable it when you are ready to run it.");
      else if (answer.revised) toast(`${name} saved at revision ${fmtInt(answer.rule.revision)}`);
      else toast(`${name} is unchanged`, "info");
      onSaved(answer.rule);
    } catch (e) {
      setRefusal(
        isOpAbsent(e) ? { field: null, text: COPY_RULES_ABSENT } : { field: refusedField(e), text: humanizeError(e) },
      );
    } finally {
      setBusy(false);
    }
  };

  const refused = (field: Refusal["field"]) => (refusal?.field === field ? refusal.text : null);
  // A failed read first: with nothing to choose, asking for a choice would say the wrong thing.
  const sourceProblem = sourcesError || sourceError || refused("source");
  const types = form.type && !RULE_TYPES.some((t) => t === form.type) ? [...RULE_TYPES, form.type] : RULE_TYPES;

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={guided ? "Share team lessons" : adding ? "Add copy rule" : "Revise copy rule"}
      className="w-full max-w-[640px]"
    >
      <form
        noValidate
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        {guided && (
          <p className="text-sm">
            Choose a source you control. Only matching lessons go to <strong>{identity.namespace}</strong>.
          </p>
        )}
        {guided && isOwnPlace(source) && (
          <p className="text-sm text-text-muted" role="status">
            This rule reads your home on your behalf. Team readers can see the full matching text in review. Choose a
            separate source to keep your home out of scheduled reads.
          </p>
        )}
        <TextField
          id={`${id}name`}
          label="Name"
          value={name}
          onChange={(v) => {
            setName(v);
            setRefusal(null);
          }}
          readOnly={!adding}
          placeholder={guided ? "my-investigations" : "runbooks"}
          {...fieldError(`${id}name-error`, nameError || refused("name"))}
        />
        {adding ? (
          <Select
            id={`${id}source`}
            label="From"
            value={source || undefined}
            onSelect={(v) => {
              setSource(v);
              setPublish(false);
              if (guided && !name) {
                const suggestion = "lessons-" + topic;
                const unique = rules.some((r) => r.rule_id === suggestion)
                  ? suggestion + "-" + (rules.length + 1)
                  : suggestion;
                setName(
                  unique
                    .toLowerCase()
                    .replace(/[^a-z0-9_-]/g, "-")
                    .slice(0, 64),
                );
              }
              setRefusal(null);
            }}
            disabled={sources === null}
            placeholder={
              sourcesError
                ? "Couldn't load namespaces"
                : sources === null
                  ? "Loading namespaces"
                  : sources.length === 0
                    ? "No other namespace you can read"
                    : "Select a namespace…"
            }
            error={sourceProblem ? <span id={`${id}source-error`}>{sourceProblem}</span> : undefined}
            triggerProps={sourceProblem ? { "aria-invalid": true, "aria-describedby": `${id}source-error` } : undefined}
          >
            {(sources ?? []).map((n) => (
              <Select.Item key={n} value={n}>
                {n}
              </Select.Item>
            ))}
          </Select>
        ) : (
          <div>
            <TextField
              id={`${id}source`}
              label="From"
              value={source}
              onChange={() => undefined}
              readOnly
              aria-describedby={`${id}source-hint${refused("source") ? ` ${id}source-error` : ""}`}
              error={refused("source") ? <span id={`${id}source-error`}>{refused("source")}</span> : undefined}
            />
            <p id={`${id}source-hint`} className="mt-1 text-xs text-text-muted">
              A rule keeps its source. To read another namespace, add another rule.
            </p>
          </div>
        )}
        {guided ? (
          <div className="space-y-3">
            {suggestion && (suggestion.topic !== topic || suggestion.key_prefix !== prefix) && (
              <div className="flex flex-wrap items-center gap-2 text-sm break-words">
                <span>
                  The team’s publication rule uses <code>{suggestion.key_prefix}</code> and{" "}
                  <code>{suggestion.topic}</code>.
                </span>
                <Button
                  htmlType="button"
                  type="secondary"
                  onClick={() => {
                    setPublish(false);
                    setTopic(suggestion.topic);
                    setPrefix(suggestion.key_prefix);
                  }}
                >
                  Use team topic
                </Button>
              </div>
            )}
            <Select
              label="What to share"
              value={LESSONS.find((x) => x.topic === topic && x.key_prefix === prefix)?.topic ?? "custom"}
              options={[
                ...LESSONS.map((x) => ({ value: x.topic, label: x.label })),
                { value: "custom", label: "Custom topic" },
              ]}
              onSelect={(value) => {
                const preset = LESSONS.find((x) => x.topic === value);
                setPublish(false);
                setTopic(preset?.topic ?? "");
                setPrefix(preset?.key_prefix ?? "");
              }}
            />
            <div className="grid gap-3 sm:grid-cols-2">
              <TextField
                id={id + "path"}
                label="Key starts with"
                value={prefix}
                onChange={(v) => {
                  setPublish(false);
                  setPrefix(v);
                }}
                placeholder="runbooks/"
              />
              <TextField
                id={id + "topic"}
                label="Topic tag"
                value={topic}
                onChange={(v) => {
                  setPublish(false);
                  setTopic(v);
                }}
                placeholder="runbook"
              />
            </div>
            <Checkbox
              label="Only contribute lessons marked for automatic publication"
              checked={publish}
              onCheckedChange={(v) => setPublish(v === true)}
            />
            <div aria-live="polite" className="space-y-2 rounded-lg border border-border p-3 text-sm break-words">
              {invalidLesson ? (
                <p>
                  Give a key path ending in / and a separate topic tag using letters, digits, dots, hyphens or
                  underscores.
                </p>
              ) : (
                <>
                  <p>
                    <strong>Propose to {identity.namespace}</strong> · Semantic memories under <code>{prefix}</code>{" "}
                    with all of these tags
                  </p>
                  <div className="flex flex-wrap gap-2">
                    {conditions.tags_all?.map((tag) => (
                      <code key={tag} className="text-xs">
                        {tag}
                      </code>
                    ))}
                  </div>
                  <p className="text-text-muted">
                    {publish
                      ? suggestion?.topic === topic && prefix.startsWith(suggestion.key_prefix)
                        ? "The team’s publication rule can make these copies live after passing grades."
                        : "No matching publication rule was found. Copies stay in review until a matching rule is active."
                      : "An admin decides these copies. This rule never publishes them automatically."}{" "}
                    Team readers can inspect proposals.
                  </p>
                  <p className="text-text-muted">
                    Other lessons stay at the source. Keep names, customer data and secrets out of shared facts.
                  </p>
                </>
              )}
            </div>
            {!invalidLesson && name && source && !nameError && (
              <div className="flex flex-wrap gap-2">
                <CopyButton
                  className="shrink-0"
                  label="Copy agent instructions"
                  text={contributionInstructions(
                    identity.org,
                    identity.namespace,
                    source,
                    prefix,
                    conditions.tags_all ?? [],
                  )}
                />
                <CopyButton
                  className="shrink-0"
                  label="Copy rule JSON"
                  text={JSON.stringify(
                    {
                      org: identity.org,
                      namespace: identity.namespace,
                      rule_id: name,
                      from_namespace: source,
                      enabled: false,
                      conditions,
                    },
                    null,
                    2,
                  )}
                />
              </div>
            )}
          </div>
        ) : (
          <fieldset className="m-0 min-w-0 space-y-3 border-0 p-0">
            <legend className="mb-1 p-0 text-sm font-semibold">Conditions</legend>
            <p className="m-0 text-xs text-text-muted">A memory is selected when it meets every condition set here.</p>
            {/* A schedule is consented to for one revision: changed conditions end it. */}
            {rule !== null && scheduled(rule) && <p className="m-0 text-xs text-text-muted">{REVISE_ENDS_SCHEDULE}</p>}
            <Select
              id={`${id}type`}
              label="Type"
              value={form.type || ANY_TYPE}
              onSelect={(v) => set({ type: v === ANY_TYPE ? "" : v })}
            >
              <Select.Item value={ANY_TYPE}>Any type</Select.Item>
              {types.map((t) => (
                <Select.Item key={t} value={t}>
                  {t}
                </Select.Item>
              ))}
            </Select>
            <TextField
              id={`${id}prefix`}
              label="Key starts with"
              value={form.keyPrefix}
              onChange={(v) => set({ keyPrefix: v })}
              maxLength={LIMITS.text}
              className="font-mono"
              placeholder="runbooks/"
            />
            <SelectionField
              label="Has all of these tags"
              addLabel="Add a tag it must have"
              one="tag"
              max={LIMITS.text}
              names={form.tagsAll}
              onAdd={(tag) => set({ tagsAll: [...form.tagsAll.filter((t) => t !== tag), tag] })}
              onRemove={(tag) => set({ tagsAll: form.tagsAll.filter((t) => t !== tag) })}
            />
            <SelectionField
              label="Has any of these tags"
              addLabel="Add a tag it may have"
              one="tag"
              max={LIMITS.text}
              names={form.tagsAny}
              onAdd={(tag) => set({ tagsAny: [...form.tagsAny.filter((t) => t !== tag), tag] })}
              onRemove={(tag) => set({ tagsAny: form.tagsAny.filter((t) => t !== tag) })}
            />
            <Checkbox label="Pinned only" checked={form.pinned} onCheckedChange={(c) => set({ pinned: c === true })} />
            <Checkbox
              label="Verified by another person only"
              checked={form.verified}
              onCheckedChange={(c) => set({ verified: c === true })}
            />
            <NumberField
              id={`${id}days`}
              label="Updated in the last (days)"
              value={form.days}
              onChange={(v) => set({ days: v })}
              min={1}
              max={LIMITS.days}
              step={1}
              {...fieldError(`${id}days-error`, daysError)}
            />
            <TextField
              id={`${id}agent`}
              label="From agent"
              value={form.agent}
              onChange={(v) => set({ agent: v })}
              maxLength={LIMITS.text}
            />
            <div className="grid grid-cols-2 gap-3">
              <NumberField
                id={`${id}served-readers`}
                label="Served to at least (readers)"
                value={form.servedReaders}
                onChange={(v) => {
                  set({ servedReaders: v });
                  setRefusal(null);
                }}
                min={1}
                max={LIMITS.readers}
                step={1}
                {...fieldError(`${id}served-error`, servedShown || refused("served"))}
              />
              <NumberField
                id={`${id}served-days`}
                label="in the last (days)"
                value={form.servedDays}
                onChange={(v) => {
                  set({ servedDays: v });
                  setRefusal(null);
                }}
                min={1}
                max={LIMITS.servedDays}
                step={1}
                aria-invalid={servedShown || refused("served") ? true : undefined}
                aria-describedby={servedShown || refused("served") ? `${id}served-error` : undefined}
              />
            </div>
            {checked && groupError && <Alert role="alert" state="danger" text={groupError} />}
          </fieldset>
        )}
        {revises && !groupError && (
          <p role="status" className="m-0 text-sm text-text-muted">
            Saving raises the rule to revision {fmtInt((rule?.revision ?? 0) + 1)}.
          </p>
        )}
        {refused(null) && <Alert role="alert" state="danger" text={refused(null) ?? ""} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" loading={busy}>
            {guided ? "Save paused and preview" : adding ? "Add copy rule" : "Save changes"}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
