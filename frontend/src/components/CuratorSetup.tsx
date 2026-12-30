import type { CuratorBudget, CuratorSetup } from "../api/curator";

/** What a prerequisite is needed for, by the server's code; a code this build has no words
 *  for is shown as it is. */
const NEEDED_FOR: Record<string, string> = {
  pass: "scheduled reviews",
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
  return `The daily limit for Curator’s model calls is $${budget.curator_cap_usd.toFixed(2)} within this namespace’s $${budget.cap_usd.toFixed(2)} daily limit.`;
}

// Setup titles describe success. Reading one as a status can say an inactive worker is on.
const MISSING = new Map([
  ["deployment_on", "Scheduled reviews are disabled for this deployment"],
  ["fleet_ready", "Loom cannot confirm that all servers support scheduled reviews"],
  ["mode", "Scheduled reviews are off in this namespace"],
  ["restricted_serve", "Workers need permission to read this namespace"],
  ["provider", "No model provider is configured for this deployment"],
  ["model_on", "The organization must allow model calls"],
  ["under_cap", "Curator needs budget for model calls. Check the namespace’s daily limit and Curator’s share"],
  ["guide", "Curator needs a team guide in this namespace"],
  ["gaps_on", "Knowledge gaps are off for this deployment"],
  ["capture_on", "This namespace must allow saving search text"],
  ["shared_documents", "Curator needs a shared document in this namespace"],
  ["under_draft_cap", "Curator needs room in the queue of drafted answers"],
]);

const OPERATOR_ACTIONS = new Map([
  ["deployment_on", "Ask a deployment operator to check LOOM_CURATOR_ENABLED."],
  ["fleet_ready", "Ask a deployment operator to check the rollout."],
  ["restricted_serve", "Ask a deployment operator to check worker access for scheduled reviews."],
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
        {entries.map((s) => {
          const action = s.needed_for === "pass" && s.changed_by === "operator" ? OPERATOR_ACTIONS.get(s.code) : null;
          return (
            <li key={s.code} className="[overflow-wrap:anywhere]">
              {missing(s)}.{" "}
              <span className="text-text-muted">
                {action ??
                  `Needed for ${NEEDED_FOR[s.needed_for] ?? s.needed_for}. ${CHANGED_BY[s.changed_by] ?? s.changed_by} can change this.`}
              </span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
