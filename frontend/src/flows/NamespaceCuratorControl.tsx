import { Select } from "@clickhouse/click-ui/Select";
import type { NamespaceInfo, NamespaceRegisterFields } from "../api";
import { isOwnPlace } from "../lib/namespace";
import { oneOf } from "../lib/oneOf";

interface Props {
  namespace: NamespaceInfo;
  locked: boolean;
  save: (patch: Partial<NamespaceRegisterFields>) => Promise<void>;
}

// The modes this dashboard sets, with the words the control shows for each.
const MODES = [
  ["off", "Off"],
  ["findings", "Findings only, no model"],
] as const;

/** A memory namespace's curator mode, in the settings dialog. */
export function NamespaceCuratorControl({ namespace, locked, save }: Props) {
  const stored = namespace.curator_mode || "off";
  // The server refuses every mode but off on a person's own namespace.
  const personal = isOwnPlace(namespace.namespace, namespace.owner_email);
  // A stored mode this dashboard does not set is listed by its name, so the control shows
  // what is stored. No save sends the mode unless a pick here changes it.
  const options = [
    ...MODES.map(([value, label]) => ({ value: value as string, label: label as string })),
    ...(MODES.some(([value]) => value === stored) ? [] : [{ value: stored, label: stored }]),
  ];

  return (
    <div>
      {/* A Select, as the dialog's other single choices are: each pick saves. */}
      <Select
        label="Curator"
        value={stored}
        disabled={locked || personal}
        triggerProps={{ "aria-describedby": "ns-curator-hint" }}
        onSelect={(v) => {
          const next = oneOf(
            MODES.map(([value]) => value),
            v,
          );
          if (next && next !== stored) void save({ curator_mode: next });
        }}
        options={options}
      />
      <p id="ns-curator-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
        {personal
          ? "A person's own namespace is never read by the curator, so it stays off."
          : "With findings, a scheduled pass reports what in this namespace needs a person: the proposal queue, the facts that need a second look, the startup budget and the facts to pin or unpin. It calls no model and changes no fact. A pass runs only where the operator of this deployment has turned the curator on."}
      </p>
    </div>
  );
}
