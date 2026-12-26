import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import type { TypeCheck } from "../../api";
import { OpenStructure } from "../explorer/FollowRelation";
import { NO_TYPES, TYPES_UNREAD, typeOptionText, type EntityTypesRead } from "../explorer/useEntityTypes";

/** Why Another time is off while a type is picked: a search at another time takes no type. */
export const TYPE_PAST_TIME = "Clear the entity type to read a past time";
export const TYPE_IGNORED = "This server did not apply the Entity type filter; try again after its upgrade.";
export const TYPE_PARTIAL = "Some results could not be type-checked and were left out.";

/** Why a search refused the type (`entity_type_unknown`, `entity_type_pending`). */
export type TypeRefusal = "unknown" | "pending";

/** The line for a type not accepted here, in the page's words rather than the server's: one
 *  retired since the options were read (`unknown`, also said of a namespace the search
 *  left out as the type is not accepted there), or one still to be accepted (`pending`). */
export function typeRefusedLine(type: string, namespace: string, why: TypeRefusal = "unknown"): string {
  if (why === "pending") return `${type} is pending in ${namespace}; an admin accepts it in Settings → Structure.`;
  return `${type} is not an accepted entity type in ${namespace}. Pick another type or clear the filter.`;
}

/** The line for a type the server checked on the ranked hits alone. */
export function typeRankedOnlyLine(type: string): string {
  return `${type} was checked on the ranked results alone, so fewer results may show.`;
}

/** What the answer's `type_check` says about the namespace the page shows: one line each. A
 *  namespace the search left out (`skipped`), as the type is not accepted there while
 *  another namespace it read accepts it, is said as a refusal is. */
export function typeCheckLines(check: TypeCheck | null, type: string, namespace: string): string[] {
  if (check === null) return [];
  return [
    ...(check.skipped.includes(namespace) ? [typeRefusedLine(type, namespace)] : []),
    ...(check.ranked_only.includes(namespace) ? [typeRankedOnlyLine(type)] : []),
    ...(check.partial ? [TYPE_PARTIAL] : []),
  ];
}

/**
 * The Memories page's Entity type select, the search's `entity_type` ("" is any type). Its
 * options are the namespace's accepted types in tree order, read on the first open
 * (`onOpen`); the type the address names stays an option before that read lands, and after
 * the type left the list, so the select shows what the search sends.
 */
export function EntityTypeSelect({
  types,
  opened,
  onOpen,
  value,
  onChange,
  className,
  describedBy,
}: {
  types: EntityTypesRead;
  opened: boolean;
  onOpen: () => void;
  value: string;
  onChange: (type: string) => void;
  className?: string;
  describedBy?: string;
}) {
  const listed = types.read?.types ?? [];
  return (
    <Select
      value={value}
      onSelect={onChange}
      onOpenChange={(open) => {
        if (open) onOpen();
      }}
      triggerProps={{ "aria-label": "Entity type", "aria-describedby": describedBy }}
      className={className}
    >
      <Select.Item value="">Any type</Select.Item>
      {value && !listed.some((t) => t.name === value) && <Select.Item value={value}>{value}</Select.Item>}
      {/* A line, not an item: an item's value could be a type's name. */}
      {opened && types.read === null && types.error === null && (
        <p role="status" className="px-3 py-1 text-xs text-text-muted">
          Loading types…
        </p>
      )}
      {listed.map((t) => (
        <Select.Item key={t.name} value={t.name}>
          {typeOptionText(t)}
        </Select.Item>
      ))}
    </Select>
  );
}

/** Under the toolbar: why the select offers no type (the read failed, or none is accepted). */
export function EntityTypeReadState({ types }: { types: EntityTypesRead }) {
  if (types.error !== null)
    return (
      <p role="alert" className="mb-3 flex flex-wrap items-center gap-x-3 text-xs text-danger">
        {TYPES_UNREAD}
        <Button type="empty" htmlType="button" onClick={types.retry}>
          Retry
        </Button>
      </p>
    );
  if (types.read?.types.length === 0)
    return (
      <p className="mb-3 text-xs text-text-muted">
        {NO_TYPES} <OpenStructure />
      </p>
    );
  return null;
}
