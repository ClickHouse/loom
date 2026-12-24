import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { listMemoryDuplicates, resolveMemoryDuplicate, type MemoryDuplicateCluster, type Scope } from "../../api";
import { parseChTime } from "../../lib/chTime";
import { useMounted } from "../../lib/hooks";
import { inTurn } from "../../lib/inTurn";
import { useRestingOn } from "../../lib/useRestingOn";
import { toast, toastError } from "../../components/Toast";
import { ChoiceGroup } from "../../components/ui/ChoiceGroup";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { ListTime } from "../../components/ui/ListTime";

type Policy = "canonical" | "newest";

function plan(group: MemoryDuplicateCluster, policy: Policy) {
  const original = {
    memory_id: group.canonical_id,
    memory_key: group.canonical_key,
    agent: group.canonical_agent,
    created_at: group.canonical_created_at,
  };
  const members = [original, ...group.duplicates];
  let keep: MemoryDuplicateCluster["duplicates"][number] = original;
  if (policy === "newest") {
    const dates = members.map((m) => parseChTime(m.created_at)?.getTime() ?? NaN);
    const newest = Math.max(...dates);
    // An undated member or a tie cannot identify a single newest memory.
    if (!Number.isFinite(newest) || dates.indexOf(newest) !== dates.lastIndexOf(newest)) return null;
    keep = members[dates.indexOf(newest)];
  }
  return { group, keep, remove: members.filter((m) => m !== keep) };
}

// A refresh can return the same copies in a different order.
function matchesPreview(before: MemoryDuplicateCluster, now: MemoryDuplicateCluster) {
  return (
    now.bulk_reviewable &&
    now.canonical_key === before.canonical_key &&
    now.canonical_agent === before.canonical_agent &&
    now.canonical_created_at === before.canonical_created_at &&
    now.dup_count === before.dup_count &&
    now.duplicates.length === before.duplicates.length &&
    before.duplicates.every((d) =>
      now.duplicates.some(
        (m) =>
          m.memory_id === d.memory_id &&
          m.memory_key === d.memory_key &&
          m.agent === d.agent &&
          m.created_at === d.created_at,
      ),
    )
  );
}

export function DuplicateReview({
  scope,
  groups,
  held,
  onDone,
}: {
  scope: Scope;
  groups: MemoryDuplicateCluster[];
  held: boolean;
  onDone: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [policy, setPolicy] = useState<Policy>("canonical");
  const [excluded, setExcluded] = useState(new Set<string>());
  const [progress, setProgress] = useState<number | null>(null);
  const mounted = useMounted();
  const eligible = groups.filter(
    (g) =>
      g.bulk_reviewable && g.canonical_id && g.canonical_key && g.dup_count > 0 && g.dup_count === g.duplicates.length,
  );
  const plans = eligible.map((g) => plan(g, policy)).filter((p) => p !== null);
  const selected = plans.filter((p) => !excluded.has(p.group.canonical_id));
  const removed = selected.flatMap((p) => p.remove);
  const resting = useRestingOn(scope, open ? removed.map((m) => m.memory_key) : []);
  const busy = progress !== null;
  if (!eligible.length) return <p className="text-sm text-text-muted">These groups need individual review.</p>;

  const apply = async () => {
    if (held || busy || !selected.length) return;
    setProgress(0);
    let current: Map<string, MemoryDuplicateCluster>;
    try {
      const { clusters } = await listMemoryDuplicates(scope);
      current = new Map(clusters.map((c) => [c.canonical_id, c]));
    } catch (e) {
      if (mounted.current) {
        toastError("Couldn't check the duplicate groups again", e, { read: true });
        setProgress(null);
      }
      return;
    }
    let done = 0;
    let firstError: unknown;
    const results = await inTurn(selected, 3, async ({ group, keep }) => {
      const now = current.get(group.canonical_id);
      if (!now || !matchesPreview(group, now)) return false;
      try {
        // The other copies name the original. Promote its replacement only after
        // every sibling is gone, or a failed decision would orphan those siblings.
        for (const d of group.duplicates) {
          if (d.memory_id === keep.memory_id) continue;
          if (!mounted.current) return false;
          const result = await resolveMemoryDuplicate(scope, group, d.memory_id, "keep_canonical");
          if (!result.duplicate_tombstoned) return false;
          if (mounted.current) setProgress(++done);
        }
        if (keep.memory_id !== group.canonical_id) {
          if (!mounted.current) return false;
          const result = await resolveMemoryDuplicate(scope, group, keep.memory_id, "keep_duplicate");
          if (!result.canonical_tombstoned) return false;
          if (mounted.current) setProgress(++done);
        }
        return true;
      } catch (e) {
        firstError ??= e;
        return false;
      }
    });
    if (!mounted.current) return;
    const failed = results.filter((r) => !r).length;
    if (firstError) toastError("Couldn't resolve a duplicate", firstError);
    toast(
      `${done} ${done === 1 ? "copy" : "copies"} deleted${failed ? ` · ${failed} ${failed === 1 ? "group" : "groups"} left for review` : ""}`,
      failed ? "error" : "ok",
    );
    setProgress(null);
    setOpen(false);
    onDone();
  };

  return (
    <div className="mb-3">
      <Button
        htmlType="button"
        type="secondary"
        disabled={held}
        onClick={() => {
          setPolicy("canonical");
          setExcluded(new Set());
          setOpen(true);
        }}
      >
        Review all duplicate memories
      </Button>
      <Modal
        open={open}
        onOpenChange={(next) => !busy && setOpen(next)}
        title="Review duplicate memories"
        initialFocus="dialog"
        className="max-w-[680px]"
        description={`Review the ${groups.length} loaded ${groups.length === 1 ? "group" : "groups"}. Only checked groups change. Deleted memories can be restored for 14 days.`}
      >
        <ChoiceGroup<Policy>
          label="Which memory should stay?"
          value={policy}
          onChange={setPolicy}
          disabled={busy}
          options={[
            { value: "canonical", label: "Keep the canonical memory" },
            {
              value: "newest",
              label: "Keep newest in each group",
              hint: "Use the first write time. Leave ties and missing dates for individual review.",
            },
          ]}
        />
        {plans.length < groups.length && (
          <p className="text-sm text-text-muted">
            {groups.length - plans.length} left for individual review. These groups are incomplete, have a protected or
            unavailable memory, or lack a clear winner.
          </p>
        )}
        <ul className="mt-4 max-h-[40vh] space-y-3 overflow-auto">
          {plans.map(({ group, keep, remove }) => (
            <li key={group.canonical_id} className="flex items-start gap-2 text-sm">
              <Checkbox
                aria-label={`Include group for ${group.canonical_key}`}
                checked={!excluded.has(group.canonical_id)}
                disabled={busy}
                onClick={() =>
                  setExcluded((prev) => {
                    const next = new Set(prev);
                    if (!next.delete(group.canonical_id)) next.add(group.canonical_id);
                    return next;
                  })
                }
              />
              <div className="min-w-0 break-all">
                <strong>Keep {keep.memory_key}</strong> · {keep.agent}{" "}
                {keep.created_at && <ListTime time={keep.created_at} quiet />}
                {remove.map((m) => (
                  <div className="text-text-muted" key={m.memory_id}>
                    Delete {m.memory_key} · {m.agent} {m.created_at && <ListTime time={m.created_at} quiet />}
                  </div>
                ))}
              </div>
            </li>
          ))}
        </ul>
        {resting && (
          <p className="text-sm">
            {resting.atLeast ? "At least " : ""}
            {resting.n} dependent memories will be flagged.
          </p>
        )}
        {busy && (
          <p role="status">
            Deleted {progress} of {removed.length} copies
          </p>
        )}
        <ModalFooter>
          <Button htmlType="button" type="secondary" disabled={busy} onClick={() => setOpen(false)}>
            Cancel
          </Button>
          <Button
            htmlType="button"
            type="danger"
            disabled={busy || held || removed.length === 0}
            onClick={() => void apply()}
          >
            Delete {removed.length} {removed.length === 1 ? "copy" : "copies"}
          </Button>
        </ModalFooter>
      </Modal>
    </div>
  );
}
