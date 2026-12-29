import type { CuratorBudget, CuratorSetup } from "../api/curator";

/** What a prerequisite is needed for, by the server's code; a code this build has no words
 *  for is shown as it is. */
const NEEDED_FOR: Record<string, string> = {
  pass: "a pass",
  opinions: "model opinions",
  drafts: "a draftable question",
  repeated_questions: "a draft from a repeated question",
};

/** Who can change a prerequisite, by the server's role code; a code this build has no
 *  words for is shown as it is. */
export const CHANGED_BY: Record<string, string> = {
  operator: "An operator of this deployment",
  org_admin: "An org admin",
  namespace_admin: "A namespace admin",
};

/** The prerequisites that stand in the way of what `mode` asks for: none while it is off,
 *  what a pass needs in any other mode, and what the model's opinions and a draftable
 *  question need as well in `assist`. */
export function unmetSetup(setup: CuratorSetup[] | undefined, mode: string | undefined): CuratorSetup[] {
  if (!mode || mode === "off") return [];
  return (setup ?? []).filter((s) => !s.met && (s.needed_for === "pass" || mode === "assist"));
}

/** The most the curator's model calls may spend in 24 hours, in words: its share of the
 *  namespace's daily cost cap. */
export function curatorAllowance(budget: CuratorBudget): string {
  if (budget.unavailable) return "The namespace's daily cost cap could not be read.";
  if (budget.cap_usd <= 0) return "This namespace has no daily cost cap, so the curator's model calls are not capped.";
  return `The curator's model calls may spend up to $${budget.curator_cap_usd.toFixed(2)} in 24 hours, its share of this namespace's $${budget.cap_usd.toFixed(2)} daily cost cap.`;
}

// Setup titles describe success. Reading one as a status can say an inactive worker is on.
const MISSING = new Map([
  ["deployment_on", "Scheduled reviews are disabled for this deployment"],
  ["fleet_ready", "Some servers still need a version that supports Curator"],
  ["mode", "Scheduled reviews are off in this namespace"],
  ["restricted_serve", "Workers cannot read namespaces with this classification"],
  ["provider", "No model provider is configured for this deployment"],
  ["model_on", "Model calls are off for this organization"],
  ["under_cap", "Curator has reached its share of the daily spending limit"],
  ["guide", "This namespace has no team guide"],
  ["gaps_on", "Knowledge gaps are off for this deployment"],
  ["capture_on", "This namespace does not save the text of searches"],
  ["shared_documents", "This namespace has no shared document"],
  ["under_draft_cap", "The queue of drafted answers is full"],
]);

function missing(setup: CuratorSetup) {
  return MISSING.get(setup.code) ?? `The requirement “${setup.title}” is unmet`;
}

/** Show what is missing, which feature needs it and who can change it. */
export function UnmetSetup({ entries }: { entries: CuratorSetup[] }) {
  if (entries.length === 0) return null;
  return (
    <div className="text-sm">
      <p className="m-0">What’s missing</p>
      <ul className="m-0 mt-1 list-disc space-y-0.5 pl-5">
        {entries.map((s) => (
          <li key={s.code}>
            {missing(s)}.{" "}
            <span className="text-text-muted">
              Needed for {NEEDED_FOR[s.needed_for] ?? s.needed_for}. {CHANGED_BY[s.changed_by] ?? s.changed_by} can
              change this.
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}
