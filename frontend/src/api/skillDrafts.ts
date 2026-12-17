/** What a read of the drafts that wait in one namespace asks `skill.list` for: that
 *  namespace's own skills, in every state, whose latest revision is a draft. The Review
 *  queue's Skills tab lists with it. */
export const WAITING_DRAFTS = {
  namespace_scope: "this",
  kind: "team",
  state: "all",
  open_draft_only: true,
} as const;
