import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { MaintenanceAction, MaintenanceRule } from "../api/admin";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { CopyButton } from "../components/CopyButton";
import { Summary } from "../components/ui/Summary";

const ACTIONS = [
  ["episodic", "Demote episodic memories"],
  ["preference", "Demote personal preferences"],
  ["direct", "Demote facts that bypassed proposals"],
  ["reject_preferences", "Reject preference proposals"],
  ["pin", "Pin frequently served, verified facts"],
  ["rotate", "Replace a less-used pin when full"],
] as const;

const LIMITS = {
  max_changes: ["Changes per run", 1, 100, 10],
  expiry_days: ["Days before demotion", 14, 365, 14],
  gap_count: ["Searches to flag a gap", 2, 1000, 2],
  pin_sessions: ["Distinct sessions", 2, 1000, 3],
  pin_days: ["Days to count sessions", 1, 30, 7],
  pin_cap: ["Team pin limit", 1, 5, 5],
  convert_days: ["Days until pin review", 30, 365, 30],
} as const;

interface Schedule {
  rule?: MaintenanceRule | null;
  locked: boolean;
  hold: string | null;
  save: (rule: MaintenanceRule) => Promise<void>;
}

export function CuratorMaintenance({
  org,
  namespace,
  command,
  schedule,
}: {
  org: string;
  namespace: string;
  command?: string;
  schedule?: Schedule;
}) {
  const saved = schedule?.rule;
  const [busy, setBusy] = useState(false);
  const [confirmation, setConfirmation] = useState("");
  const id = useId();
  const [prefix, setPrefix] = useState(saved?.key_prefix ?? "alerts/");
  const [actions, setActions] = useState<MaintenanceAction[]>(saved?.actions ?? []);
  const [counts, setCounts] = useState<Record<string, string>>(() =>
    Object.fromEntries(
      Object.entries(LIMITS).map(([key, [, , , initial]]) => [
        key,
        String(saved && key !== "gap_count" ? (saved[key as keyof MaintenanceRule] ?? initial) : initial),
      ]),
    ),
  );
  const limits = Object.entries(LIMITS).filter(([name]) => !schedule || name !== "gap_count");
  const params = Object.fromEntries(limits.map(([name, [, , , value]]) => [name, Number(counts[name] ?? value)]));
  const valid =
    (!schedule || /^[a-zA-Z0-9][a-zA-Z0-9._/-]*\/$/.test(prefix)) &&
    prefix.endsWith("/") &&
    prefix.length > 1 &&
    Array.from(prefix).length <= 256 &&
    prefix.trim() === prefix &&
    !prefix.includes("*") &&
    limits.every(
      ([name, [, low, high]]) => Number.isInteger(params[name]) && params[name] >= low && params[name] <= high,
    );
  const rules = { org, namespace, key_prefix: prefix, actions, ...params };
  const draft = JSON.stringify(rules);
  const canSave = valid && actions.length > 0 && !busy && !schedule?.locked && !schedule?.hold;
  const submit = async (mode: MaintenanceRule["mode"]) => {
    if (!schedule || busy || schedule.locked) return;
    const rule =
      mode === "paused"
        ? saved && { ...saved, mode }
        : canSave && {
            mode,
            actions,
            key_prefix: prefix,
            max_changes: params.max_changes,
            expiry_days: params.expiry_days,
            pin_days: params.pin_days,
            pin_sessions: params.pin_sessions,
            pin_cap: params.pin_cap,
            convert_days: params.convert_days,
          };
    if (!rule || (mode === "apply" && confirmation !== draft)) return;
    setBusy(true);
    try {
      await schedule.save(rule);
      setConfirmation("");
    } finally {
      setBusy(false);
    }
  };
  const preview = command + " --rules curator.json --json";
  return (
    <details className="mt-3">
      <Summary>
        {schedule
          ? `Scheduled maintenance · ${saved?.mode === "apply" ? "Automatic" : saved?.mode === "preview" ? "Preview only" : saved ? "Paused" : "Off"}`
          : "Build maintenance rules for a scheduled job"}
      </Summary>
      <div className="mt-3 space-y-3">
        <p className="text-sm">
          {schedule
            ? "Curator checks the selected actions during each scheduled review of "
            : "Choose which changes a job can make in "}
          <strong>{namespace}</strong>. Pinned, verified and file-bound facts are protected from demotion. You can undo
          a rejection or cancel a pending demotion within 14 days.
        </p>
        {schedule?.hold && (
          <p className="text-sm" role="status">
            {schedule.hold}
          </p>
        )}
        {schedule && saved && saved.mode !== "paused" && (
          <div className="flex items-center justify-between gap-2">
            <span className="text-sm">
              Keys under {saved.key_prefix} · Up to {saved.max_changes} actions per pass
            </span>
            <Button
              htmlType="button"
              type="secondary"
              disabled={busy || schedule.locked}
              onClick={() => void submit("paused")}
            >
              Pause maintenance
            </Button>
          </div>
        )}
        <TextField
          id={id + "scope"}
          label="Only change keys starting with"
          value={prefix}
          onChange={(value) => {
            setConfirmation("");
            setPrefix(value);
          }}
        />
        <div className="grid gap-2 sm:grid-cols-2">
          {ACTIONS.map(([name, label]) => (
            <Checkbox
              key={name}
              label={label}
              checked={actions.includes(name)}
              disabled={name === "rotate" && !actions.includes("pin")}
              onCheckedChange={(v) => {
                setConfirmation("");
                setActions((was) =>
                  v === true ? [...was, name] : was.filter((a) => a !== name && (name !== "pin" || a !== "rotate")),
                );
              }}
            />
          ))}
        </div>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {limits
            .filter(
              ([name]) =>
                !schedule ||
                name === "max_changes" ||
                (name === "expiry_days"
                  ? actions.some((a) => ["episodic", "preference", "direct"].includes(a))
                  : name === "convert_days"
                    ? actions.includes("rotate")
                    : actions.includes("pin")),
            )
            .map(([name, [label, min, max, value]]) => (
              <NumberField
                key={name}
                id={id + name}
                label={label}
                min={min}
                max={max}
                step={1}
                value={counts[name] ?? String(value)}
                onChange={(v) => {
                  setConfirmation("");
                  setCounts((was) => ({ ...was, [name]: v }));
                }}
              />
            ))}
        </div>
        <div aria-live="polite" className="text-sm">
          {valid
            ? actions.length
              ? schedule
                ? `Up to ${params.max_changes} actions per pass under ${prefix}. Only selected actions can run.`
                : `At most ${params.max_changes} changes per run under ${prefix}. Unselected actions stay in the report.`
              : schedule
                ? "Choose at least one action to schedule a preview."
                : "Report only. Choose an action to let the job change memories."
            : schedule
              ? "Start with a letter or digit and end with /. Use letters, digits, dots, dashes, underscores or slashes. Check the numeric limits."
              : "Use a key prefix of 2–256 characters ending in / without wildcards and whole numbers within the limits."}
        </div>
        {schedule ? (
          <div className="space-y-2">
            <p className="text-sm">
              Preview counts matches without changing memories. See the results in Curator after the next run. Use a
              prefix with at most 200 entries. Rotation can replace only a pin made by an agent.
            </p>
            <Checkbox
              label={`Allow automatic changes in ${namespace} under ${prefix}`}
              disabled={!canSave}
              checked={confirmation === draft}
              onCheckedChange={(checked) => setConfirmation(checked === true ? draft : "")}
            />
            <Button
              htmlType="button"
              disabled={!canSave}
              onClick={() => void submit(confirmation === draft ? "apply" : "preview")}
            >
              {confirmation === draft
                ? "Enable automatic maintenance"
                : saved?.mode === "apply"
                  ? "Switch to preview only"
                  : "Schedule preview"}
            </Button>
          </div>
        ) : (
          valid && (
            <div className="space-y-2">
              <p className="text-sm">
                Save the rules as <code>curator.json</code>. Preview them in a terminal. Add <code>--apply</code> to the
                scheduled command after checking the result. Keep the JSON receipt private for recovery.
              </p>
              <code className="block break-all text-sm">{preview}</code>
              <div className="flex flex-wrap gap-2">
                <CopyButton className="shrink-0" text={JSON.stringify(rules, null, 2)} label="Copy maintenance rules" />
                <CopyButton className="shrink-0" text={preview} label="Copy preview command" />
              </div>
            </div>
          )
        )}
      </div>
    </details>
  );
}
