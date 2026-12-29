import { useId, useState } from "react";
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
  ["pin", "Pin frequently recalled, verified facts"],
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

export function CuratorMaintenance({ org, namespace, command }: { org: string; namespace: string; command: string }) {
  const id = useId();
  const [prefix, setPrefix] = useState("alerts/");
  const [actions, setActions] = useState<string[]>([]);
  const [counts, setCounts] = useState<Record<string, string>>({});
  const limits = Object.entries(LIMITS);
  const params = Object.fromEntries(limits.map(([name, [, , , value]]) => [name, Number(counts[name] ?? value)]));
  const valid =
    prefix.endsWith("/") &&
    prefix.length > 1 &&
    Array.from(prefix).length <= 256 &&
    prefix.trim() === prefix &&
    !prefix.includes("*") &&
    limits.every(
      ([name, [, low, high]]) => Number.isInteger(params[name]) && params[name] >= low && params[name] <= high,
    );
  const rules = { org, namespace, key_prefix: prefix, actions, ...params };
  const preview = command + " --rules curator.json --json";
  return (
    <details className="mt-3">
      <Summary>Build maintenance rules for a scheduled job</Summary>
      <div className="mt-3 space-y-3">
        <p className="text-sm">
          Choose which changes a job can make in <strong>{namespace}</strong>. Pinned, verified and file-bound facts are
          protected from demotion. You can undo a rejection or cancel a pending demotion within 14 days.
        </p>
        <TextField id={id + "scope"} label="Only change keys starting with" value={prefix} onChange={setPrefix} />
        <div className="grid gap-2 sm:grid-cols-2">
          {ACTIONS.map(([name, label]) => (
            <Checkbox
              key={name}
              label={label}
              checked={actions.includes(name)}
              disabled={name === "rotate" && !actions.includes("pin")}
              onCheckedChange={(v) =>
                setActions((was) =>
                  v === true ? [...was, name] : was.filter((a) => a !== name && (name !== "pin" || a !== "rotate")),
                )
              }
            />
          ))}
        </div>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {limits.map(([name, [label, min, max, value]]) => (
            <NumberField
              key={name}
              id={id + name}
              label={label}
              min={min}
              max={max}
              step={1}
              value={counts[name] ?? String(value)}
              onChange={(v) => setCounts((was) => ({ ...was, [name]: v }))}
            />
          ))}
        </div>
        <div aria-live="polite" className="text-sm">
          {valid
            ? actions.length
              ? `At most ${params.max_changes} changes per run under ${prefix}. Unselected actions stay in the report.`
              : "Report only. Choose an action to let the job change memories."
            : "Use a key prefix of 2–256 characters ending in / without wildcards and whole numbers within the limits."}
        </div>
        {valid && (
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
        )}
      </div>
    </details>
  );
}
