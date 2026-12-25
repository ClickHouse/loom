import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import type { EntityTypeOption } from "../../api";
import { NO_TYPES } from "./Facets";
import { OpenStructure } from "./FollowRelation";
import { useEntityTypes } from "./useEntityTypes";

export const TYPES_UNREAD = "Could not read the entity types.";

/** An option's words: "microservice, a kind of service", or the name of a top-level type. */
export function typeOptionText(t: EntityTypeOption): string {
  return t.parent_type ? `${t.name}, a kind of ${t.parent_type}` : t.name;
}

/**
 * OtherEndType — the Inspector's "Other end's type" select over a node's typed facts: the
 * accepted entity types the Type facet offers, read on the first open, so a node shown
 * without one reads nothing. "" is any type.
 */
export function OtherEndType({
  identity,
  value,
  onChange,
}: {
  identity: { org: string; namespace: string };
  value: string;
  onChange: (type: string) => void;
}) {
  const [opened, setOpened] = useState(false);
  const { read, error, retry } = useEntityTypes(identity, opened, { counts: false });
  return (
    <div className="mb-1.5 text-xs">
      <Select
        id="graph-other-type"
        label="Other end's type"
        value={value}
        onSelect={onChange}
        onOpenChange={(open) => {
          if (open) setOpened(true);
        }}
      >
        <Select.Item value="">Any type</Select.Item>
        {opened && read === null && error === null && (
          <Select.Item value="loading" disabled>
            Loading types…
          </Select.Item>
        )}
        {read?.types.map((t) => (
          <Select.Item key={t.name} value={t.name}>
            {typeOptionText(t)}
          </Select.Item>
        ))}
      </Select>
      {error !== null && (
        <p role="alert" className="mt-1 text-danger">
          {TYPES_UNREAD}{" "}
          <Button type="empty" htmlType="button" onClick={retry}>
            Retry
          </Button>
        </p>
      )}
      {read?.types.length === 0 && (
        <p className="mt-1 text-text-muted">
          {NO_TYPES} <OpenStructure />
        </p>
      )}
    </div>
  );
}
