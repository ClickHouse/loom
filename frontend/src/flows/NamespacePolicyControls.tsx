import { forwardRef, useImperativeHandle, useState } from "react";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import type { NamespaceInfo, NamespaceRegisterFields, ProposalPolicy } from "../api";
import { oneOf } from "../lib/oneOf";

interface Props {
  namespace: NamespaceInfo;
  locked: boolean;
  save: (patch: Partial<NamespaceRegisterFields>) => Promise<void>;
}

export interface PolicyControlsHandle {
  cancelDrafts: () => boolean;
}

// What a namespace with no stored policy runs with.
const DEFAULT_POLICY: ProposalPolicy = { mode: "manual", min_passes: 2, max_fails: 0, reject_after_fails: 0 };

type Count = "min_passes" | "max_fails" | "reject_after_fails";
// The range the server takes for each count.
const LOWEST: Record<Count, number> = { min_passes: 1, max_fails: 0, reject_after_fails: 0 };
const HIGHEST = 1000;
const NO_DRAFTS: Record<Count, string | null> = { min_passes: null, max_fails: null, reject_after_fails: null };

// The stored sweep is true, false or null; a Select's values are strings.
const SWEEP = [
  ["inherit", "Let Loom decide", null],
  ["always", "Always", true],
  ["never", "Never", false],
] as const;

/** A memory namespace's proposal policy and its coverage sweep, in the settings dialog. */
export const NamespacePolicyControls = forwardRef<PolicyControlsHandle, Props>(function NamespacePolicyControls(
  { namespace, locked, save },
  ref,
) {
  const policy = namespace.proposal_policy ?? DEFAULT_POLICY;
  // A count's text while it is being edited; a count with no draft shows the stored one.
  const [drafts, setDrafts] = useState(NO_DRAFTS);

  // The dialog's Escape handler asks first: Escape restores a typed count before it closes.
  useImperativeHandle(
    ref,
    () => ({
      cancelDrafts() {
        if (Object.values(drafts).every((text) => text === null)) return false;
        setDrafts(NO_DRAFTS);
        return true;
      },
    }),
    [drafts],
  );

  // Blur (and Enter, which blurs) commits a whole number in the count's range that differs
  // from the stored one; anything else reverts without a request. The server replaces the
  // policy whole, so the other three fields go with it.
  const commit = async (count: Count) => {
    const text = drafts[count];
    if (text === null) return;
    const value = Number(text);
    const inRange = Number.isInteger(value) && value >= LOWEST[count] && value <= HIGHEST;
    if (text.trim() !== "" && inRange && value !== policy[count]) {
      await save({ proposal_policy: { ...policy, [count]: value } });
    }
    setDrafts((current) => ({ ...current, [count]: null }));
  };

  const countField = (count: Count, id: string, label: string, hintId: string) => (
    <NumberField
      id={id}
      label={label}
      aria-describedby={hintId}
      min={String(LOWEST[count])}
      max={String(HIGHEST)}
      step="1"
      value={drafts[count] ?? String(policy[count])}
      disabled={locked}
      onChange={(text) => setDrafts((current) => ({ ...current, [count]: text }))}
      onBlur={() => void commit(count)}
      onKeyDown={(e) => {
        if (e.key === "Enter") e.currentTarget.blur();
      }}
    />
  );

  const sweep = SWEEP.find(([, , stored]) => stored === (namespace.coverage_sweep ?? null)) ?? SWEEP[0];

  return (
    <>
      <fieldset className="min-w-0 space-y-3">
        <legend className="mb-1 text-sm text-text">Proposals</legend>
        <div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            {countField("min_passes", "ns-proposal-min-passes", "Passed graded runs needed", "ns-proposal-ready-hint")}
            {countField("max_fails", "ns-proposal-max-fails", "Failed graded runs allowed", "ns-proposal-ready-hint")}
          </div>
          <p id="ns-proposal-ready-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
            A proposal is marked ready to accept after this many graded runs passed and at most this many failed.
          </p>
        </div>
        {/* A Select, as the dialog's other single choices are: each pick saves. */}
        <Select
          label="Rejecting"
          value={policy.mode}
          disabled={locked}
          onSelect={(v) => {
            const mode = oneOf(["manual", "auto"] as const, v);
            if (mode && mode !== policy.mode) void save({ proposal_policy: { ...policy, mode } });
          }}
          options={[
            { value: "manual", label: "By a person only" },
            { value: "auto", label: "Automatically" },
          ]}
        />
        {/* Shown in both modes: the server marks a proposal ready to reject at this count
            whatever the mode, and the stored count rejects once the mode is automatic. */}
        <div>
          {countField(
            "reject_after_fails",
            "ns-proposal-reject-after",
            policy.mode === "auto" ? "Failed graded runs that reject" : "Failed graded runs that mark ready to reject",
            "ns-proposal-reject-hint",
          )}
          <p id="ns-proposal-reject-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
            {policy.mode === "auto"
              ? "Reject a proposal after this many failed graded runs. 0 never rejects."
              : "A proposal is marked ready to reject after this many failed graded runs. 0 never marks one."}
          </p>
        </div>
        <p className="m-0 text-xs leading-relaxed text-text-muted">
          Loom never accepts a proposal. An admin of this namespace who did not propose it accepts it.
        </p>
      </fieldset>

      <div>
        <Select
          label="Coverage sweep"
          value={sweep[0]}
          disabled={locked}
          triggerProps={{ "aria-describedby": "ns-coverage-sweep-hint" }}
          onSelect={(v) => {
            const next = SWEEP.find(([value]) => value === v);
            if (next && next[0] !== sweep[0]) void save({ coverage_sweep: next[2] });
          }}
          options={SWEEP.map(([value, label]) => ({ value, label }))}
        />
        <p id="ns-coverage-sweep-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
          After extracting facts from a conversation, Loom reads the turns no fact came from once more. It finds more
          facts in dense material and costs one more model call. Left to Loom, it runs only on fact-dense turns.
        </p>
      </div>
    </>
  );
});
