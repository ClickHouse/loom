import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import {
  DUPLICATE_LIST_LIMIT,
  listMemoryDuplicates,
  resolveMemoryDuplicate,
  type MemoryDuplicateCluster,
  type Scope,
} from "../../api";
import { parseChTime } from "../../lib/chTime";
import { useMounted } from "../../lib/hooks";
import { inTurn } from "../../lib/inTurn";
import { useRestingOn } from "../../lib/useRestingOn";
import { toast, toastError } from "../../components/Toast";
import { ChoiceGroup } from "../../components/ui/ChoiceGroup";
import { Modal, ModalFooter } from "../../components/ui/Modal";

type Policy = "canonical" | "newest";
const KEEP_ORIGINAL = "Keep the original in each group";

/** Copies can be seconds apart. The date alone cannot explain the choice. */
function WrittenBy({ agent, time }: { agent: string; time?: string | null }) {
  const stamp = parseChTime(time)?.toISOString();
  return (
    <span className="block text-xs text-text-muted">
      {agent || "Unnamed writer"}
      {stamp && (
        <>
          {" "}
          ·{" "}
          <time className="inline-block break-normal" dateTime={stamp}>
            {stamp.replace("T", " ").replace(/(?:\.000)?Z$/, " UTC")}
          </time>
        </>
      )}
    </span>
  );
}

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
    if (!Number.isFinite(newest)) return "At least one memory has no usable write time.";
    if (dates.indexOf(newest) !== dates.lastIndexOf(newest)) return "Several memories share the latest write time.";
    keep = members[dates.indexOf(newest)];
  }
  return { group, keep, remove: members.filter((m) => m !== keep) };
}

// The list and the confirmation must distinguish the same copies, even when
// different writers use keys that look identical on screen.
export function duplicateLabels(groups: MemoryDuplicateCluster[]) {
  const seen = new Set<string>();
  const repeated = new Set<string>();
  const visible = (key: string) => key.trim().replace(/\s+/g, " ");
  for (const group of groups) {
    for (const key of [group.canonical_key, ...group.duplicates.map((m) => m.memory_key)]) {
      const label = visible(key);
      if (seen.has(label)) repeated.add(label);
      seen.add(label);
    }
  }
  return (key: string, id: string) => {
    const label = visible(key);
    if (!label) return "ID " + id;
    return repeated.has(label) ? `${key} (ID ${id})` : key;
  };
}

/** A restore can keep an ID under several writers. A second holder may be outside the list. */
export function ambiguousIds(group: MemoryDuplicateCluster) {
  const shared = new Set(group.ambiguous_ids);
  const seen = new Set([group.canonical_id]);
  for (const { memory_id } of group.duplicates) {
    if (seen.has(memory_id)) shared.add(memory_id);
    seen.add(memory_id);
  }
  return [...shared];
}

export function DuplicateReview({
  scope,
  groups: loaded,
  held,
  onDone,
}: {
  scope: Scope;
  groups: MemoryDuplicateCluster[];
  held: boolean;
  onDone: () => void;
}) {
  // A background refresh must never add a group to a pending confirmation.
  const [preview, setPreview] = useState<MemoryDuplicateCluster[] | null>(null);
  const open = preview !== null;
  const groups = preview ?? loaded;
  const [policy, setPolicy] = useState<Policy>("canonical");
  const [excluded, setExcluded] = useState(new Set<string>());
  const [progress, setProgress] = useState<number | null>(null);
  const mounted = useMounted();
  const eligible = groups.filter(
    (g) =>
      g.bulk_revision &&
      g.canonical_id &&
      g.canonical_key &&
      g.dup_count > 0 &&
      g.dup_count === g.duplicates.length &&
      !ambiguousIds(g).length &&
      g.duplicates.every((d) => d.pair_revision !== ""),
  );
  const identify = duplicateLabels(open ? groups : []);
  const choices = eligible.map((group) => ({ group, choice: plan(group, policy) }));
  const plans = choices.flatMap(({ choice }) => (typeof choice === "string" ? [] : [choice]));
  const skipped = choices.flatMap(({ group, choice }) =>
    typeof choice === "string" ? [{ group, reason: choice }] : [],
  );
  const selected = plans.filter((p) => !excluded.has(p.group.canonical_id));
  const removed = selected.flatMap((p) => p.remove);
  const resting = useRestingOn(scope, open ? removed.map((m) => m.memory_key) : []);
  const busy = progress !== null;
  if (groups.every((g) => ambiguousIds(g).length > 0)) return null;
  if (!eligible.length)
    return (
      <p className="text-sm text-text-muted">
        No group is ready for bulk cleanup. Check each group for shared IDs, missing copies, linked redirects, or
        protected or time-limited memories.
      </p>
    );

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
    let kept = 0;
    let firstError: unknown;
    const results = await inTurn(selected, 3, async ({ group, keep }) => {
      const now = current.get(group.canonical_id);
      if (
        !now ||
        now.bulk_revision !== group.bulk_revision ||
        now.dup_count !== group.dup_count ||
        ambiguousIds(now).length ||
        now.duplicates.some((d) => d.pair_revision === "")
      )
        return false;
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
          // It changed or was deleted meanwhile, and its pair has left the queue.
          if (!result.canonical_tombstoned) kept++;
          else if (mounted.current) setProgress(++done);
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
      `${done} ${done === 1 ? "copy" : "copies"} deleted${failed ? ` · ${failed} ${failed === 1 ? "group" : "groups"} left for review` : ""}${kept ? ` · ${kept} changed or gone meanwhile` : ""}`,
      failed || kept ? "error" : "ok",
    );
    setProgress(null);
    setPreview(null);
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
          setPreview(loaded);
        }}
      >
        {loaded.length >= DUPLICATE_LIST_LIMIT
          ? `Review the ${loaded.length} largest groups`
          : "Review all duplicate memories"}
      </Button>
      <Modal
        open={open}
        onOpenChange={(next) => !busy && !next && setPreview(null)}
        title="Review duplicate memories"
        initialFocus="dialog"
        className="max-w-[680px]"
        description={`${groups.length === 1 ? "Check which copy to keep." : `Review the ${groups.length} loaded groups. Only checked groups change.`} Deleted memories can be restored for 14 days.`}
      >
        <ChoiceGroup<Policy>
          label="Which memory should stay?"
          value={policy}
          onChange={setPolicy}
          disabled={busy}
          options={[
            { value: "canonical", label: KEEP_ORIGINAL },
            {
              value: "newest",
              label: "Keep newest in each group",
              hint: "Compare when each memory was first saved. Review ties and missing dates individually.",
            },
          ]}
        />
        {eligible.length < groups.length && (
          <p className="text-sm text-text-muted">
            {groups.length - eligible.length} {groups.length - eligible.length === 1 ? "group" : "groups"} excluded from
            bulk cleanup. Loom skips groups with shared IDs, incomplete groups, linked redirects, and protected or
            time-limited memories.
          </p>
        )}
        {skipped.length > 0 && (
          <p role="status" className="text-sm text-text-muted">
            {skipped.length} {skipped.length === 1 ? "group has" : "groups have"} no clear newest memory. Choose “
            {KEEP_ORIGINAL}” or cancel to compare copies individually.
          </p>
        )}
        {!busy && plans.length > 0 && (
          <p className="mt-3 text-sm" role="status">
            {selected.length === 0
              ? "Select at least one group."
              : `${selected.length} ${selected.length === 1 ? "group" : "groups"} selected. Keep ${selected.length} ${selected.length === 1 ? "memory" : "memories"} and delete ${removed.length} ${removed.length === 1 ? "copy" : "copies"}.`}
          </p>
        )}
        <ul className="mt-4 max-h-[40vh] space-y-3 overflow-auto">
          {plans.map(({ group, keep, remove }) => {
            const included = !excluded.has(group.canonical_id);
            const name = identify(group.canonical_key, group.canonical_id);
            return (
              <li key={group.canonical_id} className="flex items-start gap-2 text-sm">
                <Checkbox
                  aria-label={`Include group for ${name}`}
                  checked={included}
                  disabled={busy}
                  onClick={() =>
                    setExcluded((prev) => {
                      const next = new Set(prev);
                      if (!next.delete(group.canonical_id)) next.add(group.canonical_id);
                      return next;
                    })
                  }
                />
                <ul aria-label={`Copies of ${name}`} className="min-w-0 space-y-2 [overflow-wrap:anywhere]">
                  <li>
                    <strong>
                      {included ? "Keep" : "Skip"} {identify(keep.memory_key, keep.memory_id)}
                    </strong>{" "}
                    <WrittenBy agent={keep.agent} time={keep.created_at} />
                  </li>
                  {remove.map((m) => (
                    <li className="text-text-muted" key={m.memory_id}>
                      {included ? "Delete" : "Skip"} {identify(m.memory_key, m.memory_id)}{" "}
                      <WrittenBy agent={m.agent} time={m.created_at} />
                    </li>
                  ))}
                </ul>
              </li>
            );
          })}
          {skipped.map(({ group, reason }) => (
            <li key={group.canonical_id} className="text-sm [overflow-wrap:anywhere]">
              Skipped <strong>{identify(group.canonical_key, group.canonical_id)}</strong> ·{" "}
              {group.canonical_agent || "Unnamed writer"}
              <p className="text-text-muted">{reason}</p>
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
          <Button htmlType="button" type="secondary" disabled={busy} onClick={() => setPreview(null)}>
            Cancel
          </Button>
          <Button
            htmlType="button"
            type="danger"
            disabled={busy || held || removed.length === 0}
            onClick={() => void apply()}
          >
            {removed.length === 0
              ? "No copies selected"
              : `Delete ${removed.length} ${removed.length === 1 ? "copy" : "copies"}`}
          </Button>
        </ModalFooter>
      </Modal>
    </div>
  );
}
