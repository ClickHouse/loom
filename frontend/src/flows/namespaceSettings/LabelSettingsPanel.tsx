import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { LabelSettings } from "../../api";
import { toast } from "../../components/Toast";
import { Alert } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { fmtInt } from "../../lib/format";
import { isRecord } from "../../lib/guards";
import { preferredEntries } from "../../lib/sourceArchive";
import { useStore } from "../../lib/state";
import { DryRunConfirm, RefusalLine } from "./DryRunConfirm";
import type { FieldControlProps } from "./FieldControl";
import { type Preview, rereadFailedLine, saveFields, type SettingValues } from "./fields";
import { orgAdminFieldsShown, type SettingsSubject } from "./tabs";

const DEFAULTS: LabelSettings = {
  default_label: [],
  default_label_hidden: 0,
  working_for: [],
  declassify_role: "admin",
  label_person_writes: false,
  declassify_review: false,
};
const GROUP = "group:";

const plural = (n: number, one: string, many: string) => `${fmtInt(n)} ${n === 1 ? one : many}`;

/** A label dry run's answer as lines: who loses reach, the rows a namespace taken out
 *  withholds, the admins who lose the subject's administration, and whether the caller
 *  keeps reach (a warning when not). */
export function labelPreviewLines(
  answer: Readonly<Record<string, unknown>>,
  subject: SettingsSubject,
): { text: string; warning: boolean }[] {
  const n = (key: string) => (typeof answer[key] === "number" ? (answer[key] as number) : 0);
  const persons = n("persons_losing");
  const groups = n("groups_losing");
  const lines = [
    {
      text:
        persons || groups
          ? `${plural(persons, "person", "people")} and ${plural(groups, "group", "groups")} lose reach`
          : "Nobody loses reach",
      warning: false,
    },
  ];
  if (n("rows_withheld"))
    lines.push({ text: `${plural(n("rows_withheld"), "row is", "rows are")} withheld`, warning: false });
  const admins = Array.isArray(answer["admins_losing"]) ? answer["admins_losing"].map(String) : [];
  const more = n("admins_losing_total") - admins.length;
  if (n("admins_losing_total")) {
    lines.push({
      text: `Admins who lose this ${subject.kind}'s administration: ${admins.join(", ")}${more > 0 ? ` (and ${fmtInt(more)} more)` : ""}`,
      warning: false,
    });
  }
  lines.push(
    answer["caller_keeps"] === false
      ? { text: `You lose reach to this ${subject.kind} and its administration.`, warning: true }
      : { text: "You keep reach.", warning: false },
  );
  return lines;
}

type Step = { values: SettingValues; preview: Preview };

/**
 * The label settings. The default label (the namespaces a reader must also read to be
 * served the subject's rows) and the bots the subject works for are an org admin's, each
 * change a dry run first that says who loses reach, confirmed by its hash; they show only
 * to an org admin. Who declassifies (on a collection, a group it grants) and the two
 * switches are the subject's admins', saved at once. A default label naming namespaces the
 * caller cannot read is locked: a save would drop them.
 */
export function LabelSettingsPanel({ field, subject, info, admin, disabled, reread, hold }: FieldControlProps) {
  const id = useId();
  const orgAdmin = orgAdminFieldsShown(useStore((s) => s.whoami));
  const stored = info.label_settings ?? DEFAULTS;
  const locked = disabled || !admin;
  const [label, setLabel] = useState(stored.default_label.join(", "));
  const [workingFor, setWorkingFor] = useState(stored.working_for.join(", "));
  const storedGroup = stored.declassify_role.startsWith(GROUP) ? stored.declassify_role.slice(GROUP.length) : "";
  const [group, setGroup] = useState(storedGroup);
  const [personWrites, setPersonWrites] = useState(stored.label_person_writes);
  const [review, setReview] = useState(stored.declassify_review);
  const [step, setStep] = useState<Step | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [unread, setUnread] = useState<string | null>(null);

  // The server stores a list de-duplicated and sorted, so order and repeats change nothing.
  const asStored = (names: readonly string[]) => [...new Set(names)].sort().join("\n");
  const same = (a: readonly string[], b: readonly string[]) => asStored(a) === asStored(b);
  const labelNames = preferredEntries(label);
  const botNames = preferredEntries(workingFor);
  const previewed: SettingValues = {
    ...(!same(labelNames, stored.default_label) && { default_label: labelNames }),
    ...(!same(botNames, stored.working_for) && { working_for: botNames }),
  };
  const role = group.trim() ? `${GROUP}${group.trim()}` : "admin";
  const direct: SettingValues = {
    ...(subject.kind === "collection" && role !== stored.declassify_role && { declassify_role: role }),
    ...(personWrites !== stored.label_person_writes && { label_person_writes: personWrites }),
    ...(review !== stored.declassify_review && { declassify_review: review }),
  };
  const labelLocked = locked || step !== null || stored.default_label_hidden > 0;
  const idle = !locked && !busy && step === null;

  const reread_ = async () => {
    setUnread(null);
    await reread().catch((e: unknown) => setUnread(rereadFailedLine(e)));
  };
  const run = async (send: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await hold(send);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  // A dry run without counts finds the values held already (another admin set them since
  // the read): nothing is left to confirm.
  const dryRun = async (values: SettingValues) => {
    const preview = await saveFields(subject, values, { dryRun: true });
    if (preview) return setStep({ values, preview });
    setStep(null);
    await reread_();
    toast("Nothing to change: the labels already hold these values", "ok");
  };
  const start = () => run(() => dryRun(previewed));
  const confirm = (current: Step, hash: string) =>
    hold(async () => {
      await saveFields(subject, current.values, { previewSha256: hash });
      setStep(null);
      await reread_();
    });
  const save = () =>
    run(async () => {
      await saveFields(subject, direct);
      await reread_();
      toast("Settings saved", "ok");
    });

  return (
    <fieldset className="m-0 min-w-0 space-y-3 border-0 p-0">
      <legend className="mb-1 p-0 text-sm font-medium">{field.label}</legend>
      {orgAdmin && (
        <div className="space-y-2">
          <div>
            <TextField
              id={`${id}-label`}
              label="Default label"
              value={label}
              disabled={labelLocked}
              aria-describedby={`${id}-label-hint`}
              onChange={setLabel}
            />
            <p id={`${id}-label-hint`} className="m-0 mt-1 text-xs text-text-muted">
              {stored.default_label_hidden > 0
                ? `It also names ${plural(stored.default_label_hidden, "namespace", "namespaces")} you cannot read, so only an admin who reads them changes it.`
                : `Comma-separated namespaces. Its rows are served only to readers of every one of them; an emptied list clears it.`}
            </p>
          </div>
          <div>
            <TextField
              id={`${id}-bots`}
              label="Working for"
              value={workingFor}
              disabled={labelLocked || labelNames.length === 0}
              aria-describedby={`${id}-bots-hint`}
              onChange={setWorkingFor}
            />
            <p id={`${id}-bots-hint`} className="m-0 mt-1 text-xs text-text-muted">
              Comma-separated bots whose writes from what they read here carry the default label. Needs a default label.
            </p>
          </div>
          <Button
            type="secondary"
            htmlType="button"
            disabled={!idle || labelLocked || Object.keys(previewed).length === 0}
            onClick={() => void start()}
          >
            Dry run…
          </Button>
          {step && (
            <DryRunConfirm
              subject={subject}
              preview={step.preview}
              body={
                <ul className="m-0 list-none space-y-0.5 p-0 text-sm">
                  {labelPreviewLines(isRecord(step.preview.answer) ? step.preview.answer : {}, subject).map((l) => (
                    <li key={l.text} className={l.warning ? "text-danger" : undefined}>
                      {l.text}
                    </li>
                  ))}
                </ul>
              }
              locked={locked}
              confirm={(hash) => confirm(step, hash)}
              rerun={() => dryRun(step.values)}
              cancel={() => setStep(null)}
            />
          )}
        </div>
      )}
      <div className="space-y-2">
        {subject.kind === "collection" ? (
          <div>
            <TextField
              id={`${id}-group`}
              label="Group that declassifies"
              value={group}
              disabled={locked}
              aria-describedby={`${id}-group-hint`}
              onChange={setGroup}
            />
            <p id={`${id}-group-hint`} className="m-0 mt-1 text-xs text-text-muted">
              A group with a grant on this collection. Empty: its admins declassify its labelled rows.
            </p>
          </div>
        ) : (
          <p className="m-0 text-xs text-text-muted">Admins of the namespace declassify its labelled rows.</p>
        )}
        <Checkbox
          label="Label people's writes from what their runs read"
          checked={personWrites}
          disabled={locked}
          onCheckedChange={(on) => setPersonWrites(on === true)}
        />
        <Checkbox
          label="List labelled rows for review"
          checked={review}
          disabled={locked}
          onCheckedChange={(on) => setReview(on === true)}
        />
        {Object.keys(direct).length > 0 && (
          <BusyButton
            type="primary"
            htmlType="button"
            busy={busy && step === null}
            aria-disabled={!idle || undefined}
            onClick={() => {
              if (idle) void save();
            }}
          >
            Save labels
          </BusyButton>
        )}
      </div>
      {error !== null && <RefusalLine error={error} subject={subject} />}
      {unread && <Alert role="status" state="warning" text={unread} />}
    </fieldset>
  );
}
