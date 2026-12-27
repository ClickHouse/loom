/**
 * The History fields of a tracker source, on the add form and in Edit items: which of its
 * issues' field changes each document shows as History turns after the comments, each with
 * who made it and when. None ticked reads no history.
 */
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { EVENT_FIELDS, type EventKind } from "../lib/discussion";
import { orderedFields } from "../lib/knowledgeSources";

export const HISTORY_FIELDS_LABEL = "History fields";
const HELP =
  "Changes of the ticked fields are listed under History after an issue's comments, each with who made it and when. A changed list writes each issue again; none ticked reads no history.";
const FIELD_LABEL: Record<string, string> = {
  status: "Status",
  resolution: "Resolution",
  assignee: "Assignee",
  labels: "Labels",
  title: "Title",
  milestone: "Milestone",
  priority: "Priority",
  project: "Project",
  cycle: "Cycle",
};

export function IssueHistoryFields({
  id,
  kind,
  value,
  onChange,
}: {
  id: string;
  kind: EventKind;
  value: readonly string[];
  onChange: (fields: string[]) => void;
}) {
  const toggle = (field: string) =>
    onChange(orderedFields(kind, value.includes(field) ? value.filter((f) => f !== field) : [...value, field]));
  return (
    <fieldset aria-describedby={`${id}-help`}>
      <legend className="mb-1.5 block text-xs font-medium text-text-muted">{HISTORY_FIELDS_LABEL}</legend>
      <div className="flex flex-wrap gap-4">
        {EVENT_FIELDS[kind].map((field) => (
          <Checkbox
            key={field}
            id={`${id}-${field}`}
            label={FIELD_LABEL[field] ?? field}
            checked={value.includes(field)}
            onCheckedChange={() => toggle(field)}
          />
        ))}
      </div>
      <p id={`${id}-help`} className="mt-1 text-xs text-text-muted">
        {HELP}
      </p>
    </fieldset>
  );
}
