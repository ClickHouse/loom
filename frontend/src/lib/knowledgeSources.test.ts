import { describe, expect, it } from "vitest";
import {
  declaresRights,
  addedNotMined,
  addedPerItem,
  minesPerItem,
  ROLLING_NOT_MINED,
  takesUnfurl,
  unfurlCountsLine,
  unfurlLine,
  BLANK_SYNC,
  BLOCKED_ACTION,
  BLOCKED_LINE,
  statusBadge,
  TIP_LINE_STATUSES,
  absentHeldLine,
  absentHeldSourcesWords,
  acceptAbsentDescription,
  acceptAbsentOnly,
  acceptAbsentTitle,
  accessRuleWords,
  burstMax,
  CAPABILITY_ROWS,
  capabilityWord,
  CONTAINER_STATE_WORDS,
  containerStateWords,
  copiesWords,
  copiesWithheld,
  outsideBound,
  withheldSourcesWords,
  copiesExpired,
  commentsChoice,
  addFileType,
  allFileTypesChecked,
  DEFAULT_FILE_TYPES,
  containerLabel,
  containerLine,
  containersShownLine,
  DEFAULT_INCLUDE,
  detailsHidden,
  credentialLabel,
  cutLine,
  durationWords,
  observedLines,
  emptyAssignmentDraft,
  emptySourceForm,
  evidenceWords,
  excludedWords,
  exclusionRefusal,
  exclusionsUnreadable,
  folderIds,
  formFollowStore,
  groupEvidenceLine,
  NO_IDENTITY_SOURCE_LINE,
  noIdentitySource,
  hasExclusionList,
  heldPartitionLines,
  isRolling,
  rollingChoice,
  rollingDaysProblem,
  rollingForm,
  rollingDaysValid,
  rollingAgeLine,
  rollingLine,
  ROLLING_DAYS_MAX,
  takesTermsAttestation,
  termsAttested,
  termsLine,
  ROLLING_DEFAULT_LINE,
  ALL_FILE_TYPES,
  FILE_TYPES,
  FILE_TYPES_SUPPORTED,
  fileTypePatterns,
  fileTypesProblem,
  NO_FILE_TYPE,
  mediaKindsNotice,
  parseFileTypes,
  pressAllFileTypes,
  kindLabel,
  laggingLine,
  databaseIds,
  meetingIds,
  missingScopeLine,
  missingScopesLines,
  notionExclusionProblems,
  pageIds,
  pageStoreDashedId,
  participantsUnavailableLine,
  turnMapped,
  turnTimesLine,
  RECORDING_LINKS_HELP,
  probeCount,
  probeReach,
  projectIds,
  removedForGoodMessage,
  retiredMessage,
  revalidatedLine,
  revocationLine,
  revokedSourceLines,
  rpsOf,
  rpsWords,
  sourceAddBody,
  sourceAddSent,
  PATH_POLICY,
  pathWord,
  readerPolicyShort,
  renewMessage,
  sourceItemText,
  sourceFormFingerprint,
  sourceFormProblems,
  sourceNameProblem,
  sourceOfTags,
  notImported,
  objectCounts,
  OBJECT_REASONS,
  failedObjects,
  sourceActions,
  syncBadge,
  syncCountsWithheld,
  SHARED_SYNC_COUNTS_WITHHELD,
  SYNC_COUNTS_WITHHELD,
  SYNC_COUNTS_WITHHELD_BADGE,
  syncCounts,
  syncRequestWords,
  unconvertedDetail,
  workerModeWords,
  type KnowledgeSourceSync,
  type SourceCaller,
  type SourceForm,
  type SourceExposure,
  effectiveRetentionLine,
  keptWithoutRetention,
  noRetentionLabel,
  pendingChangeLine,
  pendingWhat,
  foundNothing,
  storeFollowToast,
  seriesRuleToast,
  previewDeletes,
  previewSentences,
  retentionClause,
  retentionDaysProblem,
  retentionSavedToast,
  retentionSentence,
  retentionSummary,
  quietSentence,
  retireRetentionLines,
  takesRetention,
  waitingLine,
  DEPENDENCY_WORDS,
  cadenceRefusal,
  cadenceRefusalLine,
  hoursMinutes,
  transcriptionLines,
  unshareBoundOf,
  unshareFields,
  unshareLine,
  unshareSeconds,
  underWindow,
  type KnowledgeSourceTranscription,
  windowDaysProblem,
  windowLine,
  windowSavedToast,
  windowWords,
} from "./knowledgeSources";
import { listTimeTitle } from "./format";
import { tierLine } from "./environmentTiers";

function sync(over: Partial<KnowledgeSourceSync> = {}): KnowledgeSourceSync {
  return {
    requested_at: "",
    last_synced_at: "",
    status: "",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
    ...over,
  };
}

function idConfig(form: SourceForm) {
  const body = sourceAddBody("o", "code-x", form, true);
  if (!("config" in body)) throw new Error("Expected the ID form to send config");
  return body.config;
}

const FOLDER = "1AbCdEfGhIjKlMnOp";

describe("syncBadge", () => {
  it("names each state with its tone", () => {
    expect(syncBadge(sync())).toMatchObject({ text: "Never synced", tone: "muted" });
    expect(syncBadge(sync({ status: "ok" }))).toMatchObject({ text: "Synced", tone: "ok" });
    expect(syncBadge(sync({ status: "rate_limited" }))).toMatchObject({ tone: "warn" });
    expect(syncBadge(sync({ status: "credential_invalid" }))).toMatchObject({ tone: "danger" });
    expect(syncBadge(sync({ status: "failed", error: "http_403" })).tip).toContain("http_403");
  });

  it("asks a refused crawl to be checked before its key is replaced", () => {
    const tip = syncBadge(sync({ status: "credential_invalid" }), "crawl").tip;
    expect(tip).toContain("Check the source and its delegation");
    expect(tip).toContain("knowledge.source.rotate");
  });

  it("names a revoked token with when its copies are deleted", () => {
    const revoked = sync({
      status: "credential_revoked",
      revoked_since: "2026-12-13T10:00:00+00:00",
      revoked_purge_at: "2026-12-23T10:00:00+00:00",
    });
    const before = Date.parse("2026-12-20T00:00:00Z");
    expect(syncBadge(revoked, undefined, 0, "", { now: before })).toEqual({
      text: "Credential revoked",
      tone: "danger",
      tip: "Slack revoked this source's token on Dec 13, 2026, 10:00 UTC. Rotate it before Dec 23, 2026, 10:00 UTC, or Loom deletes the source's copies then.",
    });
    // Past the deletion time a rotation no longer saves the copies.
    const after = Date.parse("2026-12-23T10:00:00Z");
    expect(syncBadge(revoked, undefined, 0, "", { now: after }).tip).toBe(
      "Slack revoked this source's token on Dec 13, 2026, 10:00 UTC. Loom has been deleting the source's copies since Dec 23, 2026, 10:00 UTC; rotate it to read the source again.",
    );
    // An older server answers the status without the times.
    expect(syncBadge(sync({ status: "credential_revoked" })).tip).toBe(
      "The upstream revoked this source's credential. Loom deletes the source's copies; rotate it to read the source again.",
    );
    // A rolling Drive source answers when its token was first refused and no deletion time.
    const drive = sync({
      status: "credential_revoked",
      revoked_since: "2026-12-13T10:00:00+00:00",
    });
    expect(syncBadge(drive).tip).toBe(
      "The upstream has refused this source's credential since Dec 13, 2026, 10:00 UTC. Loom deletes the source's copies; rotate it to read the source again.",
    );
  });

  it("directs retired Meet sources to Google Drive without suggesting credential rotation", () => {
    expect(syncBadge(sync({ status: "provider_removed" }))).toEqual({
      text: "Meet sync retired",
      tone: "warn",
      tip: "Add a Google Drive source for Meet transcripts and notes. Existing documents stay unless you ask to delete them.",
    });
  });

  it("reads an ok turn cut short as incomplete, one with another note as synced with a note", () => {
    const cut = sync({ status: "ok", error: "pass bound reached", cut_reason: "documents" });
    expect(syncBadge(cut)).toEqual({
      text: "Incomplete",
      tone: "warn",
      tip: "Stopped at the per-pass document limit; continues at the next sync pass.",
    });
    // A turn that left no note is still incomplete when the server names a bound.
    expect(syncBadge(sync({ status: "ok", cut_reason: "reader_bound" })).text).toBe("Incomplete");
    expect(syncBadge(sync({ status: "ok", error: "item 2: http_404" }))).toMatchObject({
      text: "Synced with a note",
      tone: "warn",
    });
    expect(syncBadge(sync({ status: "no_transcript" }))).toMatchObject({ text: "no_transcript", tone: "warn" });
  });

  it("each word has its sentence", () => {
    const line = (cut_reason: string) => cutLine(sync({ status: "ok", cut_reason }));
    expect(line("documents")).toBe("Stopped at the per-pass document limit; continues at the next sync pass.");
    expect(line("time")).toBe("Stopped at the per-pass time limit; continues at the next sync pass.");
    expect(line("rate_limited")).toBe("Stopped by the source's rate limit; continues at the next sync pass.");
    expect(line("reader_bound")).toBe(
      "Stopped at the reader's own limit before the end of the listing; continues at the next sync pass.",
    );
    // A cut absence check waits the source's interval, and the next turn lists it again.
    const unchecked = sync({ status: "ok", cut_reason: "absence_check" });
    expect(cutLine({ ...unchecked, next_due_at: "2026-03-01T12:30:00+00:00" }, "worker")).toBe(
      "Ran out of time before it checked which documents the listing no longer names; lists the source again at Mar 1, 2026, 12:30 UTC.",
    );
    expect(cutLine(unchecked, "worker")).toBe(
      "Ran out of time before it checked which documents the listing no longer names; lists the source again at its worker's next turn.",
    );
    // A word a later server sends is shown as it is.
    expect(line("quota")).toBe("Stopped early (quota); continues at the next sync pass.");
    expect(cutLine(sync({ status: "ok" }))).toBe("");
    expect(cutLine(sync({ status: "ok", cut_reason: "" }))).toBe("");
    // The three continuations: the end of a rate limit's back-off, an assigned source
    // cut any other way, any other source.
    const limited = sync({ status: "failed", cut_reason: "rate_limited", next_due_at: "2026-03-01T12:30:00+00:00" });
    expect(cutLine(limited, "worker")).toBe("Stopped by the source's rate limit; continues at Mar 1, 2026, 12:30 UTC.");
    const partial = sync({ status: "importing", cut_reason: "reader_bound" });
    // A partial listing is due at once, so the server answers the time of the list call:
    // that is no time the turn goes on at.
    expect(cutLine({ ...partial, next_due_at: "2026-03-01T12:30:00+00:00" }, "worker")).toBe(
      "Stopped at the reader's own limit before the end of the listing; continues at its worker's next turn.",
    );
    expect(cutLine(partial, "worker")).toBe(
      "Stopped at the reader's own limit before the end of the listing; continues at its worker's next turn.",
    );
    expect(cutLine(partial, "shared")).toBe(
      "Stopped at the reader's own limit before the end of the listing; continues at the next sync pass.",
    );
  });

  it("reads a turn that sent nothing while the budget store did not answer as waiting, never the code", () => {
    const waiting = sync({ status: "upstream_budget_unavailable", error: "upstream_budget_unavailable" });
    expect(syncBadge(waiting)).toEqual({
      text: "Waiting to sync",
      tone: "warn",
      tip: "Loom could not check the upstream's rate limit, so it sent nothing; the next pass tries again.",
    });
  });

  // Fails when a held turn reads as failed, or the badge names the code instead of the
  // dependency and the next try.
  it("reads a turn a dependency outage held as waiting for that dependency, with its next try", () => {
    const until = "2026-01-01T00:05:00Z";
    const held = sync({
      status: "dependency_hold",
      dependency_hold: { dependency: "embedder", since: "2026-01-01T00:00:00Z", until, backoff_s: 300 },
    });
    expect(syncBadge(held)).toEqual({
      text: "Waiting for the embedding model",
      tone: "warn",
      tip: `Nothing is charged to the items; the next try is at ${listTimeTitle(until)}.`,
    });
    expect(syncBadge(sync({ status: "dependency_hold" }))).toEqual({
      text: "Waiting for a dependency",
      tone: "warn",
      tip: "Nothing is charged to the items; the next try is at the next pass.",
    });
    expect(Object.keys(DEPENDENCY_WORDS)).toEqual(["embedder", "extractor", "store", "upstream"]);
  });

  // Fails when a turned-off upstream reads as a raw code or a plain failure, or loses the
  // admin action the server sent.
  it("reads an upstream whose API is turned off with what an admin does", () => {
    const action = "Ask an admin of the upstream account to turn the API back on.";
    const off = sync({
      status: "upstream_disabled",
      error: "the upstream API is turned off (accessnotconfigured)",
      disabled: { reason: "accessnotconfigured", action, at: "2026-01-01T00:00:00Z" },
    });
    expect(syncBadge(off)).toEqual({ text: "Upstream API turned off", tone: "danger", tip: action });
    expect(syncBadge(sync({ status: "upstream_disabled" }))).toEqual({
      text: "Upstream API turned off",
      tone: "danger",
      tip: "An admin of the upstream account must turn the API back on.",
    });
    expect(TIP_LINE_STATUSES.has("upstream_disabled")).toBe(true);
  });

  // Fails when a source a passing check released reads as never synced.
  it("reads a blank status as a requested sync once the source has synced", () => {
    expect(syncBadge(sync({ last_synced_at: "2026-01-01T00:00:00Z" }))).toMatchObject({
      text: "Sync requested",
      tone: "muted",
    });
    expect(syncBadge(sync())).toMatchObject({ text: "Never synced", tone: "muted" });
  });

  it("words a bare status the way a whole sync block with it reads", () => {
    expect(statusBadge("failed")).toEqual(syncBadge(sync({ status: "failed" })));
    expect(statusBadge("failed")).toEqual(syncBadge({ ...BLANK_SYNC, status: "failed" }));
  });

  it("reads a turn that could not open the credential while the key manager is down as waiting, never the code", () => {
    const waiting = sync({ status: "credential_unavailable", error: "the sealing root is not available" });
    expect(syncBadge(waiting)).toEqual({
      text: "Waiting to sync",
      tone: "warn",
      tip: "The deployment's key manager has not answered, so Loom could not open the source's credential and read nothing; the next pass tries again.",
    });
  });

  it("no text of the error decides the badge", () => {
    for (const error of ["pass bound reached", "listing: incomplete search", "listing: an item listed nothing"]) {
      expect(syncBadge(sync({ status: "ok", error }))).toEqual({
        text: "Synced with a note",
        tone: "warn",
        tip: `The last sync noted: ${error}.`,
      });
    }
  });

  it("says what stopped a turn on the statuses that keep their badge", () => {
    const partial = sync({ status: "importing", cut_reason: "reader_bound" });
    expect(syncBadge(partial, "worker")).toEqual({
      text: "Importing",
      tone: "muted",
      tip: "Stopped at the reader's own limit before the end of the listing; continues at its worker's next turn.",
    });
    expect(syncBadge(sync({ status: "rate_limited", error: "rate_limited" }))).toEqual({
      text: "Rate limited",
      tone: "warn",
      tip: "Stopped by the source's rate limit; continues at the next sync pass.",
    });
    // Any kind's budget pause is the time the next request goes out while it is ahead.
    const paused = sync({ status: "rate_limited", error: "rate_limited", paused_until: "2026-03-01T12:30:00+00:00" });
    expect(syncBadge(paused, "shared", 0, "", { now: Date.parse("2026-03-01T12:00:00Z") }).tip).toBe(
      "Stopped by the source's rate limit; continues at Mar 1, 2026, 12:30 UTC.",
    );
    expect(syncBadge(paused, "shared", 0, "", { now: Date.parse("2026-03-01T13:00:00Z") }).tip).toBe(
      "Stopped by the source's rate limit; continues at the next sync pass.",
    );
    // An older server's answer for a chat source names its back-off in next_due_at alone: a
    // past one is never shown as the time the source goes on.
    const older = sync({ status: "rate_limited", error: "rate_limited", next_due_at: "2026-03-01T12:30:00+00:00" });
    expect(syncBadge(older, "shared", 0, "", { now: Date.parse("2026-03-01T13:00:00Z") }).tip).toBe(
      "Stopped by the source's rate limit; continues at the next sync pass.",
    );
    const limited = sync({
      status: "failed",
      reason: "rate_limited",
      cut_reason: "rate_limited",
      next_due_at: "2026-03-01T12:30:00+00:00",
    });
    // A failed turn says why it failed and when it is retried, whatever cut it carries.
    expect(syncBadge(limited, "worker")).toEqual({
      text: "Sync failed",
      tone: "danger",
      tip: "The source limited how often Loom may ask. Retried by itself, next at Mar 1, 2026, 12:30 UTC.",
    });
    const failed = sync({ status: "failed", reason: "timeout", cut_reason: "reader_bound" });
    expect(syncBadge(failed, "worker").tip).toBe("The source took too long to answer. Retried by itself.");
  });

  // An assigned source's statuses: each says who acts next, and calls an MCP server
  // "the connection".
  it.each([
    ["importing", "", "Importing", "muted", "First import in progress."],
    ["needs_reconnect", "", "Needs reconnecting", "warn", "Reconnect the account where it was connected."],
    ["blocked", "server_off", "Blocked", "warn", "The connection was turned off for this agent."],
    [
      "blocked",
      "mapping_changed",
      "Blocked",
      "warn",
      "The connection's tools changed or are no longer allowed: check the connection's tool policy, then approve the mapping again.",
    ],
    [
      "blocked",
      "api_version_changed",
      "Blocked",
      "warn",
      "The upstream reports another API version than the mapping was reviewed for: mount the profile reviewed for the new version beside this one, qualify it, then assign the source its digest.",
    ],
    ["blocked", "tool_not_allowed", "Blocked", "warn", "This connection is not allowed for this agent."],
    ["blocked", "quota_gone", "Blocked", "warn", "Not synced. Reason: quota_gone."],
    ["revoked", "", "Access withdrawn", "danger", "Access was withdrawn at the provider."],
  ] as const)("shows an assigned source that is %s (%s) as %s", (status, reason, text, tone, tip) => {
    expect(syncBadge(sync({ status, reason }), "worker")).toEqual({ text, tone, tip });
    expect(tip).not.toMatch(/server/i);
  });

  // Fails when a source blocked for its tier reads as a bare reason code, or its tip names
  // neither tier while the entry carries its tier check.
  it("tips a source blocked for its tier with the line that names both tiers", () => {
    const held = sync({ status: "blocked", reason: "tier_mismatch" });
    const check = { state: "mismatch", tier: "staging", deployment_tier: "production" };
    expect(syncBadge(held, "shared", 0, "", { tierCheck: check })).toEqual({
      text: "Blocked",
      tone: "warn",
      tip: tierLine(check),
    });
    expect(tierLine(check)).toMatch(/^Sync stopped: tier staging does not match this production deployment\./);
    expect(syncBadge(held).tip).toBe(BLOCKED_LINE.tier_mismatch);
    expect(
      syncBadge(sync({ status: "blocked", reason: "holds_unreadable" }), "shared", 0, "", { tierCheck: check }).tip,
    ).toBe(BLOCKED_LINE.holds_unreadable);
    expect(BLOCKED_ACTION.get("tier_mismatch")).toBe("tier");
  });

  it("says an assigned source's failure is retried, and when", () => {
    const failed = sync({ status: "failed", reason: "upstream_unavailable", next_due_at: "2026-03-01T12:30:00+00:00" });
    expect(syncBadge(failed, "worker")).toEqual({
      text: "Sync failed",
      tone: "danger",
      tip: "The source did not answer. Retried by itself, next at Mar 1, 2026, 12:30 UTC.",
    });
    expect(syncBadge(sync({ status: "failed", reason: "timeout" }), "worker").tip).toBe(
      "The source took too long to answer. Retried by itself.",
    );
  });

  // Fails when a failed turn's row says only that it is retried, when a reason reads as
  // another's sentence, or when a reason of a later server (or one that names an object
  // member) is dropped or worded as a known one.
  it("each failed reason has its sentence, and an unknown one is shown as sent", () => {
    const sentences = [
      ["rate_limited", "The source limited how often Loom may ask."],
      ["upstream_unavailable", "The source did not answer."],
      ["timeout", "The source took too long to answer."],
      ["protocol", "The source answered in a form Loom could not read."],
      ["internal", "Loom failed while it synced."],
      ["quota_gone", "The sync failed (quota_gone)."],
      ["toString", "The sync failed (toString)."],
    ] as const;
    for (const [reason, sentence] of sentences) {
      const failed = sync({ status: "failed", reason });
      expect(syncBadge(failed, "worker")).toEqual({
        text: "Sync failed",
        tone: "danger",
        tip: `${sentence} Retried by itself.`,
      });
      expect(syncBadge({ ...failed, next_due_at: "2026-03-01T12:30:00+00:00" }, "worker").tip).toBe(
        `${sentence} Retried by itself, next at Mar 1, 2026, 12:30 UTC.`,
      );
    }
    // A failed turn of any other kind of source carries no reason and keeps its tip.
    expect(syncBadge(sync({ status: "failed" })).tip).toBe("The last sync failed.");
  });

  it("keeps a source at one of Loom's limits synced, and counts what was not imported", () => {
    const capped = sync({ status: "ok", unconverted: 3, unconverted_reasons: { over_cap: 2, over_budget: 1 } });
    expect(notImported(capped, 2000)).toEqual([
      "2 documents not imported: the source is at its limit of 2000.",
      "1 document not imported: the model gateway refused its embedding call for this namespace.",
    ]);
    expect(syncBadge(capped, "worker", 2000)).toEqual({
      text: "Synced with a note",
      tone: "warn",
      tip: "2 documents not imported: the source is at its limit of 2000. 1 document not imported: the model gateway refused its embedding call for this namespace.",
    });
    expect(notImported(sync({ status: "ok", unconverted_reasons: { too_large: 4 } }), 2000)).toEqual([]);
  });

  // Fails when the line names a budget as the cause of a refusal of the model gateway,
  // which also refuses an identity it does not allow, or counts one document in the plural.
  it("documents the model gateway refused are counted in the singular and the plural", () => {
    const refused = (over_budget: number) => notImported(sync({ status: "ok", unconverted_reasons: { over_budget } }));
    expect(refused(1)).toEqual([
      "1 document not imported: the model gateway refused its embedding call for this namespace.",
    ]);
    expect(refused(7)).toEqual([
      "7 documents not imported: the model gateway refused their embedding call for this namespace.",
    ]);
  });

  it("words a revocation purge while it runs, once it ended, and the holds that defer copies", () => {
    const times = { learned_at: "2026-04-01T09:00:00+00:00", due_by: "2026-04-01T10:00:00+00:00" };
    expect(revocationLine({ revocation: { ...times, state: "pending" } })).toBe(
      "Purging after revocation, due Apr 1, 2026, 10:00 UTC",
    );
    const done = { ...times, state: "done" as const, done_at: "2026-04-01T09:40:00+00:00", removed: 12, purged: 12 };
    expect(revocationLine({ revocation: done })).toBe("Purged Apr 1, 2026, 09:40 UTC");
    expect(revocationLine({ revocation: { ...done, deferred: 1, hold_ids: ["H-3"] } })).toBe(
      "Purged Apr 1, 2026, 09:40 UTC; 1 copy deferred by hold H-3",
    );
    // An answer that counts the deferred copies and names no hold.
    expect(revocationLine({ revocation: { ...done, deferred: 2, hold_ids: null } })).toBe(
      "Purged Apr 1, 2026, 09:40 UTC; 2 copies deferred by legal holds",
    );
    // A signed-in caller is answered no count and no hold: the line says so.
    const withheld = { ...times, state: "done" as const, done_at: done.done_at, hold_ids: null };
    expect(revocationLine({ revocation: withheld })).toBe("Purged Apr 1, 2026, 09:40 UTC; counts withheld");
    // A source that was not rolling, a cancelled purge, none started, an older server: nothing.
    expect(revocationLine({ revocation: { ...times, state: "not_rolling" } })).toBe("");
    expect(revocationLine({ revocation: { ...times, state: "cancelled" } })).toBe("");
    expect(revocationLine({ revocation: null })).toBe("");
    expect(revocationLine({})).toBe("");
  });

  it("names each source no longer listed whose copies a revocation purges", () => {
    const revocation = {
      state: "pending" as const,
      learned_at: "2026-04-01T09:00:00+00:00",
      due_by: "2026-04-01T10:00:00+00:00",
    };
    expect(revokedSourceLines([{ name: "drive-notes", revocation }])).toEqual([
      "drive-notes: Purging after revocation, due Apr 1, 2026, 10:00 UTC",
    ]);
    // An entry with nothing to say, none, and an older server's answer: no line.
    expect(revokedSourceLines([{ name: "old", revocation: { ...revocation, state: "not_rolling" } }])).toEqual([]);
    expect(revokedSourceLines([])).toEqual([]);
    expect(revokedSourceLines(undefined)).toEqual([]);
  });

  it("says an assigned source's copies were removed until a turn ends after it", () => {
    const created = "2026-03-01 09:00:00";
    const gone = sync({
      status: "needs_reconnect",
      last_synced_at: "2026-03-02T09:00:00+00:00",
      verified_at: "2026-03-02T09:00:00+00:00",
      copies_expired_at: "2026-03-09T09:20:00+00:00",
    });
    expect(copiesExpired(gone, created)).toBe(
      "Copies removed: the connection was not checked for 7 days. They are imported again at the next sync.",
    );
    // Never verified: counted from the source's creation. A short bound reads in hours.
    expect(copiesExpired({ ...gone, verified_at: "", last_synced_at: "" }, created)).toContain("for 8 days.");
    expect(copiesExpired({ ...gone, copies_expired_at: "2026-03-02T10:05:00+00:00" }, created)).toContain(
      "for 1 hour.",
    );
    // A turn that ended after the removal imported again; a source never expired says nothing.
    expect(copiesExpired({ ...gone, last_synced_at: "2026-03-09T09:40:00+00:00" }, created)).toBe("");
    expect(copiesExpired(sync({ status: "ok", verified_at: "2026-03-02T09:00:00+00:00" }), created)).toBe("");
  });

  // A source verified on March 2 under a 36-hour withhold bound and a seven-day age bound,
  // read on March 4: withheld since the evening of March 3, deleted on March 9.
  const CREATED = "2026-03-01 09:00:00";
  const NOW = Date.parse("2026-03-04T12:00:00Z");
  const WITHHELD = sync({
    status: "ok",
    verified_at: "2026-03-02T09:00:00+00:00",
    copies_withheld_at: "2026-03-03T21:00:00+00:00",
    copies_delete_at: "2026-03-09T09:00:00+00:00",
    copies_withheld: 42,
  });

  // Fails when the row of a withheld source does not say how many copies, since when and
  // until when, or counts a source nobody ever verified from anything but its creation.
  it("a withheld source's line gives the count, the last verified time and the deletion date", () => {
    expect(copiesWithheld(WITHHELD, CREATED, NOW)).toBe(
      "42 copies withheld: not verified since Mar 2, 2026, 09:00 UTC. Deleted on Mar 9, 2026, 09:00 UTC unless the worker verifies them.",
    );
    expect(copiesWithheld({ ...WITHHELD, verified_at: "" }, CREATED, NOW)).toContain(
      "not verified since Mar 1, 2026, 09:00 UTC.",
    );
  });

  it("one copy is singular and an absent count names none", () => {
    expect(copiesWithheld({ ...WITHHELD, copies_withheld: 1 }, CREATED, NOW)).toMatch(/^1 copy withheld: /);
    for (const copies_withheld of [null, undefined])
      expect(copiesWithheld({ ...WITHHELD, copies_withheld }, CREATED, NOW)).toMatch(
        /^Copies withheld: not verified since Mar 2, 2026, 09:00 UTC\. Deleted on /,
      );
  });

  // Fails when a row says copies are withheld of a source that holds none, that is still
  // served, whose copies are already deleted, or whose server sent no times.
  it("a count of zero and a passed deletion time give no line", () => {
    expect(copiesWithheld({ ...WITHHELD, copies_withheld: 0 }, CREATED, NOW)).toBe("");
    const at = (time: string) => copiesWithheld(WITHHELD, CREATED, Date.parse(time));
    // Exactly at the withhold time the copies are still served; exactly at the deletion
    // time they are still withheld.
    expect(at("2026-03-03T21:00:00Z")).toBe("");
    expect(at("2026-03-03T21:00:01Z")).not.toBe("");
    expect(at("2026-03-09T09:00:00Z")).not.toBe("");
    expect(at("2026-03-09T09:00:01Z")).toBe("");
    expect(copiesWithheld(sync({ status: "ok", copies_withheld: 3 }), CREATED, NOW)).toBe("");
    expect(copiesWithheld({ ...WITHHELD, copies_delete_at: "soon" }, CREATED, NOW)).toBe("");
  });

  // Fails when a source whose last turn ended ok reads "Synced" while its copies are
  // withheld, or when a status that names its own remedy loses its badge to the withheld one.
  it("the badge reads Copies withheld only over a status that asks for nobody", () => {
    const line = copiesWithheld(WITHHELD, CREATED, NOW);
    for (const status of ["ok", "importing", ""])
      expect(syncBadge({ ...WITHHELD, status }, "worker", 0, line)).toEqual({
        text: "Copies withheld",
        tone: "warn",
        tip: line,
      });
    const kept = ["needs_reconnect", "blocked", "revoked", "failed"].map(
      (status) => syncBadge({ ...WITHHELD, status }, "worker", 0, line).text,
    );
    expect(kept).toEqual(["Needs reconnecting", "Blocked", "Access withdrawn", "Sync failed"]);
    expect(syncBadge(WITHHELD, "worker", 0, "").text).toBe("Synced");
  });

  it("the toggle's words count the sources with withheld copies", () => {
    const counts = { expired_sources_week: 0, silent_sources: 0 };
    expect(withheldSourcesWords({ ...counts, withheld_sources: 1 })).toBe("1 source has withheld copies");
    expect(withheldSourcesWords({ ...counts, withheld_sources: 3 })).toBe("3 sources have withheld copies");
    for (const none of [{ ...counts, withheld_sources: 0 }, counts, null, undefined])
      expect(withheldSourcesWords(none)).toBe("");
  });
});

describe("a held retirement", () => {
  const KEPT =
    "Loom kept them, because a listing that drops this many at once is not trusted. They stay searchable until a full sync lists them again or someone accepts the loss.";
  const HELD = sync({ status: "ok", absent_held: 12, copies: 40, last_full_at: "2026-03-01T12:30:00+00:00" });

  // Fails when a held source's line leaves out how many copies are held, of how many,
  // that they stay searchable, or what releases them.
  it("a held retirement's line counts the held of the copies", () => {
    expect(absentHeldLine(HELD)).toBe(`12 of 40 documents are no longer listed at the source. ${KEPT}`);
  });

  // Fails when a line without the source's size reads "12 of 0" or "12 of undefined".
  it("without copies it names the held alone", () => {
    for (const copies of [0, undefined])
      expect(absentHeldLine({ ...HELD, copies })).toBe(`12 documents are no longer listed at the source. ${KEPT}`);
  });

  it("one held document is singular", () => {
    const kept =
      "Loom kept it, because a listing that drops this many at once is not trusted. It stays searchable until a full sync lists it again or someone accepts the loss.";
    expect(absentHeldLine({ ...HELD, absent_held: 1 })).toBe(
      `1 of 40 documents is no longer listed at the source. ${kept}`,
    );
    expect(absentHeldLine({ ...HELD, absent_held: 1, copies: 0 })).toBe(
      `1 document is no longer listed at the source. ${kept}`,
    );
  });

  // Fails when a held partition is not named with its own counts, when the pooled documents
  // read as a partition with an empty name, or when a line stays once nothing is held.
  it("each held partition has a line of its own counts", () => {
    const parts = {
      ...HELD,
      held_partitions: [
        { partition: "", absent: 10, copies: 30 },
        { partition: "eu-west", absent: 50, copies: 50 },
      ],
    };
    expect(heldPartitionLines(parts)).toEqual([
      "Held: documents of small or no partitions (10 of 30 documents absent)",
      "Held: partition eu-west (50 of 50 documents absent)",
    ]);
    expect(heldPartitionLines({ ...parts, absent_held: 0 })).toEqual([]);
    expect(heldPartitionLines(HELD)).toEqual([]);
  });

  // Fails when a source that holds nothing, or one a server a release behind lists, says
  // a retirement is held.
  it("nothing held gives no line", () => {
    expect(absentHeldLine({ ...HELD, absent_held: 0 })).toBe("");
    expect(absentHeldLine(sync({ status: "ok", copies: 40 }))).toBe("");
    expect(absentHeldLine({ ...HELD, absent_held: -1 })).toBe("");
  });

  // Fails when a held source whose turn ended ok reads "Synced", or when the held badge
  // hides a state that names its own remedy.
  it("a held retirement takes the place of Synced and of no other badge", () => {
    const line = absentHeldLine(HELD);
    expect(syncBadge(HELD, "worker")).toEqual({ text: "Retirement held", tone: "warn", tip: line });
    expect(syncBadge({ ...HELD, status: "failed", reason: "timeout" }, "worker").text).toBe("Sync failed");
    const capped = { ...HELD, unconverted_reasons: { over_cap: 2 } };
    expect(syncBadge(capped, "worker", 2000).text).toBe("Synced with a note");
    expect(syncBadge({ ...HELD, error: "item 2: http_404" }, "worker").text).toBe("Synced with a note");
    expect(syncBadge({ ...HELD, cut_reason: "documents" }, "worker").text).toBe("Incomplete");
    expect(syncBadge(HELD, "worker", 0, "42 copies withheld").text).toBe("Copies withheld");
    expect(syncBadge({ ...HELD, status: "importing" }, "worker").text).toBe("Importing");
    // A source that holds nothing keeps its badge.
    expect(syncBadge({ ...HELD, absent_held: 0 }, "worker").text).toBe("Synced");
  });

  // Fails when an assigned source whose sync counts the server withheld reads "Synced":
  // its 0 held is no count, and a retirement may be held.
  it("withheld counts take the place of Synced", () => {
    const zeros = { ...HELD, absent_held: 0, copies: 0 };
    expect(syncBadge(zeros, "worker", 0, "", { countsWithheld: true })).toEqual({
      text: SYNC_COUNTS_WITHHELD_BADGE,
      tone: "muted",
      tip: SYNC_COUNTS_WITHHELD,
    });
    expect(
      syncBadge({ ...zeros, status: "failed", reason: "timeout" }, "worker", 0, "", { countsWithheld: true }).text,
    ).toBe("Sync failed");
    const entry = { kind: "mcp", worker_subject: "sa:fleet:scout", managed_by: "sa:host-control", access: "namespace" };
    expect(syncCountsWithheld({ ...entry, counts_withheld: true })).toBe(true);
    // Counted, a mirrored assignment's, a native source's and an older server's entry.
    expect(syncCountsWithheld({ ...entry, counts_withheld: false })).toBe(false);
    expect(syncCountsWithheld({ ...entry, access: "mirrored", counts_withheld: true })).toBe(false);
    expect(syncCountsWithheld({ ...entry, kind: "slack", counts_withheld: true })).toBe(false);
    expect(syncCountsWithheld(entry)).toBe(false);
  });

  // Fails when a shared source's withheld turn reads as counted, as "Synced", or with a tip
  // about retirements it cannot hold, or a mirrored source's counts read as withheld.
  it("a shared source's withheld turn is withheld too, with its own tip", () => {
    const shared = {
      kind: "slack",
      worker_subject: "",
      managed_by: "",
      credential_mode: "shared",
      access: "namespace",
    };
    expect(syncCountsWithheld({ ...shared, counts_withheld: true })).toBe(true);
    // Counted, a mirrored source's and an older server's entry.
    expect(syncCountsWithheld({ ...shared, counts_withheld: false })).toBe(false);
    expect(syncCountsWithheld({ ...shared, access: "mirrored", counts_withheld: true })).toBe(false);
    expect(syncCountsWithheld(shared)).toBe(false);
    const zeros = { ...HELD, absent_held: 0, copies: 0 };
    expect(syncBadge(zeros, "shared", 0, "", { countsWithheld: true })).toEqual({
      text: SYNC_COUNTS_WITHHELD_BADGE,
      tone: "muted",
      tip: SHARED_SYNC_COUNTS_WITHHELD,
    });
    expect(SHARED_SYNC_COUNTS_WITHHELD).not.toContain("retirement");
  });

  // Fails when the Sources toggle counts an entry whose row draws no held line (a source
  // worker's registration, a shared source), or misses one that does.
  it("the toggle's words count the sources that hold a retirement", () => {
    const assigned = { kind: "mcp", worker_subject: "sa:fleet:scout", managed_by: "sa:host-control", sync: HELD };
    const registration = { ...assigned, worker_subject: "", managed_by: "" };
    const shared = { ...assigned, kind: "gdrive" };
    const settled = { ...assigned, sync: { ...HELD, absent_held: 0 } };
    const older = { ...assigned, sync: sync({ status: "ok" }) };
    expect(absentHeldSourcesWords([])).toBe("");
    expect(absentHeldSourcesWords([settled, older, registration, shared])).toBe("");
    expect(absentHeldSourcesWords([assigned, settled, registration, shared])).toBe("1 holds a retirement");
    expect(absentHeldSourcesWords([assigned, older, assigned])).toBe("2 hold a retirement");
  });

  // Fails when the confirm counts one document in the plural, or reads "of its 0 documents"
  // for a server that sent no size.
  it("the dialog counts one document, and names the held alone without copies", () => {
    const does =
      "Accepting requests a full sync that retires every copy the source no longer lists. Retired copies leave search. If the source lists a document again, a later sync imports it again.";
    expect(acceptAbsentTitle(HELD)).toBe("Accept the loss of 12 documents?");
    expect(acceptAbsentTitle({ absent_held: 1 })).toBe("Accept the loss of 1 document?");
    expect(acceptAbsentDescription("notes", { absent_held: 12 })).toBe(
      `The last full listing of notes no longer names 12 documents. ${does}`,
    );
    expect(acceptAbsentDescription("notes", { absent_held: 1, copies: 0 })).toBe(
      `The last full listing of notes no longer names 1 document. ${does}`,
    );
  });

  // Fails when the confirm of a source whose counts were withheld names the 0 it was sent.
  it("the dialog names no count the server withheld", () => {
    const zeros = { absent_held: 0, copies: 0 };
    expect(acceptAbsentTitle(zeros, true)).toBe("Accept the loss of the documents the source no longer lists?");
    const said = acceptAbsentDescription("notes", zeros, true);
    expect(said).toContain("Your labels may hide a document of this namespace, or could not be read");
    expect(said).toContain("past the share guard, whether or not a retirement is held now");
    expect(said).not.toMatch(/\b0\b/);
  });
});

describe("a source's containers", () => {
  // Fails when a Linear project, which its turn knows by id alone, reads as a bare id, or
  // when a channel's or a repository's name gains a prefix.
  it("a Linear project is named by its id, a channel and a repository by their names", () => {
    expect(containerLabel("linear", "0b6d7a52")).toBe("project 0b6d7a52");
    expect(containerLabel("slack", "design")).toBe("design");
    expect(containerLabel("github", "acme/api")).toBe("acme/api");
  });

  // Fails when a row names no container, or when a server a release behind, which sends
  // no `lagging_container`, gets a "behind" line.
  it("the row names the container behind longest, and nothing when none is", () => {
    expect(laggingLine({ kind: "slack", sync: { lagging_container: "design" } })).toBe("Behind: design");
    expect(laggingLine({ kind: "linear", sync: { lagging_container: "0b6d7a52" } })).toBe("Behind: project 0b6d7a52");
    expect(laggingLine({ kind: "github", sync: { lagging_container: "acme/api" } })).toBe("Behind: acme/api");
    expect(laggingLine({ kind: "slack", sync: { lagging_container: "" } })).toBe("");
    expect(laggingLine({ kind: "slack", sync: {} })).toBe("");
  });

  // Fails when the ids shown read as all the container's given-up documents.
  it("a container's given-up documents list five ids and say there are more", () => {
    const ids = ["a", "b", "c", "d", "e"];
    expect(containerLine({ failing_items: 7, failing_item_ids: ids })).toBe("7 given up: a, b, c, d, e, …");
    expect(containerLine({ failing_items: 2, failing_item_ids: ["a", "b"] })).toBe("2 given up: a, b");
    expect(containerLine({ failing_items: 0, failing_item_ids: [] })).toBe("");
  });

  it("a table that lists every container says nothing of the rest", () => {
    expect(containersShownLine(50, 73)).toBe("Showing 50 of 73 containers; failing and behind first");
    expect(containersShownLine(3, 3)).toBe("");
  });
});

describe("revalidatedLine", () => {
  const started = new Date(Date.now() - 3 * 86_400_000).toISOString();
  const pass = {
    rotation_started_at: started,
    previous_rotation_ended_at: "",
    last_pass: "complete",
    last_checked: 40,
    last_retired: 2,
    last_moved: 1,
    last_held: 0,
  };

  it("says what the last pass read again and retired, and when its rotation started", () => {
    expect(revalidatedLine(pass)).toBe("Rechecked 40 copies: 2 retired, 1 moved (rotation started 3d ago)");
    expect(
      revalidatedLine({ ...pass, rotation_started_at: "", previous_rotation_ended_at: started, last_checked: 1 }),
    ).toBe("Rechecked 1 copy: 2 retired, 1 moved (last rotation ended 3d ago)");
  });

  // Fails when a copy whose retirement waits on the legal holds, still live, reads as retired,
  // or as kept by a hold when the holds could only not be read.
  it("counts the copies waiting on the legal holds apart from the retired ones", () => {
    expect(revalidatedLine({ ...pass, last_retired: 1, last_held: 1 })).toBe(
      "Rechecked 40 copies: 1 retired, 1 moved, 1 deferred until legal holds allow retirement (rotation started 3d ago)",
    );
    const held = { ...pass, last_pass: "partial", last_retired: 0, last_moved: 0, last_held: 1 };
    expect(revalidatedLine(held)).toMatch(
      /0 moved, 1 deferred until legal holds allow retirement \(.*\); last pass partial$/,
    );
  });

  // Fails when a partial pass, which applies no removal or move it was not through with,
  // reads as one that found nothing gone.
  it("says a partial pass retired nothing when it did not", () => {
    expect(revalidatedLine({ ...pass, last_pass: "partial", last_retired: 0, last_moved: 0 })).toBe(
      "Rechecked 40 copies: 0 retired, 0 moved (rotation started 3d ago); last pass partial: nothing retired",
    );
    expect(revalidatedLine({ ...pass, last_pass: "partial" })).toMatch(/1 moved \(.*\); last pass partial$/);
  });

  // Fails when a failed pass that retired copies on its earlier pages reads as one that
  // retired nothing.
  it("says a failed pass is tried again, with what it retired first, and nothing before a first pass", () => {
    expect(revalidatedLine({ ...pass, last_pass: "error", last_retired: 0, last_moved: 0 })).toBe(
      "The last recheck failed; the next sync pass tries again (rotation started 3d ago)",
    );
    expect(revalidatedLine({ ...pass, last_pass: "error" })).toBe(
      "The last recheck failed after 2 retired, 1 moved; the next sync pass tries again (rotation started 3d ago)",
    );
    expect(revalidatedLine({ ...pass, last_pass: "" })).toBe("");
    expect(revalidatedLine(null)).toBe("");
    expect(revalidatedLine(undefined)).toBe("");
  });
});

describe("syncCounts", () => {
  it("says nothing before a first turn, then only the counts that are not zero past the first two", () => {
    expect(syncCounts(sync())).toBe("");
    expect(syncCounts(sync({ status: "ok", documents_seen: 1 }))).toBe("1 document listed · 0 written");
    expect(
      syncCounts(sync({ status: "ok", documents_seen: 40, changed: 3, removed: 1, unconverted: 2, skipped: 1 })),
    ).toBe("40 documents listed · 3 written · 1 retired · 2 not converted · 1 skipped");
    expect(syncCounts(sync({ status: "ok", documents_seen: 4, pending_transcription: 2 }))).toBe(
      "4 documents listed · 0 written · 2 waiting for transcription",
    );
  });

  it("explains the unconverted reasons, most first, keeping unknown ones as written", () => {
    expect(unconvertedDetail({ too_large: 1, no_extractor: 2, http_404: 1 })).toBe(
      "no extractor or transcriber for this file type: 2; http_404: 1; over the size limit: 1",
    );
  });

  it("the counts name the files a suite holds", () => {
    const turn = { status: "ok", documents_seen: 40, changed: 3, unconverted: 2 };
    expect(syncCounts(sync({ ...turn, checks_held_total: 2 }))).toBe(
      "40 documents listed · 3 written · 2 not converted · 2 held by a suite",
    );
    // None held, and a server that sends no such field: the counts as they were.
    const plain = "40 documents listed · 3 written · 2 not converted";
    expect(syncCounts(sync({ ...turn, checks_held: [], checks_held_total: 0 }))).toBe(plain);
    expect(syncCounts(sync(turn))).toBe(plain);
  });

  it("the counts name the secrets a turn masked or held and the documents it refused", () => {
    const turn = { status: "ok", documents_seen: 4, changed: 3 };
    expect(syncCounts(sync({ ...turn, secrets_masked: 2, secrets_held: 1, documents_refused: 1 }))).toBe(
      "4 documents listed · 3 written · 2 secrets masked · 1 secret held · 1 refused for a secret",
    );
    expect(syncCounts(sync({ ...turn, secrets_masked: 0 }))).toBe("4 documents listed · 3 written");
  });

  it("a suite's refusal has words in the not-converted detail", () => {
    expect(unconvertedDetail({ "write_refused:CHECKS_REQUIRED": 2, "write_refused:LOCKED": 1 })).toBe(
      "held by a required suite: 2; write_refused:LOCKED: 1",
    );
  });

  it("a field profile's refusal has words in the not-converted detail", () => {
    expect(unconvertedDetail({ profile_refused: 2, too_large: 1 })).toBe(
      "refused by the field profile: 2; over the size limit: 1",
    );
  });

  // Fails when a reason a turn over bucket objects records is shown as its code, or when
  // the failed objects or the object counts are not the ones the turn reported.
  it("words a manifest's object reasons and counts its objects", () => {
    for (const reason of [...OBJECT_REASONS, "extraction_failed"])
      expect(unconvertedDetail({ [reason]: 1 })).not.toContain(reason);
    expect(unconvertedDetail({ object_outside: 1, object_refused: 2 })).toBe(
      "object refused by its bucket: 2; object outside the profile's buckets: 1",
    );
    expect(
      failedObjects({ object_missing: 1, object_mismatch: 2, object_refused: 1, object_outside: 1, too_large: 4 }),
    ).toBe(5);
    expect(failedObjects({ too_large: 1 })).toBe(0);
    expect(failedObjects(undefined)).toBe(0);
    expect(objectCounts({ objects_audio: 3, objects_video: 1, objects_document: 12 })).toBe(
      "Objects: 3 audio, 1 video, 12 documents",
    );
    expect(objectCounts({ objects_audio: 0, objects_video: 0, objects_document: 1 })).toBe("Objects: 1 document");
    expect(objectCounts({ objects_audio: 0, objects_video: 0, objects_document: 0 })).toBe("");
    expect(objectCounts({})).toBe("");
  });
});

describe("the add form", () => {
  it("takes folder ids or links, one per line or comma-separated, without duplicates", () => {
    expect(folderIds(`${FOLDER}\nhttps://example.com/drive/folders/${FOLDER}?usp=sharing, 2ZyXwVuTsRqPoNm`)).toEqual([
      FOLDER,
      "2ZyXwVuTsRqPoNm",
    ]);
  });

  it("lists every problem until the form can be checked", () => {
    expect(sourceFormProblems(emptySourceForm())).toHaveLength(3);
    const ok = { ...emptySourceForm(), name: " Design-Docs ", folders: FOLDER, credential: "{}" };
    expect(sourceFormProblems(ok)).toEqual([]);
    expect(sourceFormProblems({ ...ok, folders: "short" })).toEqual(["Not a folder id: short."]);
    expect(sourceFormProblems({ ...ok, fileTypes: " , " })).toEqual(["Name at least one file type."]);
    expect(sourceFormProblems({ ...ok, fileTypes: "*.pdf, *.zip" })).toEqual([
      "Loom can't read .zip files from Drive.",
    ]);
    expect(sourceFormProblems({ ...ok, inputMode: "links", links: "https://example.com/f", fileTypes: "*" })).toEqual([
      "* is not a file type: name each file type, such as *.pdf, not a file name, a path or a wildcard.",
    ]);
  });

  // Fails when a dialog that names a source takes a name the server refuses, or refuses one
  // the server takes once it is trimmed and lower-cased.
  it("a source's name follows the server's rule as it is sent", () => {
    const rule = "Name: 2-32 lower-case letters, digits, - or _, starting with a letter.";
    for (const name of ["wiki", " Design-Docs ", "a1", `a${"b".repeat(31)}`, "tide_tables"])
      expect(sourceNameProblem(name)).toBe("");
    for (const name of ["", "a", "1wiki", "-wiki", "tide tables", "wiki.docs", `a${"b".repeat(32)}`])
      expect(sourceNameProblem(name)).toBe(rule);
    expect(sourceFormProblems(emptySourceForm())).toContain(rule);
  });

  it("sends the normalised name and the config, and fingerprints what the check read", () => {
    const f = { ...emptySourceForm(), name: " Design-Docs ", folders: FOLDER, credential: " {} " };
    expect(sourceAddBody("o", "code-x", f, true)).toEqual({
      org: "o",
      namespace: "code-x",
      name: "design-docs",
      kind: "gdrive",
      config: { folder_ids: [FOLDER], include: ["docs", "slides", "pdf", "pptx"] },
      credential: "{}",
      dry_run: true,
    });
    expect(sourceFormFingerprint(f)).toBe(sourceFormFingerprint({ ...f, name: "design-docs" }));
    expect(sourceFormFingerprint(f)).not.toBe(sourceFormFingerprint({ ...f, credential: "{ }" }));
  });

  it("counts a probe, a lower bound when there are more", () => {
    expect(probeCount({ documents: 1, more: false, sample: [] })).toBe("1 document");
    expect(probeCount({ documents: 1000, more: true, sample: [] })).toBe("1000+ documents");
  });

  // Fails when a source read by scope is worded as what one person's month lists, or an
  // id list loses its count.
  it("words what a probe reaches: a count, or the people read and one person's month", () => {
    const probe = { documents: 4, more: false, sample: [] };
    expect(probeReach(probe, "Reachable: it")).toEqual(["Reachable: it lists 4 documents."]);
    expect(probeReach({ ...probe, users: null }, "Reachable: it")).toEqual(["Reachable: it lists 4 documents."]);
    expect(probeReach({ ...probe, users: 3 }, "Reachable: it")).toEqual([
      "Reachable: it reads the meetings of 3 people.",
      "In the newest month of the first of them: 4 documents.",
    ]);
    expect(probeReach({ ...probe, users: 1 }, "Reachable: it")[0]).toBe(
      "Reachable: it reads the meetings of 1 person.",
    );
  });
});

const PROJECT = "0f8b2c4e-1a2b-4c3d-8e9f-0123456789ab";
const PAGE = "1a2b3c4d5e6f708192a3b4c5d6e7f809";
const DATABASE = "abcdefabcdefabcdefabcdefabcdef01";

describe("the add form's other kinds", () => {
  const named = { ...emptySourceForm(), name: "notes", credential: "k" };

  it("sends a project tracker's project ids, lower-cased", () => {
    const f = { ...named, kind: "linear" as const, projects: `${PROJECT.toUpperCase()}\n${PROJECT}` };
    expect(sourceFormProblems(f)).toEqual([]);
    expect(sourceAddBody("o", "code-x", f, true)).toEqual({
      org: "o",
      namespace: "code-x",
      name: "notes",
      kind: "linear",
      config: { project_ids: [PROJECT] },
      credential: "k",
      dry_run: true,
    });
    // A project id is lower-cased; anything else, such as a pasted link, is named as typed.
    const link = "https://tracker.example/Team/project/Roadmap-3f2a";
    expect(projectIds(`${PROJECT.toUpperCase()} ${link}`)).toEqual([PROJECT, link]);
    expect(sourceFormProblems({ ...f, projects: link })).toEqual([`Not a project id (a UUID): ${link}.`]);
    expect(sourceFormProblems({ ...f, projects: "" })).toEqual(["Add at least one project."]);
    expect(sourceFormProblems({ ...f, projects: "my-project" })).toEqual(["Not a project id (a UUID): my-project."]);
    expect(sourceFormProblems({ ...f, credential: "" })).toEqual(["Paste the read-only API key."]);
  });

  it("sends a page store's page and database ids, from ids with or without dashes or from links", () => {
    const dashed = `${PAGE.slice(0, 8)}-${PAGE.slice(8, 12)}-${PAGE.slice(12, 16)}-${PAGE.slice(16, 20)}-${PAGE.slice(20)}`;
    expect(pageIds(`${dashed}, https://www.notion.so/team/Design-Notes-${PAGE}`)).toEqual([PAGE]);
    // A link with no title, and one to a block on the page.
    expect(pageIds(`https://www.notion.so/${PAGE}?pvs=4`)).toEqual([PAGE]);
    expect(pageIds(`https://www.notion.so/team/Design-Notes-${PAGE}#${DATABASE}`)).toEqual([PAGE]);
    // A database link's view id (`?v=`) is not the database's id; under Databases it
    // gives the database, under Pages it is named as a database link.
    const dbLink = `https://www.notion.so/team/${DATABASE}?v=${PAGE}`;
    expect(databaseIds(dbLink)).toEqual([DATABASE]);
    expect(pageIds(dbLink)).toEqual([dbLink]);
    expect(sourceFormProblems({ ...named, kind: "notion", pages: dbLink })).toEqual([
      `Paste a database link under Databases: ${dbLink}.`,
    ]);
    // A peek link opens a page of the database: the page is its `p=`.
    const VIEW = "0123456789abcdef0123456789abcdef";
    const peekLink = `https://www.notion.so/team/${DATABASE}?v=${VIEW}&p=${PAGE}&pm=s`;
    expect(pageIds(peekLink)).toEqual([PAGE]);
    // A row's peek link on its parent page (a `p=`, no `v=`) is a page: under Pages it
    // gives the row, under Databases it is named, never read as the parent page.
    const rowLink = `https://www.notion.so/team/Parent-${DATABASE}?p=${PAGE}&pm=s`;
    expect(pageIds(rowLink)).toEqual([PAGE]);
    expect(databaseIds(rowLink)).toEqual([rowLink]);
    expect(sourceFormProblems({ ...named, kind: "notion", databases: rowLink })).toEqual([
      `Paste a page link under Pages: ${rowLink}.`,
    ]);
    // A mistyped page in a peek link is named, never read as the database.
    const badPeek = `https://www.notion.so/team/${DATABASE}?v=${VIEW}&p=${PAGE}0&pm=s`;
    expect(pageIds(badPeek)).toEqual([badPeek]);
    // In the databases field the same link is its database.
    expect(databaseIds(peekLink)).toEqual([DATABASE]);
    expect(idConfig({ ...emptySourceForm(), kind: "notion", databases: peekLink })).toEqual({
      page_ids: [],
      database_ids: [DATABASE],
    });
    // Kept as typed, so the problem names it: an id one digit long is not cut to 32.
    expect(pageIds(`${PAGE}0`)).toEqual([`${PAGE}0`]);
    // A link whose id is mistyped one digit long is not cut to another id.
    expect(pageIds(`https://www.notion.so/team/Home-${PAGE}0`)).toEqual([`https://www.notion.so/team/Home-${PAGE}0`]);
    expect(pageIds(`https://www.notion.so/team/${PAGE}0`)).toEqual([`https://www.notion.so/team/${PAGE}0`]);
    // A link of another host names no page, however its path ends.
    const elsewhere = `https://pages.example/team/Home-${PAGE}`;
    expect(pageIds(elsewhere)).toEqual([elsewhere]);
    expect(databaseIds(elsewhere)).toEqual([elsewhere]);
    expect(sourceFormProblems({ ...named, kind: "notion", pages: elsewhere })).toEqual([
      `Not an id (32 hex digits): ${elsewhere}.`,
    ]);
    expect(pageIds(`https://acme.notion.site/Home-${PAGE}`)).toEqual([PAGE]);
    const f = { ...named, kind: "notion" as const, pages: PAGE, databases: DATABASE.toUpperCase() };
    expect(sourceFormProblems(f)).toEqual([]);
    expect(idConfig(f)).toEqual({ page_ids: [PAGE], database_ids: [DATABASE] });
    expect(idConfig({ ...f, databases: "" })).toEqual({
      page_ids: [PAGE],
      database_ids: [],
    });
    expect(sourceFormProblems({ ...f, pages: "", databases: "" })).toEqual(["Add at least one page or database."]);
    expect(sourceFormProblems({ ...f, pages: "home" })).toEqual(["Not an id (32 hex digits): home."]);
    const many = Array.from({ length: 11 }, (_, i) => i.toString(16).padStart(32, "0"));
    expect(
      sourceFormProblems({
        ...f,
        pages: many.join("\n"),
        databases: many.map((id) => id.replace(/^0/, "f")).join("\n"),
      }),
    ).toEqual(["At most 20 pages and databases in all."]);
  });

  it("reads an excluded data source as the server does: an id, or a page store link's `p=` else its id", () => {
    const dashedId = (hexes: string) =>
      `${hexes.slice(0, 8)}-${hexes.slice(8, 12)}-${hexes.slice(12, 16)}-${hexes.slice(16, 20)}-${hexes.slice(20)}`;
    expect(pageStoreDashedId(` ${DATABASE.toUpperCase()} `)).toBe(dashedId(DATABASE));
    expect(pageStoreDashedId(`www.notion.so/team/Rows-${DATABASE}?v=${PAGE}`)).toBe(dashedId(DATABASE));
    expect(pageStoreDashedId(`https://www.notion.so/team/${DATABASE}?p=${PAGE}`)).toBe(dashedId(PAGE));
    // A `p=` that is no id leaves the link's own id, as the server reads it.
    expect(pageStoreDashedId(`https://www.notion.so/team/${DATABASE}?p=${PAGE}0`)).toBe(dashedId(DATABASE));
    // The page and database fields and this one take the same links: none of another host.
    const elsewhere = `https://pages.example/team/Rows-${DATABASE}`;
    expect(pageStoreDashedId(elsewhere)).toBe("");
    expect(pageStoreDashedId("ftp://www.notion.so/" + DATABASE)).toBe("");
    expect(notionExclusionProblems(elsewhere, "")).toEqual([`Not a data source id or link: ${elsewhere}.`]);
  });

  it("sends Zoom meeting ids and rejects space ids and meeting links", () => {
    const zoom = { ...named, kind: "recording" as const, meetings: "81234567890" };
    expect(sourceFormProblems(zoom)).toEqual([]);
    expect(idConfig(zoom)).toEqual({ provider: "zoom", ids: ["81234567890"] });
    expect(sourceFormProblems({ ...zoom, meetings: "abc-DEF_1" })).toEqual([
      "Not a meeting id (9-12 digits): abc-DEF_1.",
    ]);
    expect(meetingIds("spaces/x")).toEqual(["spaces/x"]);
    expect(sourceFormProblems({ ...zoom, meetings: "spaces/81234567890" })).toEqual([
      "Not a meeting id (9-12 digits): spaces/81234567890.",
    ]);
    // A meeting id as it is shown, with spaces; one per line or comma-separated.
    expect(meetingIds("812 3456 7890\n 912 3456 7890 , 81234567890\n\n")).toEqual(["81234567890", "91234567890"]);
    expect(sourceFormProblems({ ...zoom, meetings: "812 3456 7890" })).toEqual([]);
    // A link is no id: it is named, not parsed.
    expect(sourceFormProblems({ ...zoom, meetings: "https://meet.example/j/81234567890" })).toEqual([
      "Not a meeting id (9-12 digits): https://meet.example/j/81234567890.",
    ]);
    expect(meetingIds("a b")).toEqual(["a b"]);
    // Two ids on one line are named as typed, not joined into one long number.
    expect(sourceFormProblems({ ...zoom, meetings: "812 3456 7890 912 3456 7890" })).toEqual([
      "Put one meeting id per line, or comma-separated: 812 3456 7890 912 3456 7890.",
    ]);
    // One spaced id a digit too long is not two ids.
    expect(sourceFormProblems({ ...zoom, meetings: "812 3456 789012" })).toEqual([
      "Not a meeting id (9-12 digits): 812 3456 789012.",
    ]);
    // Anything else is named as typed, spaces and all.
    expect(sourceFormProblems({ ...zoom, meetings: "Meeting ID: 812 3456 7890" })).toEqual([
      "Not a meeting id (9-12 digits): Meeting ID: 812 3456 7890.",
    ]);
    expect(sourceFormProblems({ ...zoom, meetings: "8123 4567" })).toEqual([
      "Not a meeting id (9-12 digits): 81234567.",
    ]);
    expect(sourceFormProblems({ ...zoom, meetings: "" })).toEqual(["Add at least one meeting id."]);
  });

  it("sends a Zoom source's recording links, on for a new source, and no other kind's", () => {
    expect(emptySourceForm().recordingLinks).toBe(true);
    const zoom = { ...named, kind: "recording" as const, meetings: "81234567890" };
    expect(sourceAddBody("o", "code-x", zoom, false)).toMatchObject({ recording_links: true });
    expect(sourceAddBody("o", "code-x", { ...zoom, recordingLinks: false }, false)).toMatchObject({
      recording_links: false,
    });
    expect(sourceAddBody("o", "code-x", { ...named, folders: FOLDER }, false)).not.toHaveProperty("recording_links");
    // The switch is not what the check read: changing it keeps the check.
    expect(sourceFormFingerprint(zoom)).toBe(sourceFormFingerprint({ ...zoom, recordingLinks: false }));
  });

  // Fails when an add sends the deployment's tier as a tier of its own, sends a reason with
  // no tier, or a changed tier keeps the check that read the old one.
  it("sends a tier of the source's own, with its override reason, and no tier otherwise", () => {
    const drive = { ...named, folders: FOLDER, tierReason: "  kept for a drill " };
    expect(sourceAddBody("o", "code-x", drive, true)).not.toHaveProperty("tier");
    expect(sourceAddBody("o", "code-x", drive, true)).not.toHaveProperty("tier_override_reason");
    expect(sourceAddBody("o", "code-x", { ...drive, tier: "staging" }, true)).toMatchObject({
      tier: "staging",
      tier_override_reason: "kept for a drill",
    });
    const slack = { ...named, kind: "slack" as const, channels: "C0123ABCD", tier: "development", tierReason: " " };
    const sent = sourceAddBody("o", "code-x", slack, true);
    expect(sent).toMatchObject({ tier: "development" });
    expect(sent).not.toHaveProperty("tier_override_reason");
    expect(sourceFormFingerprint(drive)).not.toBe(sourceFormFingerprint({ ...drive, tier: "staging" }));
  });

  it("words a Zoom credential without the participants scope", () => {
    const scope = "meeting:read:list_past_participants:admin";
    expect(missingScopeLine({ participants: "unavailable", missing_scope: scope })).toBe(
      `Without ${scope}, meetings are stored with no participants.`,
    );
    expect(participantsUnavailableLine(scope)).toBe(
      `Participants: unavailable. Add the scope ${scope} to the Zoom app and rotate the credential.`,
    );
    expect(RECORDING_LINKS_HELP).toContain(
      "People outside your Zoom account may be asked for the recording's passcode.",
    );
    expect(RECORDING_LINKS_HELP).toContain("The link opens the recording at its start.");
  });

  it("words each option scope a recording credential lacks, apart from the participants scope", () => {
    const transcripts = "cloud_recording:read:meeting_transcript:admin";
    const summaries = "meeting:read:summary:admin";
    expect(
      missingScopesLines({
        missing_scopes: [
          { feature: "meeting_transcripts", scope: transcripts },
          { feature: "summaries", scope: summaries },
        ],
      }),
    ).toEqual([
      `Without ${transcripts}, meetings with no cloud recording are not copied (counted as no transcript yet).`,
      `Without ${summaries}, meeting summaries are not read.`,
    ]);
    const lacking = { missing_scopes: [{ feature: "meeting_transcripts" as const, scope: transcripts }] };
    expect(missingScopesLines(lacking, true)).toEqual([
      `Without ${transcripts}, meetings with no cloud recording are not copied, unless transcription from audio is on (counted as no transcript yet).`,
    ]);
    expect(missingScopesLines({})).toEqual([]);
    // A summary scope never reads as the participants sentence.
    expect(
      missingScopeLine({
        participants: "available",
        missing_scope: "",
        missing_scopes: [{ feature: "summaries", scope: summaries }],
      } as Parameters<typeof missingScopeLine>[0]),
    ).toBe("");
  });

  it("sends only the chosen kind's config, so switching kinds keeps the other kinds' ids out of the body", () => {
    const f = { ...named, folders: FOLDER, projects: PROJECT };
    expect(idConfig(f)).toEqual({
      folder_ids: [FOLDER],
      include: ["docs", "slides", "pdf", "pptx"],
    });
    expect(idConfig({ ...f, kind: "linear" })).toEqual({ project_ids: [PROJECT] });
    expect(sourceFormFingerprint(f)).not.toBe(sourceFormFingerprint({ ...f, kind: "linear" }));
  });
});

describe("the file types field", () => {
  it("reads each pattern as *.ext, .ext or ext, in any case, separated by commas, semicolons or spaces", () => {
    expect(parseFileTypes("*.gdoc, .GSLIDES pdf\n*.Pptx,,*.pdf")).toEqual({
      include: ["docs", "slides", "pdf", "pptx"],
      unknown: [],
      notTypes: [],
    });
    // A file dialog's form.
    expect(parseFileTypes("*.pdf;*.docx; *.md")).toEqual({ include: ["pdf", "docx", "md"], unknown: [], notTypes: [] });
    // The include keys the API, the CLI and the docs name Google's types by.
    expect(parseFileTypes("docs, SLIDES sheets")).toEqual({
      include: ["docs", "slides", "sheets"],
      unknown: [],
      notTypes: [],
    });
    expect(parseFileTypes("*.docs").unknown).toEqual([".docs"]);
    // The other extensions a type takes, and the order the server keeps whatever was typed.
    expect(parseFileTypes("*.htm *.markdown *.gsheet *.docx").include).toEqual(["docx", "sheets", "md", "html"]);
    expect(parseFileTypes("*.html *.md *.txt *.csv *.xlsx").include).toEqual(["xlsx", "md", "txt", "csv", "html"]);
    expect(parseFileTypes("").include).toEqual([]);
  });

  it("names an extension Loom does not read, and a file name, a wildcard or a path, apart from the types", () => {
    expect(parseFileTypes("*.pdf *.zip .EXE *.zip")).toEqual({
      include: ["pdf"],
      unknown: [".zip", ".exe"],
      notTypes: [],
    });
    // A dot before the extension is a file's name: its type is not ".report.pdf".
    expect(parseFileTypes("report.pdf *.tar.gz Notes.MD.")).toEqual({
      include: [],
      unknown: [],
      notTypes: ["report.pdf", "*.tar.gz", "Notes.MD."],
    });
    expect(parseFileTypes("* **/*.pdf *.* docs/x.pdf *. *pdf *.p?f").notTypes).toEqual([
      "*",
      "**/*.pdf",
      "*.*",
      "docs/x.pdf",
      "*.",
      "*pdf",
      "*.p?f",
    ]);
  });

  it("refuses an unknown type, a file name, a wildcard and an empty field, and takes every type the server reads", () => {
    expect(fileTypesProblem("*.gdoc, *.zip")).toBe("Loom can't read .zip files from Drive.");
    expect(fileTypesProblem("*.zip *.exe")).toBe("Loom can't read .zip and .exe files from Drive.");
    expect(fileTypesProblem("*")).toBe(
      "* is not a file type: name each file type, such as *.pdf, not a file name, a path or a wildcard.",
    );
    expect(fileTypesProblem("report.pdf")).toBe(
      "report.pdf is not a file type: name each file type, such as *.pdf, not a file name, a path or a wildcard.",
    );
    expect(fileTypesProblem("report.pdf *")).toBe(
      "report.pdf and * are not file types: name each file type, such as *.pdf, not a file name, a path or a wildcard.",
    );
    expect(fileTypesProblem("**/*.pdf *.zip")).toBe(
      "**/*.pdf is not a file type: name each file type, such as *.pdf, not a file name, a path or a wildcard. Loom can't read .zip files from Drive.",
    );
    expect(fileTypesProblem("")).toBe(NO_FILE_TYPE);
    expect(fileTypesProblem(" ,, ")).toBe("Name at least one file type.");
    expect(fileTypesProblem(FILE_TYPES.map((t) => t.pattern).join(" "))).toBe("");
    expect(FILE_TYPES_SUPPORTED).toBe(
      "Use *.gdoc, *.gslides, *.pdf, *.pptx, *.docx, *.gsheet, *.xlsx, *.md, *.txt, *.csv, *.html, *.mp3 or *.mp4.",
    );
    // Audio and video take every extension the server reads as them.
    expect(parseFileTypes("*.m4a .wav mov").include).toEqual(["audio", "video"]);
  });

  // Fails when one audio or video extension turns on the transcription of every file of
  // its kind with nothing under the field to say so.
  it("says that one audio or video extension transcribes every file of its kind", () => {
    expect(mediaKindsNotice(parseFileTypes("*.pdf *.wav").include)).toBe(
      "Every audio file is pulled, whatever its extension, and transcribed where this deployment has a speech-to-text service it can run or pay for and a daily quota above 0 for this namespace; Check warns when it has none.",
    );
    expect(mediaKindsNotice(parseFileTypes(".mov *.m4a").include)).toMatch(/^Every audio and video file is pulled/);
    expect(mediaKindsNotice(parseFileTypes(DEFAULT_FILE_TYPES).include)).toBe("");
  });

  // Fails when a stored source's types, written back as patterns, read as other types,
  // or come back in another order than the server keeps them.
  it("writes include keys as patterns in the server's order, which read back as the same keys", () => {
    expect(fileTypePatterns(["pdf", "docs"])).toBe("*.gdoc, *.pdf");
    expect(fileTypePatterns(["html", "sheets", "md"])).toBe("*.gsheet, *.md, *.html");
    // A key a later server adds is shown as it came, so nothing stored is hidden.
    expect(fileTypePatterns(["pdf", "epub"])).toBe("*.pdf, epub");
    const all = FILE_TYPES.map((t) => t.value);
    for (const value of all) expect(parseFileTypes(fileTypePatterns([value])).include).toEqual([value]);
    expect(parseFileTypes(fileTypePatterns([...all].reverse())).include).toEqual(all);
    expect(fileTypePatterns(parseFileTypes(" PDF .gdoc *.htm ").include)).toBe("*.gdoc, *.pdf, *.html");
  });

  it("adds a type's pattern at the end once, and starts a new source at the server's defaults", () => {
    expect(addFileType("*.pdf", "docs")).toBe("*.pdf, *.gdoc");
    expect(addFileType("*.pdf, ", "md")).toBe("*.pdf, *.md");
    expect(addFileType("*.pdf;", "docs")).toBe("*.pdf, *.gdoc");
    expect(addFileType("*.pdf; ", "docs")).toBe("*.pdf, *.gdoc");
    expect(addFileType("*.pdf *.pptx", "csv")).toBe("*.pdf *.pptx, *.csv");
    expect(addFileType("", "sheets")).toBe("*.gsheet");
    expect(addFileType(".PDF", "pdf")).toBe(".PDF");
    expect(addFileType("*.pdf", "epub")).toBe("*.pdf");
    expect(DEFAULT_FILE_TYPES).toBe("*.gdoc, *.gslides, *.pdf, *.pptx");
    expect(emptySourceForm().fileTypes).toBe(DEFAULT_FILE_TYPES);
    expect(parseFileTypes(DEFAULT_FILE_TYPES).include).toEqual([...DEFAULT_INCLUDE]);
  });

  // A type the form cannot name is one a folder can never be set to read; one the
  // defaults gain would start pulling files an older form's sources leave out.
  it("offers every file type the server reads, and the defaults stay the server's", () => {
    expect(FILE_TYPES.map((t) => [t.value, t.pattern])).toEqual([
      ["docs", "*.gdoc"],
      ["slides", "*.gslides"],
      ["pdf", "*.pdf"],
      ["pptx", "*.pptx"],
      ["docx", "*.docx"],
      ["sheets", "*.gsheet"],
      ["xlsx", "*.xlsx"],
      ["md", "*.md"],
      ["txt", "*.txt"],
      ["csv", "*.csv"],
      ["html", "*.html"],
      ["audio", "*.mp3"],
      ["video", "*.mp4"],
    ]);
    expect(DEFAULT_INCLUDE).toEqual(["docs", "slides", "pdf", "pptx"]);
  });

  // Fails when All file types leaves out a type the server reads, names one out of the
  // server's order, or stands for every type with one token, which a later server would
  // widen without an admin acting.
  it("All file types names every type the server reads, audio and video included, in its order", () => {
    const all = "*.gdoc, *.gslides, *.pdf, *.pptx, *.docx, *.gsheet, *.xlsx, *.md, *.txt, *.csv, *.html, *.mp3, *.mp4";
    expect(allFileTypesChecked(DEFAULT_FILE_TYPES)).toBe("indeterminate");
    expect(pressAllFileTypes(DEFAULT_FILE_TYPES, "")).toBe(all);
    expect(parseFileTypes(all).include).toEqual([...ALL_FILE_TYPES]);
    expect(fileTypesProblem(all)).toBe("");
    expect(allFileTypesChecked(all)).toBe(true);
    // Typed in another order, or by other extensions, the field still names them all.
    expect(allFileTypesChecked("mov wav html csv txt md xlsx gsheet docx pptx pdf gslides gdoc")).toBe(true);
    // A field that names no type is unchecked and takes them all.
    for (const typed of ["", " ,, ", "*.zip"]) expect(allFileTypesChecked(typed)).toBe(false);
    expect(pressAllFileTypes("*.zip", "")).toBe(all);
    expect(allFileTypesChecked("*.mp3")).toBe("indeterminate");
  });

  // Fails when unticking All file types drops the types the admin named before the tick,
  // or puts back a field the form refuses, which would leave it empty or invalid.
  it("unticked, All file types puts back the field as it stood at the tick, else the defaults", () => {
    const all = pressAllFileTypes("*.pdf", "");
    expect(pressAllFileTypes(all, "*.pdf")).toBe("*.pdf");
    expect(pressAllFileTypes(all, "PDF; .wav")).toBe("PDF; .wav");
    for (const before of ["", " ,, ", "*.pdf, *.zip", "report.pdf"])
      expect(pressAllFileTypes(all, before)).toBe(DEFAULT_FILE_TYPES);
    // A tick ignores the earlier field.
    expect(pressAllFileTypes("*.pdf", "*.gdoc")).toBe(all);
  });

  it("words a Drive filter's kinds as the field's patterns", () => {
    expect(sourceItemText({ type: "filter", name_contains: "Roadmap", kinds: ["pdf", "docs"] })).toBe(
      "Files matching name contains: Roadmap file types: *.gdoc, *.pdf",
    );
    expect(sourceItemText({ type: "folder", id: "abc", recursive: true })).toBe("Folder abc (with subfolders)");
  });

  it("sends the keys the field names, so the order typed changes nothing the check read", () => {
    const f = { ...emptySourceForm(), name: "decks", folders: FOLDER, credential: "{}", fileTypes: "*.pdf *.gdoc" };
    expect(sourceAddBody("o", "code-x", f, true)).toMatchObject({
      config: { folder_ids: [FOLDER], include: ["docs", "pdf"] },
    });
    expect(sourceFormFingerprint(f)).toBe(sourceFormFingerprint({ ...f, fileTypes: ".GDOC, pdf" }));
    expect(sourceFormFingerprint(f)).not.toBe(sourceFormFingerprint({ ...f, fileTypes: "*.gdoc" }));
  });
});

describe("the comments choice", () => {
  const drive = { ...emptySourceForm(), name: "decks", folders: FOLDER, credential: "{}" };

  it("is sent on a shared Drive add only when ticked, beside the author tags", () => {
    expect(sourceAddBody("o", "n", drive, false)).not.toHaveProperty("kind_options");
    expect(sourceAddBody("o", "n", { ...drive, comments: true }, false)).toMatchObject({
      kind_options: { include_comments: true },
    });
    expect(sourceAddBody("o", "n", { ...drive, comments: true, authorTags: "off" }, false)).toMatchObject({
      kind_options: { author_tags: false, include_comments: true },
    });
    const connected = sourceAddBody("o", "n", { ...drive, comments: true, credentialMode: "connected" }, false);
    expect(connected).not.toHaveProperty("kind_options");
    const notion = sourceAddBody("o", "n", { ...drive, comments: true, kind: "notion", pages: PAGE }, false);
    expect(notion).not.toHaveProperty("kind_options");
    // The check does not read it: ticking keeps the check.
    expect(sourceFormFingerprint({ ...drive, comments: true })).toBe(sourceFormFingerprint(drive));
  });

  it("is answered only for a Drive source whose server states it", () => {
    expect(commentsChoice({ kind: "gdrive", kind_options: { author_tags: null, include_comments: true } })).toBe(true);
    expect(commentsChoice({ kind: "gdrive", kind_options: { include_comments: false } })).toBe(false);
    expect(commentsChoice({ kind: "gdrive", kind_options: { author_tags: null } })).toBeNull();
    expect(commentsChoice({ kind: "gdrive", kind_options: null })).toBeNull();
    expect(commentsChoice({ kind: "slack", kind_options: { include_comments: null } })).toBeNull();
  });
});

// Fails when an add offers a mining choice for a source the server never mines, or sends
// the choice made before the form's audience made it one.
describe("a new source never mined", () => {
  const on = { ...emptySourceForm(), name: "src", credential: "{}", mineDecisions: "on" as const };

  it("is rolling with copies that each have their own readers alone", () => {
    expect(addedNotMined({ ...on, kind: "gdrive" })).toBe("");
    expect(addedNotMined({ ...on, kind: "gdrive", access: "namespace" })).toBe("");
    expect(addedNotMined({ ...on, kind: "gdrive", access: "mirrored" })).toBe(ROLLING_NOT_MINED);
    expect(addedNotMined({ ...on, kind: "gdrive", access: "observed" })).toBe(ROLLING_NOT_MINED);
    expect(addedNotMined({ ...on, kind: "notion" })).toBe("");
    expect(addedNotMined({ ...on, kind: "notion", access: "mirrored" })).toBe("");
    expect(addedNotMined({ ...on, kind: "slack", privateChannels: "members" })).toBe("");
    expect(addedNotMined({ ...on, kind: "recording", audience: "participants" })).toBe("");
  });

  it("is read per item when kept for its channels' or teams' members or its meetings' attendees", () => {
    expect(addedPerItem({ ...on, kind: "slack", privateChannels: "members" })).toBe(true);
    expect(addedPerItem({ ...on, kind: "slack", privateChannels: "namespace" })).toBe(false);
    const teams = { ...on, kind: "linear" as const, linearScope: "teams" as const };
    expect(addedPerItem({ ...teams, privateTeams: "members" })).toBe(true);
    expect(addedPerItem({ ...teams, privateTeams: "namespace" })).toBe(false);
    expect(addedPerItem({ ...on, kind: "recording", audience: "participants" })).toBe(true);
    expect(addedPerItem({ ...on, kind: "recording", audience: "namespace" })).toBe(false);
  });

  it("is read per item when its Who reads pick is mirrored or observed", () => {
    expect(addedPerItem({ ...on, kind: "notion", access: "observed" })).toBe(true);
    expect(addedPerItem({ ...on, kind: "notion", access: "mirrored" })).toBe(true);
    expect(addedPerItem({ ...on, kind: "notion", access: "namespace" })).toBe(false);
    expect(addedPerItem({ ...on, kind: "notion", access: "" })).toBe(false);
  });

  it("sends the mining switch chosen, a per-item source's too, and none for a rolling one left off or kept per item", () => {
    const sent = (f: SourceForm) => sourceAddBody("acme", "eng", f, true);
    expect(sent({ ...on, kind: "slack", privateChannels: "members" })).toHaveProperty("mine_decisions", true);
    expect(sent({ ...on, kind: "slack", privateChannels: "namespace" })).toHaveProperty("mine_decisions", true);
    expect(sent({ ...on, kind: "recording", audience: "participants" })).toHaveProperty("mine_decisions", true);
    expect(sent({ ...on, kind: "gdrive" })).not.toHaveProperty("mine_decisions");
    const perItem = { ...on, kind: "gdrive" as const, access: "mirrored", mineRolling: true };
    expect(sent(perItem)).not.toHaveProperty("mine_decisions");
  });

  it("mines per item for a mirrored or observed source that is no connected account", () => {
    expect(minesPerItem({ access: "mirrored", credential_mode: "shared" })).toBe(true);
    expect(minesPerItem({ access: "observed", credential_mode: "shared" })).toBe(true);
    expect(minesPerItem({ access: "mirrored", credential_mode: "crawl" })).toBe(true);
    expect(minesPerItem({ access: "mirrored", credential_mode: "connected" })).toBe(false);
    expect(minesPerItem({ access: "namespace", credential_mode: "shared" })).toBe(false);
  });
});

describe("a rolling Drive source", () => {
  const shared = { kind: "gdrive", credential_mode: "shared", access: "namespace" } as const;

  it("is every Drive source but one assigned to a worker subject", () => {
    expect(isRolling({ kind: "gdrive" })).toBe(true);
    expect(isRolling({ kind: "gdrive", worker_subject: "sa:reader" })).toBe(false);
    expect(isRolling({ kind: "notion" })).toBe(false);
  });

  it("is under its window unless an attested source sets none", () => {
    const attested = "2026-01-05T00:00:00+00:00";
    expect(underWindow({ kind: "gdrive" })).toBe(true);
    expect(underWindow({ kind: "gdrive", terms_attested_at: attested })).toBe(false);
    expect(underWindow({ kind: "gdrive", terms_attested_at: attested, kind_options: { rolling_days: 90 } })).toBe(true);
    expect(underWindow({ kind: "gdrive", worker_subject: "sa:reader" })).toBe(false);
    expect(underWindow({ kind: "notion" })).toBe(false);
  });

  // The server mines a rolling source only when the add sends mining on: it takes no
  // default, whatever another source's choice reads.
  it("sends mining on an add only when its own switch is on", () => {
    const drive = { ...emptySourceForm(), name: "decks", folders: FOLDER, credential: "{}" };
    expect(sourceAddBody("o", "n", drive, true)).not.toHaveProperty("mine_decisions");
    expect(sourceAddBody("o", "n", { ...drive, mineDecisions: "on" }, true)).not.toHaveProperty("mine_decisions");
    expect(sourceAddBody("o", "n", { ...drive, mineRolling: true }, true)).toMatchObject({ mine_decisions: true });
    const notion = { ...drive, kind: "notion" as const, pages: PAGE };
    expect(sourceAddBody("o", "n", notion, true)).not.toHaveProperty("mine_decisions");
    expect(sourceAddBody("o", "n", { ...notion, mineRolling: true }, true)).not.toHaveProperty("mine_decisions");
    expect(sourceAddBody("o", "n", { ...notion, mineDecisions: "off" }, true)).toMatchObject({ mine_decisions: false });
  });

  it("answers its window only where the server states it", () => {
    expect(rollingChoice({ kind: "gdrive", kind_options: { rolling_days: 14, rolling_rederive: false } })).toEqual({
      days: 14,
      rederive: false,
    });
    expect(rollingChoice({ kind: "gdrive", kind_options: { rolling_days: 28, rolling_rederive: null } })).toEqual({
      days: 28,
      rederive: true,
    });
    // A connected or crawl source takes no options, and an older server answers none.
    expect(rollingChoice({ kind: "gdrive", kind_options: null })).toBeNull();
    expect(rollingChoice({ kind: "gdrive", kind_options: { include_comments: true } })).toBeNull();
    expect(rollingChoice({ kind: "slack", kind_options: { rolling_days: 14 } })).toBeNull();
  });

  // Fails when an attested source that keeps no window reads as one with a window, in its
  // details or its edit form, or when one that sets its own window loses it.
  it("answers no window, and an empty days field, for an attested source that keeps none", () => {
    const attested = {
      kind: "gdrive",
      credential_mode: "shared" as const,
      terms_attested_at: "2026-12-02T09:00:00Z",
      kind_options: { include_comments: false, rolling_days: null, rolling_rederive: null },
    };
    expect(rollingChoice(attested)).toBeNull();
    expect(rollingLine(attested)).toBe("");
    expect(rollingForm(attested)).toEqual({ days: null, rederive: true });
    const windowed = { ...attested, kind_options: { rolling_days: 60, rolling_rederive: false } };
    expect(rollingForm(windowed)).toEqual({ days: 60, rederive: false });
    expect(rollingLine(windowed)).toBe("60-day window; copies are not re-derived");
    // No attestation, no options, or another kind: no form to fill.
    expect(rollingForm({ ...attested, terms_attested_at: "" })).toBeNull();
    expect(rollingForm({ ...attested, kind_options: null })).toBeNull();
    expect(rollingForm({ ...attested, kind: "notion" })).toBeNull();
  });

  it("keeps a window of 2 to 30 days, or to 365 with a terms attestation", () => {
    expect(ROLLING_DAYS_MAX).toBe(30);
    const valid = (attested: boolean) => (t: string) => rollingDaysValid(t, attested);
    expect(["2", " 30 ", "28"].map(valid(false))).toEqual([true, true, true]);
    expect(["1", "31", "", "ten", "2.5", "-3"].map(valid(false))).toEqual([false, false, false, false, false, false]);
    expect(["31", "365"].map(valid(true))).toEqual([true, true]);
    expect(["1", "366"].map(valid(true))).toEqual([false, false]);
    expect(rollingDaysProblem(true)).toBe("Rolling window: 2 to 365 days.");
    expect(termsAttested({ terms_attested_at: "2026-12-01T00:00:00+00:00" })).toBe(true);
    expect(termsAttested({ terms_attested_at: "" })).toBe(false);
    expect(termsAttested({})).toBe(false);
  });

  // Fails when a Drive source's terms line misses the attestation that lifts the limit,
  // or claims a limit to a caller not shown the source's options.
  it("says a Drive source's terms and who may record an attestation", () => {
    const drive = { kind: "gdrive", kind_options: {}, terms_attested_at: "" };
    expect(termsLine(drive)).toBe("Derived copies kept at most 30 days");
    expect(termsLine({ ...drive, terms_attested_at: "2026-11-02T09:00:00Z" })).toBe("No limit (attested Nov 2, 2026)");
    expect(termsLine({ ...drive, kind_options: null })).toBe("");
    expect(termsLine({ ...drive, kind: "notion" })).toBe("");
    expect(termsLine({ ...drive, worker_subject: "svc" })).toBe("");
    const shared = { kind: "gdrive", credential_mode: "shared", access: "namespace" };
    expect(takesTermsAttestation(shared)).toBe(true);
    expect(takesTermsAttestation({ ...shared, credential_mode: "connected" })).toBe(false);
    expect(takesTermsAttestation({ ...shared, access: "mirrored" })).toBe(false);
    expect(takesTermsAttestation({ ...shared, kind: "slack" })).toBe(false);
  });

  it("says in its details whether copies are derived again, and a connected source's defaults", () => {
    const options = { rolling_days: 14, rolling_rederive: true };
    expect(rollingLine({ ...shared, kind_options: options, sync: { rederived_total: 3 } })).toBe(
      "Copies re-derived before they are 14 days old; 3 re-derived",
    );
    // Media copies handed to transcription again, which no turn writes itself.
    expect(rollingLine({ ...shared, kind_options: options, sync: { rederived_total: 3, rederive_queued: 2 } })).toBe(
      "Copies re-derived before they are 14 days old; 3 re-derived; 2 handed to transcription again",
    );
    expect(rollingLine({ ...shared, kind_options: options, sync: { rederive_queued: 1_200 } })).toBe(
      "Copies re-derived before they are 14 days old; 1,200 handed to transcription again",
    );
    expect(rollingLine({ ...shared, kind_options: { ...options, rolling_rederive: false } })).toBe(
      "14-day window; copies are not re-derived",
    );
    for (const mode of ["connected", "crawl"] as const)
      expect(rollingLine({ kind: "gdrive", credential_mode: mode, kind_options: null })).toBe(ROLLING_DEFAULT_LINE);
    expect(rollingLine({ kind: "notion", credential_mode: "connected", kind_options: null })).toBe("");
  });

  it("says how old a rolling source's oldest copy is and how many went unrederived", () => {
    const drive = { kind: "gdrive", kind_options: null };
    const age = (max_derived_age_s: number) => rollingAgeLine({ ...drive, sync: { max_derived_age_s } });
    expect(rollingAgeLine({ ...drive, sync: { max_derived_age_s: 25 * 86_400 + 3_600, purged_unrederived: 3 } })).toBe(
      "Oldest copy derived 25 days ago; 3 removed before they were re-derived",
    );
    expect(rollingAgeLine({ ...drive, sync: { max_derived_age_s: 0, purged_unrederived: 1_200 } })).toBe(
      "1,200 removed before they were re-derived",
    );
    // Under a day the age is in hours.
    expect(age(86_400)).toBe("Oldest copy derived 1 day ago");
    expect(age(5 * 3_600 + 60)).toBe("Oldest copy derived 5 hours ago");
    expect(age(3_600)).toBe("Oldest copy derived 1 hour ago");
    expect(age(59 * 60)).toBe("Oldest copy derived under an hour ago");
    // A strict source derives none again: its copies reached their window's end.
    const strict = { kind: "gdrive", kind_options: { rolling_days: 14, rolling_rederive: false } };
    expect(rollingAgeLine({ ...strict, sync: { purged_unrederived: 2 } })).toBe("2 removed at their window's end");
    // Before the governance pass read the copies, and from an older server: no line.
    expect(rollingAgeLine({ ...drive, sync: {} })).toBe("");
    expect(rollingAgeLine({ ...drive, sync: null })).toBe("");
  });
});

describe("a page store source's unshare bound", () => {
  it("is answered only for a page store source whose server states it", () => {
    expect(unshareBoundOf({ kind: "notion", kind_options: { author_tags: null, unshare_bound_s: 7200 } })).toBe(7200);
    expect(unshareBoundOf({ kind: "notion", kind_options: { author_tags: null } })).toBeNull();
    expect(unshareBoundOf({ kind: "notion", kind_options: null })).toBeNull();
    expect(unshareBoundOf({ kind: "gdrive", kind_options: { unshare_bound_s: 7200 } })).toBeNull();
  });

  it("reads hours and minutes as seconds within 15 minutes and 7 days", () => {
    expect(unshareSeconds("2", "30")).toBe(9000);
    expect(unshareSeconds("", "15")).toBe(900);
    expect(unshareSeconds("168", "")).toBe(604_800);
    expect(
      [
        ["0", "14"],
        ["168", "1"],
        ["1.5", "0"],
        ["x", "0"],
        ["", ""],
      ].map(([h, m]) => unshareSeconds(h, m)),
    ).toEqual([null, null, null, null, null]);
    expect(unshareFields(9000)).toEqual({ hours: "2", minutes: "30" });
    expect(unshareFields(null)).toEqual({ hours: "", minutes: "" });
  });

  it("words a span in hours and minutes", () => {
    expect([9000, 7200, 2700, 720, 30].map(hoursMinutes)).toEqual(["2 h 30 min", "2 h", "45 min", "12 min", "30 s"]);
  });

  it("names the smallest bound a refusal gives and what sets it, and nothing for another error", () => {
    expect(cadenceRefusal({ detail: { reason: "cadence_unmeetable", smallest_s: 5340, binds: "rate" } })).toEqual({
      smallest_s: 5340,
      binds: "rate",
    });
    expect(cadenceRefusal({ detail: { reason: "cadence_unmeetable", smallest_s: 9600, binds: "turns" } })).toEqual({
      smallest_s: 9600,
      binds: "turns",
    });
    expect(cadenceRefusalLine({ smallest_s: 5340, binds: "rate" })).toBe(
      "This source's rate budget holds an unshare bound of 1 h 29 min at the least for the pages an id pass lists. Set at least 1 h 29 min.",
    );
    expect(cadenceRefusalLine({ smallest_s: 9600, binds: "turns" })).toBe(
      "The server's sync turns hold an unshare bound of 2 h 40 min at the least. Set at least 2 h 40 min.",
    );
    expect(cadenceRefusal({ detail: { reason: "kind_options" } })).toBeNull();
    // A refusal that does not say what sets the smallest bound falls back to its message.
    expect(cadenceRefusal({ detail: { reason: "cadence_unmeetable", smallest_s: 5340 } })).toBeNull();
    expect(cadenceRefusal(new Error("x"))).toBeNull();
  });

  it("says in its details the bound, the last pass's age, the pages left and a bound it cannot hold", () => {
    const held = {
      bound_s: 7200,
      last_pass_at: "",
      pass_age_s: 720,
      listed: 100_000,
      pages: 100_000,
      smallest_bound_s: 5340,
      binds: "rate" as const,
      deferred: 0,
      missed: 0,
    };
    expect(unshareLine({ sync: { unshare: held } })).toEqual({ text: "2 h · last id pass 12 min ago", warn: "" });
    expect(unshareLine({ sync: { unshare: { ...held, deferred: 1_200 } } })?.text).toBe(
      "2 h · last id pass 12 min ago · 1,200 pages left to a later pass",
    );
    expect(
      unshareLine({ sync: { unshare: { ...held, pass_age_s: null, pages: 200_000, smallest_bound_s: 10_680 } } }),
    ).toEqual({
      text: "2 h · no id pass yet",
      warn: "The unshare bound 2 h is below the smallest this source's rate budget holds for the 200,000 pages an id pass lists (2 h 58 min).",
    });
    // A source that stores a few of the pages its integration shares: the pass lists them all.
    expect(
      unshareLine({ sync: { unshare: { ...held, pages: 1_000, listed: 500_000, smallest_bound_s: 13_380 } } })?.warn,
    ).toBe(
      "The unshare bound 2 h is below the smallest this source's rate budget holds for the 500,000 pages an id pass lists (3 h 43 min).",
    );
    // A raised sync interval sets the smallest bound, whatever the source stores.
    expect(
      unshareLine({ sync: { unshare: { ...held, pages: 40, smallest_bound_s: 9600, binds: "turns" } } })?.warn,
    ).toBe("The unshare bound 2 h is below the smallest the server's sync turns hold (2 h 40 min).");
    expect(unshareLine({ sync: { unshare: null } })).toBeNull();
    expect(unshareLine({ sync: null })).toBeNull();
  });
});

describe("a transcription projection", () => {
  // The CLI prints the same sentences (tests/unit/test_cli_knowledge_source.py).
  const drive: KnowledgeSourceTranscription = {
    audio_hours_per_window: 2,
    window_days: 28,
    daily_quota_hours: 1,
    fits: true,
    files_counted: 3,
    estimated: false,
    cut: false,
    backfill_hours: 2,
    backfill_days: null,
    backfill_days_at_quota: 2,
    cost_usd_per_window: null,
    backfill_cost_usd: null,
    route: "local",
  };
  const recording: KnowledgeSourceTranscription = {
    ...drive,
    audio_hours_per_window: 1234.5,
    window_days: 30,
    daily_quota_hours: 24,
    fits: false,
    backfill_hours: 3703.5,
    backfill_days: 90,
    backfill_days_at_quota: 155,
    cost_usd_per_window: 444.42,
    backfill_cost_usd: 1333.26,
    route: "remote",
  };
  const noRoute = (item: string) =>
    `No transcriber serves audio or video on this deployment, so nothing is transcribed: each ${item} is ` +
    "counted no_extractor. An operator enables one (the chart's transcriber.enabled, or audio and video " +
    "routes in document_extractors_json).";
  const unpriced = {
    text:
      "The remote transcriber has no price (knowledge_stt_price_per_minute_usd), so the files routed to it are " +
      "not transcribed: each of their jobs ends stt_unpriced. A platform admin sets the price.",
    warning: true,
  };

  it("says a Drive source's window and first sync", () => {
    expect(transcriptionLines(drive)).toEqual([
      {
        text: "About 2.0 h of audio to transcribe every 28 days; this namespace transcribes up to 1.0 h a day.",
        warning: false,
      },
      { text: "First sync: about 2.0 h of audio, about 2 days at the daily quota.", warning: false },
    ]);
  });

  it("says a recording source's backfill and cost, and warns when the quota does not cover a window", () => {
    expect(transcriptionLines(recording)).toEqual([
      {
        text:
          "About 1,234.5 h of audio to transcribe every 30 days, about $444.42; this namespace transcribes up to " +
          "24.0 h a day.",
        warning: false,
      },
      {
        text:
          "First backfill: about 3,703.5 h of audio over the last 90 days, about 155 days at the daily quota, " +
          "about $1,333.26.",
        warning: false,
      },
      {
        text:
          "That is more than the daily quota transcribes in 30 days (knowledge_stt_daily_audio_seconds): meetings " +
          "wait longer and longer for a transcript.",
        warning: true,
      },
    ]);
  });

  it("says a floor as at least, and a quota of 0 as nothing transcribed", () => {
    expect(transcriptionLines({ ...drive, cut: true, backfill_hours: 0.5, backfill_days_at_quota: 1 })).toEqual([
      {
        text: "At least 2.0 h of audio to transcribe every 28 days; this namespace transcribes up to 1.0 h a day.",
        warning: false,
      },
      { text: "First sync: at least 0.5 h of audio, about 1 day at the daily quota.", warning: false },
    ]);
    // A floor of lengths partly estimated from file size stays a floor.
    expect(transcriptionLines({ ...drive, cut: true, estimated: true }).map((l) => l.text)).toEqual([
      "At least 2.0 h of audio to transcribe every 28 days; this namespace transcribes up to 1.0 h a day.",
      "First sync: at least 2.0 h of audio, about 2 days at the daily quota.",
    ]);
    const none = transcriptionLines({ ...drive, daily_quota_hours: 0, fits: false, backfill_days_at_quota: null });
    expect(none.map((l) => l.text)).toEqual([
      "About 2.0 h of audio to transcribe every 28 days; this namespace transcribes up to 0.0 h a day.",
      "First sync: about 2.0 h of audio, and this namespace transcribes nothing until " +
        "knowledge_stt_daily_audio_seconds is raised.",
      "That is more than the daily quota transcribes in 28 days (knowledge_stt_daily_audio_seconds): copies " +
        "expire before they are transcribed again.",
    ]);
    expect(none.map((l) => l.warning)).toEqual([false, true, true]);
  });

  it("says only a warning when no transcriber, or only an unpriced one, takes the media", () => {
    expect(transcriptionLines({ ...drive, route: "none" })).toEqual([
      { text: noRoute("audio or video file"), warning: true },
    ]);
    expect(transcriptionLines({ ...recording, route: "none" })).toEqual([
      { text: noRoute("meeting without a transcript"), warning: true },
    ]);
    // Not every process transcribes a source's media yet: no kind is named, and the
    // warning names no missing transcriber.
    for (const t of [drive, recording])
      expect(transcriptionLines({ ...t, route: "none", files_counted: 0, untranscribed: [] })).toEqual([
        {
          text:
            "Not every Loom process on this deployment transcribes a source's audio and video yet, so nothing is " +
            "transcribed for now; a later dry run or check names any kind no transcriber takes.",
          warning: true,
        },
      ]);
    // Nothing counted, as a connected source's answer has it: the warning alone.
    expect(transcriptionLines({ ...drive, route: "unpriced", files_counted: 0, untranscribed: [] })).toEqual([
      unpriced,
    ]);
  });

  // Fails when a connected source's answer at a daily quota of 0, which counts nothing, is
  // told hours of 0.0 h, or nothing at all: the quota transcribes none of its media.
  it("says a quota of 0 transcribes nothing when no file was counted", () => {
    const uncounted = {
      ...drive,
      audio_hours_per_window: null,
      window_days: null,
      daily_quota_hours: 0,
      fits: false,
      files_counted: 0,
      backfill_hours: 0,
      backfill_days_at_quota: null,
      untranscribed: [],
    };
    const noQuota = {
      text: "This namespace's daily quota is 0, so it transcribes nothing until knowledge_stt_daily_audio_seconds is raised.",
      warning: true,
    };
    expect(transcriptionLines(uncounted)).toEqual([noQuota]);
    expect(transcriptionLines({ ...uncounted, route: "unpriced" })).toEqual([unpriced, noQuota]);
  });

  // Fails when a recording source at a daily quota of 0 is not warned that nothing is
  // transcribed, as a Drive source is: in its backfill's line when meetings were counted,
  // and in place of the hours when none was.
  it("warns a recording source at a quota of 0 as it warns a Drive source", () => {
    const zero = { ...recording, daily_quota_hours: 0, backfill_days_at_quota: null };
    const lines = transcriptionLines(zero);
    expect(lines.map((l) => l.text)).toEqual([
      "About 1,234.5 h of audio to transcribe every 30 days, about $444.42; this namespace transcribes up to 0.0 h " +
        "a day.",
      "First backfill: about 3,703.5 h of audio over the last 90 days, about $1,333.26, and this namespace " +
        "transcribes nothing until knowledge_stt_daily_audio_seconds is raised.",
      "That is more than the daily quota transcribes in 30 days (knowledge_stt_daily_audio_seconds): meetings " +
        "wait longer and longer for a transcript.",
    ]);
    expect(lines.map((l) => l.warning)).toEqual([false, true, true]);
    const none = {
      ...zero,
      audio_hours_per_window: 0,
      files_counted: 0,
      backfill_hours: 0,
      fits: true,
      cost_usd_per_window: 0,
      backfill_cost_usd: 0,
    };
    expect(transcriptionLines(none)).toEqual([
      {
        text: "This namespace's daily quota is 0, so it transcribes nothing until knowledge_stt_daily_audio_seconds is raised.",
        warning: true,
      },
    ]);
  });

  // Fails when the cost of a projection some of whose hours a local transcriber takes reads
  // as the cost of every hour: it prices only the remote transcriber's (`partly_local`).
  it("says a cost covers only the remote transcriber's hours when a local one takes the rest", () => {
    const share = " for the hours the remote transcriber takes";
    expect(transcriptionLines({ ...recording, partly_local: true }).map((l) => l.text)).toEqual([
      `About 1,234.5 h of audio to transcribe every 30 days, about $444.42${share}; this namespace transcribes up ` +
        "to 24.0 h a day.",
      `First backfill: about 3,703.5 h of audio over the last 90 days, about 155 days at the daily quota, about $1,333.26${share}.`,
      "That is more than the daily quota transcribes in 30 days (knowledge_stt_daily_audio_seconds): meetings " +
        "wait longer and longer for a transcript.",
    ]);
    const once = {
      ...drive,
      audio_hours_per_window: null,
      window_days: null,
      daily_quota_hours: 0,
      backfill_hours: 30,
      backfill_days_at_quota: null,
      backfill_cost_usd: 10.8,
      route: "remote" as const,
      partly_local: true,
    };
    expect(transcriptionLines(once).map((l) => l.text)).toEqual([
      "Each audio or video file is transcribed once, as it is new or changed; this namespace transcribes up to 0.0 h a day.",
      `First sync: about 30.0 h of audio, about $10.80${share}, and this namespace transcribes nothing until ` +
        "knowledge_stt_daily_audio_seconds is raised.",
    ]);
  });

  // Fails when a source with some media types of a kind on an unpriced remote route and the
  // rest on a local one is told nothing is transcribed, or not told the rest's hours.
  it("says what an unpriced route leaves untranscribed before the hours of the rest", () => {
    const lines = transcriptionLines({ ...drive, route: "unpriced", untranscribed: [] });
    expect(lines).toEqual([unpriced, ...transcriptionLines(drive)]);
    expect(lines.some((l) => /nothing is transcribed/.test(l.text))).toBe(false);
  });

  // Fails when a previous build's answer, which has no `untranscribed` and counts the files
  // an unpriced route never transcribes, is told those hours or the quota they pass.
  it("says only the unpriced warning of a previous build's answer", () => {
    expect(transcriptionLines({ ...drive, route: "unpriced", fits: false })).toEqual([unpriced]);
  });

  // Fails when a kind no file of which is transcribed is not warned of on a route that
  // transcribes the rest, or is warned of twice for one cause.
  it("warns once for each reason a kind is not transcribed", () => {
    const noRouteFor = (kinds: string) => ({
      text:
        `${kinds} files are not transcribed: no transcriber on this deployment takes them, so each is counted ` +
        "no_extractor. An operator adds a route for them (document_extractors_json).",
      warning: true,
    });
    const unpricedFor = (kinds: string) => ({
      text:
        `${kinds} files are not transcribed: the remote transcriber that takes them has no price ` +
        "(knowledge_stt_price_per_minute_usd), so each of their jobs ends stt_unpriced. A platform admin sets the price.",
      warning: true,
    });
    const hours = transcriptionLines(drive);
    expect(transcriptionLines({ ...drive, untranscribed: [{ kind: "video", reason: "no_route" }] })).toEqual([
      noRouteFor("Video"),
      ...hours,
    ]);
    // The kind named stands for the unpriced route's general warning.
    expect(
      transcriptionLines({ ...drive, route: "unpriced", untranscribed: [{ kind: "video", reason: "unpriced" }] }),
    ).toEqual([unpricedFor("Video"), ...hours]);
    const uncounted = { ...drive, files_counted: 0, route: "unpriced" as const };
    expect(
      transcriptionLines({
        ...uncounted,
        untranscribed: [
          { kind: "video", reason: "unpriced" },
          { kind: "audio", reason: "unpriced" },
        ],
      }),
    ).toEqual([unpricedFor("Audio and video")]);
    expect(
      transcriptionLines({
        ...uncounted,
        untranscribed: [
          { kind: "video", reason: "no_route" },
          { kind: "audio", reason: "unpriced" },
        ],
      }),
    ).toEqual([noRouteFor("Video"), unpricedFor("Audio")]);
    // On `none` every kind is named no_route: its one warning says so.
    expect(
      transcriptionLines({ ...drive, route: "none", untranscribed: [{ kind: "audio", reason: "no_route" }] }),
    ).toEqual([{ text: noRoute("audio or video file"), warning: true }]);
  });

  it("says the hours of an unread route and that its cost is not known", () => {
    const lines = transcriptionLines({ ...drive, route: "unread", estimated: true });
    expect(lines.map((l) => l.text)).toEqual([
      "About 2.0 h of audio to transcribe every 28 days; this namespace transcribes up to 1.0 h a day.",
      "First sync: about 2.0 h of audio, about 2 days at the daily quota.",
      "The transcriber could not be read just now, so its cost is not known.",
    ]);
    expect(lines.some((l) => l.warning)).toBe(false);
    expect(transcriptionLines(null)).toEqual([]);
    expect(transcriptionLines(undefined)).toEqual([]);
  });

  it("says a source that transcribes each file once projects its first sync alone", () => {
    const once = {
      ...drive,
      audio_hours_per_window: null,
      window_days: null,
      backfill_hours: 30,
      backfill_days_at_quota: 30,
      backfill_cost_usd: 10.8,
      route: "remote" as const,
    };
    expect(transcriptionLines(once)).toEqual([
      {
        text: "Each audio or video file is transcribed once, as it is new or changed; this namespace transcribes up to 1.0 h a day.",
        warning: false,
      },
      { text: "First sync: about 30.0 h of audio, about 30 days at the daily quota, about $10.80.", warning: false },
    ]);
    // A daily quota of 0 transcribes nothing: its line warns, though no window outruns it.
    expect(transcriptionLines({ ...once, daily_quota_hours: 0, backfill_days_at_quota: null })).toEqual([
      {
        text: "Each audio or video file is transcribed once, as it is new or changed; this namespace transcribes up to 0.0 h a day.",
        warning: false,
      },
      {
        text:
          "First sync: about 30.0 h of audio, about $10.80, and this namespace transcribes nothing until " +
          "knowledge_stt_daily_audio_seconds is raised.",
        warning: true,
      },
    ]);
  });

  it("says a recording source keeping the store's meeting transcripts counts at most its hours", () => {
    const kept = { ...drive, window_days: 30, backfill_days: 30, meeting_transcripts: true };
    const why =
      "These hours count meetings without a transcript file; one the store has a meeting transcript for is " +
      "written from it and not transcribed (transcripts: all).";
    expect(transcriptionLines(kept).map((l) => l.text)).toEqual([
      "At most 2.0 h of audio to transcribe every 30 days; this namespace transcribes up to 1.0 h a day.",
      "First backfill: at most 2.0 h of audio over the last 30 days, about 2 days at the daily quota.",
      why,
    ]);
    // A floor stays a floor: the line says why the meetings counted may be fewer.
    expect(transcriptionLines({ ...kept, cut: true }).map((l) => l.text)).toEqual([
      "At least 2.0 h of audio to transcribe every 30 days; this namespace transcribes up to 1.0 h a day.",
      "First backfill: at least 2.0 h of audio over the last 30 days, about 2 days at the daily quota.",
      why,
    ]);
    // Hours scaled from the people read are an estimate, neither a floor nor a ceiling.
    expect(transcriptionLines({ ...kept, estimated: true }).map((l) => l.text)).toEqual([
      "About 2.0 h of audio to transcribe every 30 days; this namespace transcribes up to 1.0 h a day.",
      "First backfill: about 2.0 h of audio over the last 30 days, about 2 days at the daily quota.",
      why,
    ]);
  });

  it("says when the projection could not be read", () => {
    expect(transcriptionLines(null, true)).toEqual([
      {
        text: "The audio and video this source transcribes could not be counted just now; a later dry run or check counts them.",
        warning: false,
      },
    ]);
  });
});

describe("retiredMessage", () => {
  it("says the documents stay, and that mirrored copies wait while sync is off", () => {
    expect(retiredMessage("d", 5, true, "namespace")).toBe("Retired d; its documents stay");
    expect(retiredMessage("d", 0, false, "mirrored")).toBe(
      "Retired d; its mirrored copies are queued for retirement once sync is on for this deployment",
    );
  });

  // Fails when an assigned source's withheld count reads as every copy removed.
  it("withholds an assigned source's count when the answer does", () => {
    expect(retiredMessage("d", null, true, "namespace", true)).toBe("Retired d; its copies are being removed");
    expect(retiredMessage("d", 0, true, "namespace", true)).toBe("Retired d; its copies are removed");
  });
});

describe("removedForGoodMessage", () => {
  // Fails when a mirrored source's withheld count is shown, or what the worker still
  // removes reads as done.
  it("says what is removed and withholds a mirror's count", () => {
    const out = { name: "d", documents_pending: 0 };
    expect(removedForGoodMessage("d", out)).toBe("Retired d; its documents are removed for good");
    expect(removedForGoodMessage("d", { ...out, documents_pending: 1 })).toBe(
      "Retired d; 1 document is still being removed for good",
    );
    expect(removedForGoodMessage("d", { ...out, documents_pending: 4 })).toBe(
      "Retired d; 4 documents are still being removed for good",
    );
    expect(removedForGoodMessage("d", { ...out, documents_withheld: true })).toBe(
      "Retired d; its copies are being removed for good",
    );
  });
});

describe("kind words", () => {
  it("names each served kind and its credential, and an unknown one by its wire name", () => {
    expect(kindLabel("gdrive")).toBe("Google Drive");
    expect(kindLabel("linear")).toBe("Linear");
    expect(kindLabel("notion")).toBe("Notion");
    expect(kindLabel("recording")).toBe("meeting transcripts");
    expect(kindLabel("github")).toBe("GitHub issues");
    expect(kindLabel("other")).toBe("other");
    expect(credentialLabel("github")).toMatch(/^GitHub App credential \(JSON: app_id, /);
    expect(credentialLabel("linear")).toMatch(/^Read-only API key/);
    expect(credentialLabel("notion")).toMatch(/^Integration token/);
    expect(credentialLabel("recording")).toMatch(/^Read-only credential/);
    expect(credentialLabel("other")).toMatch(/^Credential/);
  });
});

describe("connected source requests", () => {
  it("sends the selected links and own-account mode, without any credential or unrelated ID config", () => {
    const first = "https://drive.google.com/file/d/selected-file/view";
    const second = "https://docs.google.com/document/d/selected-doc/edit";
    const f: SourceForm = {
      ...emptySourceForm(),
      name: "selected",
      credentialMode: "connected",
      inputMode: "links",
      links: `${first}\n${second}\n${first}`,
      credential: "must-never-leave",
      folders: "unselected-folder",
    };
    expect(sourceFormProblems(f)).toEqual([]);
    const body = sourceAddBody("o", "col-library", f, true);
    expect(body).toEqual({
      org: "o",
      namespace: "col-library",
      name: "selected",
      kind: "gdrive",
      credential_mode: "connected",
      links: [first, second],
      include: ["docs", "slides", "pdf", "pptx"],
      dry_run: true,
    });
    expect(body).not.toHaveProperty("credential");
    expect(body).not.toHaveProperty("config");
    expect(sourceFormFingerprint(f)).not.toBe(sourceFormFingerprint({ ...f, links: second }));
    expect(sourceFormFingerprint(f)).not.toBe(sourceFormFingerprint({ ...f, credentialMode: "shared" }));
  });

  it("bounds content selection and leaves unsupported link resolution to Check", () => {
    const f: SourceForm = {
      ...emptySourceForm(),
      name: "selected",
      kind: "linear",
      credentialMode: "connected",
      inputMode: "links",
      links: "",
    };
    expect(sourceFormProblems(f)).toContain("Paste at least one content link.");
    expect(sourceFormProblems({ ...f, links: "http://linear.app/project" })).toContain(
      "Use complete https links, one per line.",
    );
    expect(
      sourceFormProblems({
        ...f,
        links: Array.from({ length: 21 }, (_, n) => `https://linear.app/project/${n}`).join("\n"),
      }),
    ).toContain("Use at most 20 links.");
  });
});

describe("detailsHidden", () => {
  it("reads a non-shared source answered with no items as withheld", () => {
    expect(detailsHidden({ credential_mode: "crawl", items: [] })).toBe(true);
    expect(detailsHidden({ credential_mode: "connected", items: [] })).toBe(true);
    expect(detailsHidden({ credential_mode: "later-mode", items: [] })).toBe(true);
    expect(detailsHidden({ credential_mode: "crawl", items: [{ type: "folder", id: "f" }] })).toBe(false);
    expect(detailsHidden({ credential_mode: "shared", items: [] })).toBe(false);
  });
});

// Fails when the Library column, the Add dialog's radios or the source card name one path
// two ways, or an acknowledged collection-wide source drops its readers or date.
describe("readerPolicyShort and pathWord", () => {
  const rule = (reader_policy: string, more: Record<string, unknown> = {}) => ({
    reader_policy,
    reason: "",
    ...more,
  });

  it("words each policy in the column's few words", () => {
    expect(readerPolicyShort(rule("source_permission_checked"))).toBe("Per item");
    expect(readerPolicyShort(rule("collection_wide"))).toBe("Collection-wide");
    expect(readerPolicyShort(rule("owner_only"))).toBe("Own account");
    expect(readerPolicyShort(rule("current_team_access"))).toBe("Own account");
    expect(readerPolicyShort(rule("presenters_listed"))).toBe("Observed");
    expect(readerPolicyShort(null)).toBe("—");
  });

  it("names an acknowledged collection-wide source's readers and date", () => {
    const at = "2026-12-01T09:30:00Z";
    expect(readerPolicyShort(rule("collection_wide", { reader_count: 12, acknowledged_at: at }))).toBe(
      `Collection-wide · 12 readers · acknowledged ${listTimeTitle(at)}`,
    );
    expect(readerPolicyShort(rule("collection_wide", { reader_count: 1, acknowledged_at: at }))).toBe(
      `Collection-wide · 1 reader · acknowledged ${listTimeTitle(at)}`,
    );
    expect(readerPolicyShort(rule("collection_wide", { reader_count: 12 }))).toBe("Collection-wide");
    expect(
      readerPolicyShort(rule("collection_wide", { reader_count: 12, acknowledged_at: at, public_grant: true })),
    ).toBe(`Collection-wide · public grant · acknowledged ${listTimeTitle(at)}`);
    expect(readerPolicyShort(rule("collection_wide", { public_grant: true }))).toBe("Collection-wide · public grant");
  });

  it("words every offer as the column words its policy", () => {
    for (const [access, policy] of Object.entries(PATH_POLICY))
      expect(pathWord({ access })).toBe(readerPolicyShort(rule(policy)));
    expect(pathWord({ access: "elsewhere" })).toBe("elsewhere");
  });

  it("states an observed source's rule", () => {
    expect(accessRuleWords({ reader_policy: "presenters_listed", reason: "" }, "collection")).toMatchObject({
      stated: true,
    });
  });

  it("names the readers and the roots a renewal acknowledges", () => {
    const exposure: SourceExposure = {
      roots: [{ id: "r1", title: "Handbook", kind: "space", items: 3 }],
      more_roots: 2,
      other: 0,
      counted: 3,
      complete: true,
    };
    const message = renewMessage(1, exposure);
    expect(message).toContain("1 reader now");
    expect(message).toContain("It exposes 3 roots: Handbook.");
    expect(renewMessage(4, null)).not.toContain("exposes");
  });

  it("names a mail source's mailboxes with the members its worker listed in full", () => {
    const exposure: SourceExposure = {
      roots: [
        { id: "help@acme.example.com", title: "", kind: "mailbox", items: 30, members: 12 },
        { id: "sales@acme.example.com", title: "", kind: "mailbox", items: 0, members: null },
      ],
      more_roots: 0,
      other: 0,
      counted: 30,
      complete: true,
    };
    expect(renewMessage(2, exposure)).toContain(
      "It exposes 2 mailboxes: help@acme.example.com (12 members); sales@acme.example.com.",
    );
  });
});

// Fails when the add sends the default path, which an older server names in ignored_args,
// or drops a narrower pick.
describe("the add's Who reads pick", () => {
  const form = (access: string) => ({ ...emptySourceForm(), name: "wiki", access });

  it("sends a pick only when it is not the collection", () => {
    for (const access of ["", "namespace"]) {
      expect(sourceAddBody("o", "code-x", form(access), false)).not.toHaveProperty("access");
      expect(sourceAddSent(form(access))).not.toContain("access");
    }
    for (const access of ["mirrored", "observed"]) {
      expect(sourceAddBody("o", "code-x", form(access), false)).toMatchObject({ access });
      expect(sourceAddSent(form(access))).toContain("access");
    }
  });

  it("keeps the check across a pick", () => {
    expect(sourceFormFingerprint(form("mirrored"))).toBe(sourceFormFingerprint(form("")));
  });
});

describe("accessRuleWords", () => {
  const NOUNS = ["collection", "namespace", "repository"] as const;
  const TOKEN =
    "An agent's or a service account's token reads as no person: it gets only what the provider shares with anyone.";

  it("words each policy, reason and limit for each noun", () => {
    for (const noun of NOUNS) {
      const policy = (reader_policy: string, reason = "") => accessRuleWords({ reader_policy, reason }, noun);
      expect(policy("collection_wide")).toMatchObject({
        stated: true,
        policy: `Everyone who can see this ${noun} can read the copies. The provider's permissions are not checked.`,
        token: "",
      });
      expect(policy("source_permission_checked")).toMatchObject({
        stated: true,
        policy: `Someone reads a copy only if they can see this ${noun} and the provider's permissions, as Loom last listed them, also admit them.`,
        token: TOKEN,
      });
      expect(policy("owner_only")).toMatchObject({
        stated: true,
        policy: `Only the source's owner reads the copies, whoever can see this ${noun}.`,
        token: TOKEN,
      });
      expect(policy("unavailable", "auth_off")).toMatchObject({
        stated: true,
        policy: "Nobody can read the copies while sign-in is off on this deployment.",
        token: "",
      });
      expect(policy("unavailable", "mirrored_sources_off")).toMatchObject({
        stated: true,
        policy:
          "Nobody can read the copies: permission-checked sources are turned off on this deployment, or not ready on every server yet.",
        token: "",
      });
      for (const reason of ["", "a_later_reason", "toString"]) {
        expect(policy("unavailable", reason)).toMatchObject({
          stated: true,
          policy: "Nobody can read the copies on this deployment for now.",
          token: "",
        });
      }
      // A collection is never called a namespace, nor a namespace a collection.
      for (const code of ["collection_wide", "source_permission_checked", "owner_only"]) {
        for (const other of NOUNS.filter((n) => n !== noun)) expect(policy(code).policy).not.toContain(other);
      }
    }
    const limits = ["groups_not_expanded", "selected_groups_only", "link_shares_not_read", "a_later_limit", "toString"];
    expect(accessRuleWords({ reader_policy: "source_permission_checked", limits }, "collection").limits).toEqual([
      "A file shared only with a group is shown to no one through that group.",
      "Only the groups this source selects, and the groups inside them, count.",
      "A file shared only by link is shown to no one through the link.",
      // Two limits it does not know share one line.
      "This server names a limit this dashboard does not know.",
    ]);
  });

  it("never words a missing, unstated or unknown policy as a known one", () => {
    for (const rule of [undefined, null, { reader_policy: "not_stated" }]) {
      expect(accessRuleWords(rule, "collection")).toEqual({
        stated: false,
        policy: "This server does not say who can read the copies.",
        limits: [],
        token: "",
        bound: "",
        recheck: "",
        copy: "",
        later: "",
      });
    }
    for (const code of ["", "a_later_policy", "Collection_wide", "toString", "__proto__"]) {
      expect(accessRuleWords({ reader_policy: code, reason: "auth_off" }, "collection")).toMatchObject({
        stated: false,
        policy: "This server states a rule this dashboard does not know.",
        token: "",
      });
    }
  });

  it("words a mirrored source's bound, and the cap that cuts a longer one", () => {
    const words = (permission_lag_bound_s?: number | null, capped?: boolean) =>
      accessRuleWords({ reader_policy: "source_permission_checked", permission_lag_bound_s, capped }, "namespace")
        .bound;
    expect(words(7200)).toBe("Each copy's access list is trusted for 2 hours after the worker read it.");
    expect(words(21_600, true)).toBe(
      "Each copy's access list is trusted for 6 hours after the worker read it: this deployment's cap. The source's own bound is longer and applies again once a platform admin raises the cap.",
    );
    // No bound: a source that is not a mirrored assignment, or a server that does not say.
    expect(words(null)).toBe("");
    expect(words(undefined, true)).toBe("");
  });

  it("words a source's recheck age in its largest whole unit, and nothing without one", () => {
    const words = (recheck_after_s?: number) =>
      accessRuleWords({ reader_policy: "source_permission_checked", recheck_after_s }, "namespace").recheck;
    expect(words(900)).toBe(
      "A copy whose access list is older than 15 minutes is checked with the source before it is shown, and held back when the source does not answer.",
    );
    expect(words(3600)).toContain("older than 1 hour is");
    // Not rounded to a unit that would read as no age at all.
    expect(words(90)).toContain("older than 90 seconds is");
    expect(words(0)).toBe("");
    expect(words(undefined)).toBe("");
  });

  it("says whether a copy is kept and whether later matches are imported only when the server answers", () => {
    const words = (stores_copy?: boolean | null, later_matches?: boolean | null) =>
      accessRuleWords({ reader_policy: "collection_wide", stores_copy, later_matches }, "namespace");
    expect(words(true, true)).toMatchObject({
      copy: "Loom keeps a copy of each document.",
      later: "Documents that match later are imported too.",
    });
    expect(words(false, false)).toMatchObject({
      copy: "Read from the provider when asked; no copy is kept.",
      later: "Only the files selected are imported.",
    });
    expect(words(null, null)).toMatchObject({ copy: "", later: "" });
    expect(words()).toMatchObject({ copy: "", later: "" });
    expect(words(true, null)).toMatchObject({ copy: "Loom keeps a copy of each document.", later: "" });
  });

  it("a live owner-only worker source's sentence does not mention copies", () => {
    for (const noun of NOUNS) {
      const live = accessRuleWords(
        { reader_policy: "owner_only", stores_copy: false, later_matches: false },
        noun,
        true,
      );
      expect(live).toEqual({
        stated: true,
        policy: `Only the source's owner reads it, whoever can see this ${noun}.`,
        limits: [],
        // A worker source has no permission listing for a token to read through.
        token: "",
        bound: "",
        recheck: "",
        copy: "Read from the provider when asked; no copy is kept.",
        later: "Only the selected resources; nothing is added later.",
      });
      // One that keeps a copy words the copies, as any owner-only source does.
      expect(accessRuleWords({ reader_policy: "owner_only", stores_copy: true }, noun, true)).toMatchObject({
        policy: `Only the source's owner reads the copies, whoever can see this ${noun}.`,
        token: "",
        copy: "Loom keeps a copy of each document.",
      });
    }
    // Without `worker` every sentence is the one any other source reads.
    expect(
      accessRuleWords({ reader_policy: "owner_only", stores_copy: false, later_matches: false }, "collection"),
    ).toMatchObject({
      policy: "Only the source's owner reads the copies, whoever can see this collection.",
      token: TOKEN,
      later: "Only the files selected are imported.",
    });
  });

  it("words team access and each reason a worker source is read by nobody", () => {
    for (const noun of NOUNS) {
      const policy = (reader_policy: string, reason = "") => accessRuleWords({ reader_policy, reason }, noun, true);
      expect(policy("current_team_access")).toMatchObject({
        stated: true,
        policy: `The source's owner reads it, and each member of this ${noun} who links their own account reads it through that account.`,
        token: "",
      });
      expect(policy("unavailable", "worker_copies_off").policy).toBe(
        "Nobody can read this source: an operator of this deployment has stored copies of worker sources turned off.",
      );
      expect(policy("unavailable", "worker_paused").policy).toBe("Nobody can read this source while it is paused.");
      // A live registration keeps no copy for the sentence to name.
      expect(policy("unavailable", "mirrored_sources_off").policy).toBe(
        "Nobody can read this source: permission-checked sources, which a live read also needs, are turned off on this deployment or not ready on every server yet.",
      );
      // A reason it does not know keeps the fallback, and a registration that does not
      // decode states no rule.
      expect(policy("unavailable", "a_later_reason").policy).toBe(
        "Nobody can read the copies on this deployment for now.",
      );
      expect(policy("not_stated")).toMatchObject({
        stated: false,
        policy: "This server does not say who can read the copies.",
        later: "",
      });
    }
  });
});

describe("workerModeWords", () => {
  const row = (
    worker: { mode: string; interval_seconds?: number | null } | null | undefined,
    stores_copy: boolean | null = null,
  ) =>
    workerModeWords({
      kind: "mcp",
      // A mode a later server writes is still a string on the wire.
      worker: worker as never,
      access_rule: { reader_policy: "owner_only", stores_copy },
    });

  it("words each mode, its interval and a copy the rule says is kept", () => {
    expect(row({ mode: "live" }, false)).toBe("read live");
    expect(row({ mode: "snapshot" }, true)).toBe("snapshot, copy stored");
    // The copy part is left out when the server does not say.
    expect(row({ mode: "snapshot" })).toBe("snapshot");
    expect(row({ mode: "selected_refresh", interval_seconds: 300 }, true)).toBe(
      "refreshed every 5 minutes, copy stored",
    );
    expect(row({ mode: "selected_refresh", interval_seconds: 86_400 })).toBe("refreshed every 1 day");
  });

  it("names an interval by its largest whole unit", () => {
    const every = (interval_seconds: number) => row({ mode: "selected_refresh", interval_seconds });
    expect(every(3600)).toBe("refreshed every 1 hour");
    expect(every(5400)).toBe("refreshed every 90 minutes");
    expect(every(60)).toBe("refreshed every 1 minute");
    expect(every(301)).toBe("refreshed every 301 seconds");
    // No interval answered: the mode alone.
    expect(row({ mode: "selected_refresh", interval_seconds: null }, true)).toBe("refreshed, copy stored");
  });

  it("prints nothing for a mode it does not know, a row with no registration, or another source", () => {
    expect(row({ mode: "a_later_mode" }, true)).toBe("");
    expect(row(null, true)).toBe("");
    expect(row(undefined, true)).toBe("");
    const worker = { mode: "live" } as const;
    expect(workerModeWords({ kind: "gdrive", worker })).toBe("");
    // An assigned source states who syncs it, not a registration's mode.
    expect(workerModeWords({ kind: "mcp", worker, worker_subject: "sa:fleet:scout", managed_by: "sa:host" })).toBe("");
  });
});

describe("evidenceWords", () => {
  const unowned = (mode: string, code: string | undefined, policy = "source_permission_checked") =>
    evidenceWords({
      credential_mode: mode,
      access_rule: { reader_policy: policy },
      owned_by_caller: false,
      permission_evidence: code,
      // An administrator may be shown no sync time: the words never read it.
      sync: sync({ last_synced_at: "" }),
    });
  const NOT_CURRENT = {
    badge: "Not current",
    text: "Nobody can read these copies now: no current listing of the provider's permissions vouches for them. A sync that completes its listing makes them current.",
  };

  it("evidence words answer for a source no person owns", () => {
    for (const mode of ["shared", "crawl"]) {
      expect(unowned(mode, "fresh")).toEqual({ badge: "", text: "Current." });
      expect(unowned(mode, "stale")).toEqual(NOT_CURRENT);
      expect(unowned(mode, "unknown")).toEqual({
        badge: "",
        text: "Not known. Open the source again in a moment.",
      });
      // A reader who is no administrator, and an older server: no row.
      expect(unowned(mode, "")).toBeNull();
      expect(unowned(mode, undefined)).toBeNull();
      // Only a source whose copies the provider's permissions decide has the state.
      for (const policy of ["collection_wide", "unavailable", "not_stated", "owner_only", ""])
        expect(unowned(mode, "fresh", policy)).toBeNull();
    }
    // A connected source keeps its own answers.
    expect(unowned("connected", "")).toEqual({ badge: "", text: "Shown to the source's owner." });
    expect(unowned("connected", "stale")?.text).toBe(
      "Not listed yet. Nobody can read the copies until the first sync completes.",
    );
    // A mode a later server writes has no row.
    expect(unowned("worker", "fresh")).toBeNull();
  });

  it("an unknown code for an unowned source never reads as current", () => {
    for (const mode of ["shared", "crawl"])
      for (const code of ["a_later_code", "FRESH", "fresh "]) {
        const words = unowned(mode, code);
        expect(words).toEqual({ badge: "", text: "Not known. Open the source again in a moment." });
        expect(words?.text).not.toContain(code.trim());
      }
  });
});

describe("outsideBound", () => {
  // Fails when a flag has another sentence than its own, or the empty word, a missing
  // field or a word of a newer server prints anything.
  it("each flag has its sentence", () => {
    expect(outsideBound({ outside_bound: "withhold" })).toBe(
      "Turns arrive less often than the bound: its copies will be withheld between turns.",
    );
    expect(outsideBound({ outside_bound: "delete" })).toBe(
      "Turns arrive less often than the bound: its copies will be deleted between turns.",
    );
    expect(outsideBound({ outside_bound: "" })).toBe("");
    expect(outsideBound({})).toBe("");
    expect(outsideBound({ outside_bound: "archive" })).toBe("");
  });

  // Fails when the row says turns are too rare and not by how much, prints an uneven
  // figure or a unit past its size ("60 minutes", "48 hours"), or names a gap the server
  // did not measure.
  it("the sentence names the measured gap when the server sends one", () => {
    const withheld = (verified_gap_seconds?: number) =>
      outsideBound({ outside_bound: "withhold", verified_gap_seconds });
    const every = (duration: string) =>
      `Turns arrive about every ${duration}, less often than the bound: its copies will be withheld between turns.`;
    expect(withheld(129_600)).toBe(every("36 hours"));
    expect(withheld(259_200)).toBe(every("3 days"));
    expect(withheld(3600)).toBe(every("1 hour"));
    expect(withheld(90)).toBe(every("2 minutes"));
    expect(withheld(20)).toBe(every("1 minute"));
    // The unit follows the rounded figure.
    expect(withheld(3570)).toBe(every("1 hour"));
    expect(withheld(172_799)).toBe(every("2 days"));
    expect(withheld(3569)).toBe(every("59 minutes"));
    expect(withheld(169_199)).toBe(every("47 hours"));
    expect(outsideBound({ outside_bound: "delete", verified_gap_seconds: 259_200 })).toBe(
      "Turns arrive about every 3 days, less often than the bound: its copies will be deleted between turns.",
    );
    // No figure, or zero: the sentence without one, for both flags.
    for (const verified_gap_seconds of [0, undefined]) {
      expect(withheld(verified_gap_seconds)).toBe(
        "Turns arrive less often than the bound: its copies will be withheld between turns.",
      );
      expect(outsideBound({ outside_bound: "delete", verified_gap_seconds })).toBe(
        "Turns arrive less often than the bound: its copies will be deleted between turns.",
      );
    }
    // A gap alone flags nothing.
    expect(outsideBound({ outside_bound: "", verified_gap_seconds: 259_200 })).toBe("");
  });
});

describe("sourceActions", () => {
  const registered = {
    kind: "mcp",
    worker_subject: "",
    managed_by: "",
    owned_by_caller: false,
    paused: false,
    worker: { mode: "selected_refresh" as const, interval_seconds: 900, resource_count: 2 },
    sync: sync(),
  };
  const assigned = { ...registered, worker: null, worker_subject: "sa:fleet:scout", managed_by: "sa:host-control" };
  const reader: SourceCaller = { subject: "rae", admin: false, writer: false, orgAdmin: false, closed: false };
  const writer = { ...reader, writer: true };
  const admin = { ...writer, admin: true };
  const registrant = { ...writer, subject: "sa:host-control" };
  const orgAdmin = { ...reader, orgAdmin: true };
  const names = (...args: Parameters<typeof sourceActions>) => sourceActions(...args).map((item) => item.action);

  // Fails when a caller is offered an item the server refuses them, or loses one it serves.
  it("the actions offered follow the kind and the caller", () => {
    const owned = { ...registered, owned_by_caller: true };
    // A registration: its owner with the writer role and the place's administrator.
    expect(names(owned, writer)).toEqual(["pause", "sync", "retire"]);
    expect(names(registered, admin)).toEqual(["pause", "sync", "retire"]);
    expect(names({ ...owned, paused: true }, writer)).toEqual(["resume", "sync", "retire"]);
    // A live registration stores nothing to refresh.
    expect(names({ ...owned, worker: { mode: "live" } }, writer)).toEqual(["pause", "retire"]);
    // An owner without the writer role is refused by the server, and so is another writer.
    expect(names(owned, reader)).toEqual([]);
    expect(names(registered, writer)).toEqual([]);
    expect(names(registered, registrant)).toEqual([]);
    expect(names(registered, orgAdmin)).toEqual([]);
    expect(names(registered, reader)).toEqual([]);
    // A worker row the server reads as neither kind carries no `worker` block: the server
    // refuses its pause and its refresh, and removes it.
    expect(names({ ...registered, worker: null }, admin)).toEqual(["retire"]);
    // An assigned source: the subject that assigned it retires it, pauses it with the
    // writer role, and edits and resumes it with the admin role; any writer asks for a
    // sync, and a platform admin retires only.
    expect(names(assigned, registrant)).toEqual(["pause", "sync", "retire"]);
    expect(names({ ...assigned, paused: true }, registrant)).toEqual(["sync", "retire"]);
    expect(names({ ...assigned, paused: true }, { ...registrant, admin: true })).toEqual([
      "edit-assignment",
      "resume",
      "sync",
      "retire",
    ]);
    expect(names(assigned, { ...registrant, writer: false })).toEqual(["retire"]);
    expect(names(assigned, admin)).toEqual(["sync"]);
    expect(names(assigned, writer)).toEqual(["sync"]);
    expect(names(assigned, orgAdmin)).toEqual(["retire"]);
    expect(names(assigned, reader)).toEqual([]);
    // The server's flag decides the owner: an assigned source has none.
    expect(names({ ...assigned, owned_by_caller: true }, writer)).toEqual(["sync"]);
    // A source that is no worker source is not this function's.
    expect(names({ ...registered, kind: "gdrive" }, admin)).toEqual([]);
  });

  // Fails when a place that refuses a pause and a sync still offers them, or drops Retire.
  it("a closed place offers Retire alone", () => {
    const closed = { closed: true };
    expect(names({ ...registered, owned_by_caller: true }, { ...writer, ...closed })).toEqual(["retire"]);
    expect(names(registered, { ...admin, ...closed })).toEqual(["retire"]);
    expect(names(assigned, { ...registrant, ...closed })).toEqual(["retire"]);
    expect(names(assigned, { ...orgAdmin, ...closed })).toEqual(["retire"]);
    expect(names(assigned, { ...writer, ...closed })).toEqual([]);
    expect(names(registered, { ...writer, ...closed })).toEqual([]);
  });

  // Fails when a server that pauses no source is asked to pause or refresh one.
  it("an entry without the paused field offers no pause and no refresh of a registered source", () => {
    const { paused: _paused, ...older } = registered;
    expect(names({ ...older, owned_by_caller: true }, writer)).toEqual(["retire"]);
    expect(names(older, admin)).toEqual(["retire"]);
    // An assigned source keeps the sync any writer could already ask for.
    const { paused: _held, ...olderAssigned } = assigned;
    expect(names(olderAssigned, registrant)).toEqual(["sync", "retire"]);
    expect(names(olderAssigned, writer)).toEqual(["sync"]);
  });

  // Fails when a caller the server would answer `denied` (an administrator who is not the
  // owner, an owner without the writer role) is offered the edit, when an entry of a server
  // that replaces no selection offers it, or when a closed place does.
  it("edit selection is offered to the owner alone, and only when the entry carries the source id", () => {
    const id = "0b9d7c1e-5a55-4a0e-9a53-6f0f4d1f3c11";
    const held = { ...registered, worker: { ...registered.worker, source_id: id } };
    const owned = { ...held, owned_by_caller: true };
    expect(names(owned, writer)).toEqual(["edit-selection", "pause", "sync", "retire"]);
    // A paused registration keeps its flag through a replacement.
    expect(names({ ...owned, paused: true }, writer)).toEqual(["edit-selection", "resume", "sync", "retire"]);
    // The owner who is also the place's administrator.
    expect(names(owned, admin)).toEqual(["edit-selection", "pause", "sync", "retire"]);
    // An administrator who is not the owner manages the source and does not edit it.
    expect(names(held, admin)).toEqual(["pause", "sync", "retire"]);
    expect(names(owned, reader)).toEqual([]);
    expect(names(held, writer)).toEqual([]);
    // No id on the entry: the server that answered replaces no selection.
    expect(names({ ...registered, owned_by_caller: true }, writer)).toEqual(["pause", "sync", "retire"]);
    expect(names({ ...owned, worker: { ...registered.worker, source_id: null } }, writer)).toEqual([
      "pause",
      "sync",
      "retire",
    ]);
    expect(names(owned, { ...writer, closed: true })).toEqual(["retire"]);
    // An assigned source has no selection to replace, whatever its entry carries.
    expect(names({ ...assigned, owned_by_caller: true, worker: held.worker }, registrant)).toEqual([
      "pause",
      "sync",
      "retire",
    ]);
  });

  // Fails when a caller the server refuses (anyone but the subject that assigned the source,
  // or that subject without the admin role the assignment asks) is offered the edit, when a
  // closed place offers it, or when it is not the menu's first item.
  it("edit is offered to the registrant only", () => {
    const assigner = { ...admin, subject: "sa:host-control" };
    expect(names(assigned, assigner)).toEqual(["edit-assignment", "pause", "sync", "retire"]);
    expect(names({ ...assigned, paused: true }, assigner)).toEqual(["edit-assignment", "resume", "sync", "retire"]);
    // An entry of a server that pauses no source still names who manages it.
    const { paused: _paused, ...older } = assigned;
    expect(names(older, assigner)).toEqual(["edit-assignment", "sync", "retire"]);
    // A writer, the place's administrator and a platform admin who did not assign it.
    expect(names(assigned, writer)).toEqual(["sync"]);
    expect(names(assigned, admin)).toEqual(["sync"]);
    expect(names(assigned, { ...admin, orgAdmin: true })).toEqual(["sync", "retire"]);
    // The assignment asks the admin role of the subject that assigned it too.
    expect(names(assigned, registrant)).not.toContain("edit-assignment");
    // A caller with no subject matches no entry.
    expect(names(assigned, { ...admin, subject: undefined })).toEqual(["sync"]);
    // A closed place takes no assignment.
    expect(names(assigned, { ...assigner, closed: true })).toEqual(["retire"]);
    // A registration is not assigned: its owner edits its selection.
    expect(names({ ...registered, owned_by_caller: true }, assigner)).not.toContain("edit-assignment");
  });

  // Fails when a paused source's Sync now is offered with no reason, when the reason of a
  // withdrawn source is lost to the pause, or when a source that is not paused carries one.
  it("sync now on a paused source carries its reason, after a withdrawn one's", () => {
    const syncItem = (...args: Parameters<typeof sourceActions>) =>
      sourceActions(...args).find((item) => item.action === "sync");
    expect(syncItem({ ...assigned, paused: true }, writer)).toEqual({
      action: "sync",
      reason: "Paused by sa:host-control",
    });
    expect(syncItem({ ...registered, paused: true }, admin)).toEqual({ action: "sync", reason: "Paused" });
    const withdrawn = "Access was withdrawn at the provider. Assign the source again to sync it.";
    expect(syncItem({ ...assigned, paused: true, sync: sync({ status: "revoked" }) }, writer)?.reason).toBe(withdrawn);
    expect(syncItem({ ...assigned, sync: sync({ status: "revoked" }) }, writer)?.reason).toBe(withdrawn);
    expect(syncItem(assigned, writer)).toEqual({ action: "sync" });
    expect(syncItem(registered, admin)).toEqual({ action: "sync" });
  });

  // Fails when a held source offers no way to accept the loss, offers it usable to a caller
  // the server refuses, hides it from a reader, or lists it for a source that holds nothing.
  it("accept the loss is listed only while a retirement is held, with a reason for everyone but the registrant and a platform admin", () => {
    const held = { ...assigned, sync: sync({ status: "ok", absent_held: 12, copies: 40 }) };
    const only = "Only sa:host-control, who assigned this source, or an org admin can accept the loss.";
    expect(acceptAbsentOnly("sa:host-control")).toBe(only);
    expect(sourceActions(held, registrant)).toEqual([
      { action: "pause" },
      { action: "sync" },
      { action: "accept-absent" },
      { action: "retire" },
    ]);
    expect(sourceActions(held, orgAdmin)).toEqual([{ action: "accept-absent" }, { action: "retire" }]);
    expect(sourceActions(held, writer)).toEqual([{ action: "sync" }, { action: "accept-absent", reason: only }]);
    expect(sourceActions(held, admin)).toEqual([{ action: "sync" }, { action: "accept-absent", reason: only }]);
    expect(sourceActions(held, reader)).toEqual([{ action: "accept-absent", reason: only }]);
    // Not held, and a server that sends no field: no item for any of them.
    const settled = { ...assigned, sync: sync({ status: "ok", absent_held: 0, copies: 0 }) };
    for (const source of [settled, assigned])
      for (const caller of [registrant, orgAdmin, writer, reader])
        expect(names(source, caller)).not.toContain("accept-absent");
    // A source worker's registration holds no retirement, whatever its entry carries.
    const registration = { ...registered, owned_by_caller: true, sync: held.sync };
    expect(names(registration, writer)).toEqual(["pause", "sync", "retire"]);
    expect(names({ ...registered, sync: held.sync }, reader)).toEqual([]);
    expect(names({ ...held, kind: "gdrive" }, registrant)).toEqual([]);
    // A closed place keeps Retire alone.
    expect(names(held, { ...registrant, closed: true })).toEqual(["retire"]);
    expect(names(held, { ...reader, closed: true })).toEqual([]);
    // Withheld counts read 0 and may hide a held retirement: those the server lets accept
    // the loss are offered it, with the registrant's own reasons, and no one else is.
    const withheld = { ...settled, access: "namespace", counts_withheld: true };
    expect(names(withheld, registrant)).toEqual(["pause", "sync", "accept-absent", "retire"]);
    expect(names(withheld, orgAdmin)).toEqual(["accept-absent", "retire"]);
    for (const caller of [writer, admin, reader]) expect(names(withheld, caller)).not.toContain("accept-absent");
    expect(names({ ...withheld, access: "mirrored" }, registrant)).not.toContain("accept-absent");
    // The registrant's own reasons: a pause, and before it a withdrawn access.
    const accept = (...args: Parameters<typeof sourceActions>) =>
      sourceActions(...args).find((item) => item.action === "accept-absent");
    expect(accept({ ...held, paused: true }, registrant)).toEqual({
      action: "accept-absent",
      reason: "Paused by sa:host-control",
    });
    expect(accept({ ...held, paused: true }, orgAdmin)?.reason).toBe("Paused by sa:host-control");
    expect(accept({ ...held, sync: { ...held.sync, status: "revoked" } }, registrant)?.reason).toBe(
      "Access was withdrawn at the provider. Assign the source again to sync it.",
    );
    // A caller the server refuses keeps the one reason, paused or not.
    expect(accept({ ...held, paused: true }, writer)?.reason).toBe(only);
  });

  /** A live registration its owner shares with the team, as every reader is answered it. */
  const team = {
    ...registered,
    worker: { mode: "live" as const, resource_count: 2 },
    access_rule: { reader_policy: "current_team_access", stores_copy: false },
  };

  // Fails when a member is offered no way to read a shared source or to stop, when the
  // entry of a server that sends no owner flag offers none, or when the owner, who reads
  // through the registration's own account, is offered a link.
  it("a team source offers a member who does not own it the link and the unlink, and its owner neither", () => {
    expect(names(team, reader)).toEqual(["link", "unlink"]);
    expect(names(team, writer)).toEqual(["link", "unlink"]);
    const { owned_by_caller: _owned, ...unsaid } = team;
    expect(names(unsaid, reader)).toEqual(["link", "unlink"]);
    expect(names({ ...team, owned_by_caller: true }, writer)).toEqual(["pause", "retire"]);
    expect(names({ ...team, owned_by_caller: true }, reader)).toEqual([]);
  });

  // Fails when a paused team source, whose entry states `unavailable`, is offered a link
  // or an unlink.
  it("a paused team source, as the server answers it, lists none of the three", () => {
    const paused = {
      ...team,
      paused: true,
      access_rule: { reader_policy: "unavailable", reason: "worker_paused", stores_copy: false },
    };
    expect(names(paused, reader)).toEqual([]);
    expect(names(paused, admin)).toEqual(["resume", "retire"]);
  });

  // Fails when a place that takes no new source offers a link, or keeps a member or an
  // administrator from ending one.
  it("a place that takes no new source lists the unlinks and no link", () => {
    expect(names(team, { ...reader, closed: true })).toEqual(["unlink"]);
    expect(names(team, { ...admin, closed: true })).toEqual(["unlink", "unlink-reader", "retire"]);
    expect(names({ ...team, owned_by_caller: true }, { ...admin, closed: true })).toEqual(["unlink-reader", "retire"]);
  });

  // Fails when an administrator cannot end one reader's link, when a writer who is not one
  // is offered it, or when the three are not listed before Retire.
  it("an administrator is also offered a reader's unlink, the owner included", () => {
    expect(names(team, admin)).toEqual(["pause", "link", "unlink", "unlink-reader", "retire"]);
    expect(names({ ...team, owned_by_caller: true }, admin)).toEqual(["pause", "unlink-reader", "retire"]);
    expect(names(team, orgAdmin)).toEqual(["link", "unlink"]);
  });

  // Fails when a source no member can link is offered a link the server answers `denied`.
  it("a live source that is not shared, and a source that keeps copies, offer none of the three", () => {
    const own = { ...team, access_rule: { reader_policy: "owner_only", stores_copy: false } };
    expect(names(own, reader)).toEqual([]);
    expect(names(own, admin)).toEqual(["pause", "retire"]);
    expect(names({ ...team, access_rule: null }, admin)).toEqual(["pause", "retire"]);
    expect(names({ ...registered, access_rule: team.access_rule }, reader)).toEqual([]);
    expect(names({ ...registered, access_rule: team.access_rule }, admin)).toEqual(["pause", "sync", "retire"]);
    // An assigned source is read by every reader of its place, whatever its entry carries.
    expect(names({ ...assigned, worker: team.worker, access_rule: team.access_rule }, reader)).toEqual([]);
    expect(names({ ...team, kind: "gdrive" }, admin)).toEqual([]);
  });
});

describe("copiesWords", () => {
  // Fails when a word reads as another's sentence, when an answer without a word claims
  // anything about the copies, or when a word of a later server is dropped.
  it("each copies word has its sentence, and an unknown word is shown as sent", () => {
    expect(copiesWords({ copies: "kept" })).toBe("Stored copies are kept.");
    expect(copiesWords({ copies: "kept" }, "pause")).toBe(
      "Stored copies are kept. They are not served while it is paused.",
    );
    expect(copiesWords({ copies: "kept" }, "resume")).toBe("Stored copies are kept.");
    const times = { copies_withheld_at: "2030-01-02T00:00:00+00:00", copies_delete_at: "2030-01-09T00:00:00+00:00" };
    expect(copiesWords({ copies: "expiring", ...times }, "pause")).toBe(
      "Its copies are withheld after Jan 2, 2030, 00:00 UTC and deleted on Jan 9, 2030, 00:00 UTC unless it is resumed and verified.",
    );
    expect(copiesWords({ copies: "retiring" })).toBe("Its stored copies will be removed.");
    expect(copiesWords({ copies: "purging" })).toBe("Its copies are being deleted for good.");
    expect(copiesWords({ copies: "none" }, "pause")).toBe("No copy you can read is stored for this source.");
    expect(copiesWords({ copies: "" }, "pause")).toBe("");
    expect(copiesWords({})).toBe("");
    expect(copiesWords({ copies: "archived" })).toBe("archived");
    expect(copiesWords({ copies: "constructor" })).toBe("constructor");
  });
});

describe("syncRequestWords", () => {
  // Fails when a worker source's request is said to start at the sync worker's pass.
  it("words a worker source's request by its kind", () => {
    const out = { enabled: true, starts_after: "" };
    expect(syncRequestWords(out, "registered")).toBe("Requested. It is read again at its next turn.");
    expect(syncRequestWords(out, "assigned")).toBe("Requested. Its worker starts it at its next check.");
    expect(syncRequestWords(out)).toBe("Requested. It starts at the next scheduled pass.");
    // A registration's request also waits for the switch that keeps worker copies.
    expect(syncRequestWords({ ...out, enabled: false }, "registered")).toBe(
      "Requested. Nothing runs until sync and stored worker copies are on for this deployment.",
    );
    expect(syncRequestWords({ ...out, enabled: false })).toBe(
      "Requested. Sync is off on this deployment: nothing runs until it is on.",
    );
  });
});

describe("capabilityWord", () => {
  // Fails when a word reads as another, when a value the dashboard cannot place (a later
  // server's word, an absent key, a word that names an object member) reads as support, or
  // when the panel's rows change their order.
  it("each capability word has its text and an unknown one reads Not known", () => {
    expect(capabilityWord("supported")).toEqual({ text: "Yes", tone: "ok" });
    expect(capabilityWord("unsupported")).toEqual({ text: "No", tone: "muted" });
    expect(capabilityWord("unknown")).toEqual({ text: "Not known", tone: "muted" });
    for (const value of ["partial", "Supported", "toString", "", null, undefined, true, 1])
      expect(capabilityWord(value)).toEqual({ text: "Not known", tone: "muted" });
    expect(CAPABILITY_ROWS.map((row) => row.key)).toEqual([
      "listing",
      "search",
      "revisions",
      "subscriptions",
      "list_changes",
      "complete_enumeration",
      "removal_evidence",
      "document_permissions",
    ]);
    for (const row of CAPABILITY_ROWS) {
      expect(row.label).not.toBe("");
      expect(row.sentence.endsWith(".")).toBe(true);
    }
  });
});

describe("a source's exclusion list", () => {
  const shared = { kind: "gdrive", credential_mode: "shared", access: "namespace" };
  const assigned = {
    kind: "mcp",
    credential_mode: "worker",
    access: "namespace",
    worker_subject: "sa:docs-sync",
    managed_by: "sa:host-control",
  };
  const reader: SourceCaller = { subject: "rae", admin: false, writer: false, orgAdmin: false, closed: false };

  // Fails when a source the server refuses the op for is offered a list (a mirrored
  // source, another person's connected one, a source worker's registration), or when one
  // of the two kinds that keep a list is offered none.
  it("only a source whose copies live in the namespace has an exclusion list", () => {
    expect(hasExclusionList(assigned)).toBe(true);
    expect(hasExclusionList(shared)).toBe(true);
    expect(hasExclusionList({ ...shared, access: "mirrored" })).toBe(false);
    expect(hasExclusionList({ ...shared, credential_mode: "connected", access: "mirrored" })).toBe(false);
    expect(hasExclusionList({ ...shared, credential_mode: "connected" })).toBe(false);
    // A source worker's registration, whichever marker the row carries.
    expect(hasExclusionList({ kind: "mcp", credential_mode: "worker", access: "namespace" })).toBe(false);
    expect(hasExclusionList({ ...shared, kind: "mcp" })).toBe(false);
  });

  // Fails when a caller the server refuses is offered the buttons with no reason, when
  // the subject that assigned the source or an org admin is told they cannot, or when
  // a namespace's administrator is taken for an assigned source's manager.
  it("only the source's manager changes its list, and everyone else is told who can", () => {
    const only = "Only sa:host-control, who assigned this source, or an org admin can change what it excludes.";
    expect(exclusionRefusal(assigned, { ...reader, subject: "sa:host-control" }, "namespace")).toBeNull();
    expect(exclusionRefusal(assigned, { ...reader, orgAdmin: true }, "namespace")).toBeNull();
    expect(exclusionRefusal(assigned, { ...reader, admin: true, writer: true }, "namespace")).toBe(only);
    expect(exclusionRefusal(assigned, reader, "namespace")).toBe(only);
    // A caller with no subject is never the one an empty `managed_by` would name.
    expect(exclusionRefusal(assigned, { ...reader, subject: undefined }, "namespace")).toBe(only);
    expect(exclusionRefusal(shared, { ...reader, admin: true, writer: true }, "namespace")).toBeNull();
    for (const noun of ["namespace", "collection", "repository"] as const)
      expect(exclusionRefusal(shared, { ...reader, writer: true }, noun)).toBe(
        `Only an administrator of this ${noun} can change what its sources exclude.`,
      );
  });

  // Fails when a source that excludes nothing, or one a server a release behind answers,
  // prints a count.
  it("the row counts its exclusions only above zero", () => {
    expect(excludedWords(3)).toBe("3 excluded");
    expect(excludedWords(1)).toBe("1 excluded");
    expect(excludedWords(0)).toBe("");
    expect(excludedWords(undefined)).toBe("");
  });

  // Fails when a document a person tagged `source:` by hand is offered an exclusion, or
  // when a copy names the wrong source.
  it("a document names its source only with both tags", () => {
    expect(sourceOfTags(["team", "source:notes", "source-kind:design_doc"])).toBe("notes");
    expect(sourceOfTags(["source:notes"])).toBe("");
    expect(sourceOfTags(["source-kind:design_doc", "team"])).toBe("");
    expect(sourceOfTags(["source:notes", "source:decks", "source-kind:design_doc"])).toBe("notes");
    expect(sourceOfTags([])).toBe("");
    expect(sourceOfTags(undefined)).toBe("");
  });

  // Fails when a list the server cannot read is taken for an empty one: an assigned source
  // says so by its reason, a source Loom reads itself by its last turn's error.
  it("an unreadable list is read from the reason or the error", () => {
    expect(exclusionsUnreadable(sync({ status: "blocked", reason: "exclusions_unreadable" }))).toBe(true);
    expect(exclusionsUnreadable(sync({ status: "failed", error: "exclusions_unreadable" }))).toBe(true);
    expect(exclusionsUnreadable(sync({ status: "failed", error: "exclusions_unreadable: row 3" }))).toBe(false);
    expect(exclusionsUnreadable(sync({ status: "blocked", reason: "server_off" }))).toBe(false);
    expect(exclusionsUnreadable(sync())).toBe(false);
  });
});

describe("an assignment typed in Add a source", () => {
  // Fails when the form opens on a container, without the server's default limit, or
  // paused: a source saved from an untouched form would then not be the one the server
  // makes by default.
  it("an empty assignment draft selects documents, limits to 2,000 and does not start paused", () => {
    expect(emptyAssignmentDraft()).toEqual({
      workerSubject: "",
      reader: "",
      ref: "",
      generation: "",
      profileDigest: "",
      selection: "selected",
      documents: "",
      container: "",
      changedSince: false,
      maxDocuments: "2000",
      paused: false,
      access: "namespace",
      upstreamRights: "",
      trust: "",
      trustUnit: "hours",
      ownerWebhook: "",
      derived: false,
    });
  });
});

describe("an observed source's presenters", () => {
  // Fails when a count of nobody is shown, or the cadence and requests line is dropped.
  it("words the counts it has and always the cadence", () => {
    expect(
      observedLines({
        presenters: 12,
        stale: 2,
        waiting: 1,
        in_progress: 3,
        cadence_s: 1800,
        smallest_cadence_s: 900,
        listing_requests_per_day: 4800,
      }),
    ).toEqual([
      "12 people presenting their own account",
      "3 still on their first listing",
      "2 past the listing bound: they read nothing until their next listing",
      "1 person waiting until the source's rate can list them",
      "Each listed every 30 minutes (the rate meets 15 minutes at the least) · about 4,800 listing requests a day",
    ]);
    expect(
      observedLines({
        presenters: 1,
        stale: 0,
        waiting: 0,
        in_progress: 0,
        cadence_s: 3600,
        smallest_cadence_s: 900,
        listing_requests_per_day: 24,
      }),
    ).toEqual([
      "1 person presenting their own account",
      "Each listed every 1 hour (the rate meets 15 minutes at the least) · about 24 listing requests a day",
    ]);
  });
});

describe("a bound in words", () => {
  // Fails when a whole number of hours reads in minutes, or a part of an hour in hours.
  it("words whole hours in hours and the rest in minutes", () => {
    expect(durationWords(3600)).toBe("1 hour");
    expect(durationWords(604_800)).toBe("168 hours");
    expect(durationWords(600)).toBe("10 minutes");
    expect(durationWords(5400)).toBe("90 minutes");
  });
});

describe("a source's retention in words", () => {
  const W = {
    documents: 214,
    by_type: { meeting_transcript: 200, other_document: 14 },
    decisions_deleted: 1,
    restorable: false as const,
    decisions_kept: 1,
    decisions_exact: true,
    documents_on_hold: 1,
    unknown_time: 1,
    as_of: "",
    expires_at: "",
    preview_sha256: "x",
  };

  // Fails when a kind's days field is worded as another kind's.
  it("words the days field by kind and scope", () => {
    expect(retentionSentence("recording", "")).toEqual({
      lead: "Delete meeting transcripts",
      tail: "days after the meeting",
    });
    expect(retentionSentence("slack", "")).toEqual({ lead: "Delete threads", tail: "days after their last message" });
    expect(retentionSentence("gdrive", "discussions").lead).toBe("Delete meeting transcripts");
    expect(retentionSentence("gdrive", "all").lead).toBe("Delete documents");
    expect(retentionSentence("notion", "all")).toEqual({
      lead: "Delete documents",
      tail: "days after the document's last change",
    });
    expect(retentionSentence("github", "all")).toEqual({
      lead: "Delete issues",
      tail: "days after the issue's last change",
    });
  });

  // Fails when several item types are not counted apart, a count of 1 reads as plural, or
  // a lower bound reads as exact.
  it("counts what a preview deletes and keeps", () => {
    expect(previewSentences(W, "gdrive", "all", 1)).toEqual([
      "214 documents (200 meeting transcripts, 14 documents) are older than 1 day. They and 1 decision mined only from them will be deleted 1 hour after you confirm, and cannot be restored. Until then, Cancel on the source's row stops it.",
      "1 decision a person kept (pinned, confirmed, edited or with an outcome) stays, with its quotes from these documents, and is marked 'Source gone'.",
      "1 document is on legal hold and will be deleted when the hold is released.",
      "1 document has no date and is kept.",
    ]);
    const one = { ...W, documents: 1, by_type: { meeting_transcript: 1 }, decisions_deleted: 0, decisions_kept: 0 };
    expect(previewSentences({ ...one, documents_on_hold: 0, unknown_time: 0 }, "recording", "", 30)).toEqual([
      "1 meeting transcript is older than 30 days. It will be deleted 1 hour after you confirm, and cannot be restored. Until then, Cancel on the source's row stops it.",
    ]);
    expect(previewDeletes({ ...W, documents: 0, documents_on_hold: 2 })).toBe(true);
    expect(previewDeletes({ ...W, documents: 0, documents_on_hold: 0 })).toBe(false);
  });

  // Fails when a chat thread that loses its older messages goes unsaid, reads as kept, or
  // is saved without the typed confirm and the hour its deletion waits.
  it("says which chat threads lose their older messages", () => {
    const quiet = { ...W, documents: 0, by_type: {}, decisions_deleted: 0, decisions_kept: 0 };
    const none = { ...quiet, documents_on_hold: 0, unknown_time: 0 };
    expect(previewSentences({ ...none, shortened: 1 }, "slack", "", 30)).toEqual([
      "1 thread keeps its newer messages. Its messages older than 30 days will be deleted 1 hour after you confirm, from every earlier version too, and cannot be restored. Until then, Cancel on the source's row stops it.",
    ]);
    const days = { ...none, documents: 2, by_type: { slack_thread: 2 }, shortened: 3 };
    expect(previewSentences(days, "slack", "", 1)[1]).toBe(
      "3 threads keep their newer messages. Their messages older than 1 day will be deleted 1 hour after you confirm, from every earlier version too, and cannot be restored.",
    );
    expect(previewSentences({ ...none, shortened: 0 }, "slack", "", 30)).toEqual([]);
    expect(previewDeletes({ ...none, shortened: 3 })).toBe(true);
    expect(previewDeletes({ ...none, shortened: 0 })).toBe(false);
    // A held thread loses them at the release: said, and confirmed like a held document.
    expect(previewSentences({ ...none, shortened_on_hold: 2 }, "slack", "", 30)).toEqual([
      "2 threads on legal hold lose their messages older than 30 days when the hold is released.",
    ]);
    expect(previewDeletes({ ...none, shortened_on_hold: 1 })).toBe(true);
    const change = { id: "pc_2", cause: "retention", deletes_at: "2999-01-01T00:00:00Z", documents: 0, by_type: {} };
    expect(retentionSavedToast(30, change, "slack", 3)).toMatch(
      /^Retention set to 30 days\. Older messages of 3 threads will be deleted on .+\. Until then, Cancel on the source's row stops it\.$/,
    );
  });

  // Fails when a preview whose counts are withheld reads as deleting nothing, prints a
  // count, or is saved without the typed confirm the server asks of it.
  it("says a withheld preview deletes what it reaches and asks for the confirm", () => {
    const counts = ["documents", "by_type", "decisions_deleted", "decisions_kept", "decisions_exact"] as const;
    const withheld = {
      ...W,
      ...Object.fromEntries(counts.map((k) => [k, null])),
      documents_on_hold: null,
      unknown_time: null,
      counts_withheld: true,
    };
    expect(previewSentences(withheld, "gdrive", "all", 30)).toEqual([
      "Your labels may hide documents of this namespace, so no count is shown. Everything older than 30 days, including what you cannot read, will be deleted 1 hour after you confirm, and cannot be restored. Until then, Cancel on the source's row stops it.",
    ]);
    expect(previewSentences(withheld, "recording", "all", 0, true)[0]).toContain(
      "Every transcript Zoom deleted, including what you cannot read,",
    );
    expect(previewDeletes(withheld)).toBe(true);
  });

  // Fails when a change whose counts the server withholds reads as "0 documents will be
  // deleted", or a change it answered no preview of claims no document is past it.
  it("words a withheld change by what it reaches, with no count", () => {
    const change = { id: "pc_3", deletes_at: "2999-01-01T00:00:00Z", documents: null, by_type: null };
    expect(retentionSavedToast(30, { ...change, cause: "retention" }, "recording")).toMatch(
      /^Retention set to 30 days\. The documents past retention will be deleted on .+\. Until then, Cancel on the source's row stops it\.$/,
    );
    expect(waitingLine({ ...change, cause: "retention" }, "slack")).toMatch(
      /^A deletion is pending: the documents past retention will be deleted on /,
    );
    expect(pendingWhat({ ...change, cause: "store_check" })).toBe("the transcripts Zoom deleted");
    expect(pendingWhat({ ...change, cause: "rule:r_14" })).toBe("the stored items it matches");
    expect(retireRetentionLines(30, [{ ...change, cause: "retention" }])).toEqual([
      "Its retention ends with it: the documents you keep stay until someone deletes them.",
      "The pending deletion is cancelled; what it would delete stays with the documents you keep.",
    ]);
    expect(quietSentence("recording", "all", 90, false)).toBe(
      "This change deletes no meeting transcript the retention in force keeps. They will be deleted as they pass 90 days.",
    );
  });

  // Fails when a pending change that only cuts threads reads as "0 documents will be
  // deleted", which tells an admin nothing goes while a cut that cannot be undone waits.
  it("words a pending change that cuts threads as the cut", () => {
    const cut = { cause: "retention", deletes_at: "2999-01-01T00:00:00Z", documents: 0, by_type: {} };
    expect(pendingChangeLine(cut, "slack")).toMatch(
      /^Older messages of chat threads past retention will be deleted on .+\.$/,
    );
    expect(waitingLine(cut, "slack")).toMatch(
      /^A deletion is pending: older messages of chat threads past retention will be deleted on .+\. Stop it/,
    );
    const days = { ...cut, documents: 2, by_type: { slack_thread: 2 } };
    expect(pendingChangeLine(days, "slack")).toMatch(/^2 Slack threads will be deleted on /);
    expect(pendingChangeLine(cut, "recording")).toMatch(/^The retention change takes effect on .+\.$/);
    const rule = { ...cut, cause: "rule" };
    expect(pendingChangeLine(rule, "slack")).toBe(pendingChangeLine(rule, "recording"));
    expect(pendingChangeLine(rule, "slack")).toMatch(/takes effect on .+\.$/);
  });

  // Fails when a change that found nothing when it was confirmed, which waits its hour in an
  // org with labelled documents, reads as "0 documents will be deleted" anywhere it is shown.
  it("words a pending change that found nothing by when it takes effect", () => {
    const none = { id: "pc_4", cause: "retention", deletes_at: "2999-01-01T00:00:00Z", documents: 0, by_type: {} };
    expect(foundNothing(none)).toBe(true);
    expect(foundNothing({ ...none, by_type: { meeting_transcript: 0 } })).toBe(true);
    expect(foundNothing({ ...none, documents: null, by_type: null })).toBe(false);
    expect(foundNothing({ ...none, documents: 2, by_type: { meeting_transcript: 2 } })).toBe(false);
    expect(retentionSavedToast(30, none, "recording")).toMatch(
      /^Retention set to 30 days\. It takes effect on .+, and deletes what is older than 30 days then\. Until then, Cancel on the source's row stops it\.$/,
    );
    expect(waitingLine(none, "recording")).toMatch(
      /^A change is pending: the retention change takes effect on .+\. Stop it, or wait until it applies\.$/,
    );
    expect(pendingChangeLine({ ...none, cause: "store_check" }, "recording")).toMatch(
      /^Deleting what Zoom deleted takes effect on /,
    );
    expect(pendingWhat(none)).toBe("the documents past retention");
    expect(pendingWhat({ ...none, cause: "rule:r_14" })).toBe("the stored items it matches");
    expect(retireRetentionLines(30, [none])).toEqual([
      "Its retention ends with it: the documents you keep stay until someone deletes them.",
      "The pending deletion is cancelled; what it would delete stays with the documents you keep.",
    ]);
    expect(storeFollowToast("board-calls", { ...none, cause: "store_check" }, true)).toMatch(
      /^board-calls starts deleting the transcripts Zoom has deleted on .+\.$/,
    );
    expect(seriesRuleToast("board-calls", "8812", { ...none, cause: "rule:r_2" })).toMatch(
      /^board-calls never reads meeting 8812 again\. The rule takes effect on .+\. Until then, Cancel on the source's row stops it\.$/,
    );
    expect(retentionSavedToast(30, none, "slack", 0)).toMatch(
      /^Retention set to 30 days\. Older messages of chat threads/,
    );
  });

  // Fails when a source whose counts the server withheld shows its turn times as none, or
  // a source whose documents get no turn map shows a line for them.
  it("says withheld turn times were not counted", () => {
    expect(turnTimesLine("recording", {}, true)).toBe("Not counted: your labels may hide documents of this namespace.");
    expect(turnTimesLine("recording", {}, false)).toBe("");
    // Only a source whose documents get turn maps, as the server decides: a recording
    // source of a removed provider gets none, so no reader is shown a line for it.
    expect(turnMapped({ kind: "recording", config: { provider: "zoom" } })).toBe(true);
    expect(turnMapped({ kind: "recording", config: { provider: "meet" } })).toBe(false);
    expect(turnMapped({ kind: "gdrive", config: {} })).toBe(true);
    expect(turnMapped({ kind: "github", config: {} })).toBe(false);
  });

  // Fails when a source with no retention says nothing of what keeps its documents, or the
  // clause differs from the SDK's `retention_clause`.
  it("says what keeps a source's documents", () => {
    expect(noRetentionLabel("recording")).toBe("No retention: kept until someone deletes them in Loom");
    expect(noRetentionLabel("gdrive")).toBe("No retention: kept while Drive has them");
    expect(keptWithoutRetention("slack")).toBe("Threads are kept while Slack has them.");
    expect(keptWithoutRetention("recording", true)).toBe("Transcripts are kept while Zoom has them.");
    expect(keptWithoutRetention("gdrive", true)).toBe("Documents are kept while Drive has them.");
    expect(retentionClause(30, "discussions", "gdrive")).toBe(
      "30 days after each document's last change, for meeting transcripts",
    );
    expect(retentionClause(1, "all", "recording")).toBe("1 day after the meeting");
    expect(retentionClause(365, "all", "github")).toBe("365 days after the issue's last change");
    expect(noRetentionLabel("github")).toBe("No retention: kept while GitHub has them");
    expect(retentionClause(0, "all", "recording")).toBe("");
    const served = { kind: "gdrive", credential_mode: "shared", access: "namespace", retention_scope: "all" };
    expect(retentionSummary({ ...served, retention_days: 0 })).toBe("No retention: kept while Drive has them");
    expect(retentionSummary({ ...served, retention_days: 7 })).toBe(
      "Retention: 7 days after each document's last change",
    );
    expect(retentionSummary({ ...served, retention_days: 0, retention_unreadable: true })).toBe("");
    expect(retentionSummary({ ...served, retention_days: 0, access: "mirrored" })).toBe("");
    expect(retentionSummary({ ...served, retention_days: undefined })).toBe("");
    // Beside a pending deletion "No retention" would say two things at once.
    const pending = { id: "pc_31", cause: "retention", deletes_at: "", documents: 3, by_type: {} };
    expect(retentionSummary({ ...served, retention_days: 0, pending_changes: [pending] })).toBe("");
    expect(retentionSummary({ ...served, retention_days: 7, pending_changes: [pending] })).toBe(
      "Retention: 7 days after each document's last change",
    );
  });

  // Fails when a source assigned to a worker whose copies live in the namespace takes no
  // retention, a mirrored one or a registration takes some, or its window is worded
  // otherwise than the SDK's `loom sources show`.
  it("gives an assigned source retention and words its first-run window", () => {
    const assigned = {
      kind: "mcp",
      credential_mode: "worker",
      access: "namespace",
      worker_subject: "sa:fleet:scout",
      managed_by: "alice",
      retention_scope: "all",
    };
    expect(takesRetention(assigned)).toBe(true);
    expect(takesRetention({ ...assigned, access: "mirrored" })).toBe(false);
    expect(takesRetention({ ...assigned, worker_subject: undefined })).toBe(false);
    expect(takesRetention({ kind: "gdrive", credential_mode: "shared", access: "namespace" })).toBe(true);
    expect(retentionSummary({ ...assigned, retention_days: 0 })).toBe(
      "No retention: kept until its worker reports them gone",
    );
    expect(retentionSummary({ ...assigned, retention_days: 90 })).toBe(
      "Retention: 90 days after each document's last change",
    );
    expect(windowWords(730)).toBe("back 730 days");
    expect(windowWords(1)).toBe("back 1 day");
    expect(windowWords(0)).toBe("only items from after the source was added");
    expect(windowWords(null)).toBe("every item");
    expect(windowLine({ ...assigned, retention_days: 0, backfill_days: 730 })).toBe("First run reads back 730 days.");
    expect(windowLine({ ...assigned, retention_days: 0, backfill_days: null })).toBe("First run reads every item.");
    expect(windowLine({ ...assigned, retention_days: 0, retention_unreadable: true, backfill_days: 7 })).toBe("");
    expect(windowLine({ ...assigned, access: "mirrored", retention_days: 0, backfill_days: 7 })).toBe("");
    expect(windowLine({ kind: "slack", access: "namespace", retention_days: 0, backfill_days: 30 })).toBe("");
    expect(windowSavedToast("tickets", 0)).toBe(
      "The first run of tickets reads only items from after the source was added.",
    );
    expect(windowDaysProblem("")).toBe("");
    expect(windowDaysProblem("0")).toBe("");
    expect(windowDaysProblem("36500")).toBe("");
    expect(windowDaysProblem("36501")).toMatch(/^First run: empty, or a whole number/);
    expect(windowDaysProblem("1.5")).toMatch(/^First run:/);
  });

  it("names the retention that deletes first when it is not the source's", () => {
    expect(effectiveRetentionLine({ days: 90, owner: "namespace", clock: "ingest_time" })).toBe(
      "Namespace retention deletes documents 90 days after they were added.",
    );
    expect(effectiveRetentionLine({ days: 90, owner: "org", clock: "ingest_time" })).toBe(
      "Your organization's retention deletes documents 90 days after they were added.",
    );
    expect(effectiveRetentionLine({ days: 30, owner: "source", clock: "item_time" })).toBe("");
    expect(effectiveRetentionLine(null)).toBe("");
  });

  it("says what retiring a source keeps of its retention", () => {
    const change = { id: "pc_1", cause: "retention", deletes_at: "", documents: 3, by_type: { meeting_transcript: 3 } };
    expect(retireRetentionLines(0, [])).toEqual([]);
    expect(retireRetentionLines(30, [change, { ...change, id: "pc_2" }])).toEqual([
      "Its retention ends with it: the documents you keep stay until someone deletes them.",
      "The pending deletion of 6 meeting transcripts is cancelled; they stay with the documents you keep.",
    ]);
  });

  it("takes a whole number of days from 1 to the server's bound", () => {
    expect(retentionDaysProblem("30")).toBe("");
    expect(retentionDaysProblem("36500")).toBe("");
    for (const bad of ["", "0", "1.5", "-3", "36501", "abc"])
      expect(retentionDaysProblem(bad)).toBe("Retention: a whole number of days from 1 to 36,500.");
  });

  // Fails when the add form sends a retention switched off, sends one through a connected
  // account, leaves out Notion's `all`, or drops a Drive source's scope.
  it("sends an add's retention only when switched on for a shared credential", () => {
    const form = { ...emptySourceForm(), name: "docs", folders: "1AbCdEfGhIjKlMnOp", credential: "{}" };
    expect(sourceAddBody("o", "n", form, true)).not.toHaveProperty("retention");
    const on = { ...form, retentionOn: true, retentionDays: "30" };
    expect(sourceAddBody("o", "n", on, true)).toMatchObject({
      retention: { retention_days: 30, retention_scope: "discussions" },
    });
    expect(sourceAddBody("o", "n", { ...on, kind: "notion" }, true)).toMatchObject({
      retention: { retention_days: 30, retention_scope: "all" },
    });
    expect(sourceAddBody("o", "n", { ...on, kind: "recording" }, true)).toMatchObject({
      retention: { retention_days: 30 },
    });
    expect(
      (sourceAddBody("o", "n", { ...on, kind: "recording" }, true) as { retention?: object }).retention,
    ).not.toHaveProperty("retention_scope");
    expect(sourceAddBody("o", "n", { ...on, credentialMode: "connected" }, true)).not.toHaveProperty("retention");
    expect(sourceAddBody("o", "n", { ...on, kind: "slack", credential: "xoxb-1" }, true)).not.toHaveProperty(
      "retention",
    );
    expect(sourceFormProblems({ ...on, retentionDays: "0" })).toContain(
      "Retention: a whole number of days from 1 to 36,500.",
    );
  });

  // Fails when a Zoom add drops `follow_store`, sends it off, leaves out the retention beside
  // it, or sends it through a connected account, where no retention goes.
  it("sends follow_store on a shared Zoom add, alone or beside a retention", () => {
    const zoom = { ...emptySourceForm(), kind: "recording" as const, name: "standups", credential: "{}" };
    const following = { ...zoom, followStore: true };
    expect(sourceAddBody("o", "n", zoom, true)).not.toHaveProperty("retention");
    expect((sourceAddBody("o", "n", following, true) as { retention?: object }).retention).toEqual({
      follow_store: true,
    });
    const both = { ...following, retentionOn: true, retentionDays: "30" };
    expect((sourceAddBody("o", "n", both, true) as { retention?: object }).retention).toEqual({
      retention_days: 30,
      follow_store: true,
    });
    expect(formFollowStore({ ...following, credentialMode: "connected" })).toBe(false);
    expect(sourceAddBody("o", "n", { ...both, credentialMode: "connected" }, true)).not.toHaveProperty("retention");
    expect(formFollowStore({ ...following, kind: "gdrive" })).toBe(false);
  });
});

describe("turnTimesLine", () => {
  it("words a Zoom source's transcripts by how precisely their turns are placed", () => {
    expect(turnTimesLine("recording", { turn: 1012, marker: 0, section: 6, pending: 12 })).toBe(
      "1,012 of 1,030 transcripts have per-turn times. 12 are being read again; 6 have only their 5-minute section: Zoom no longer has them or they could not be read.",
    );
    expect(turnTimesLine("recording", { turn: 3, marker: 0, section: 0, pending: 1 })).toBe(
      "3 of 4 transcripts have per-turn times. 1 is being read again.",
    );
    expect(turnTimesLine("recording", { turn: 0, marker: 0, section: 1, pending: 0 })).toBe(
      "0 of 1 transcript has per-turn times. 1 has only its 5-minute section: Zoom no longer has it or it could not be read.",
    );
    expect(turnTimesLine("recording", { turn: 5, marker: 0, section: 0, pending: 0 })).toBe(
      "5 of 5 transcripts have per-turn times.",
    );
  });

  it("words a Drive source's Meet transcripts by their time markers", () => {
    expect(turnTimesLine("gdrive", { turn: 0, marker: 412, section: 0, pending: 0 })).toBe(
      "412 Meet transcripts have their time markers.",
    );
    expect(turnTimesLine("gdrive", { turn: 0, marker: 1, section: 2, pending: 3 })).toBe(
      "1 Meet transcript has its time markers. 3 are still being read. 2 have none Loom can read.",
    );
  });

  it("words a Slack source's conversations", () => {
    expect(turnTimesLine("slack", { turn: 40, marker: 0, section: 0, pending: 2 })).toBe(
      "40 of 42 conversations have per-message times.",
    );
  });

  it("is empty for a source with none, a mirrored source and an older server", () => {
    expect(turnTimesLine("recording", {})).toBe("");
    expect(turnTimesLine("gdrive", { turn: 0, marker: 0, section: 0, pending: 0 })).toBe("");
    expect(turnTimesLine("recording", undefined)).toBe("");
  });
});

describe("a rate in requests a second", () => {
  it("prints two significant digits", () => {
    expect(rpsWords(0.8333)).toBe("0.83 req/s");
    expect(rpsWords(5)).toBe("5 req/s");
  });

  it("reads a field: empty is none, anything the server refuses is NaN", () => {
    expect(rpsOf(" ")).toBeNull();
    expect(rpsOf("0.5")).toBe(0.5);
    expect(rpsOf("0.01")).toBe(0.01);
    for (const bad of ["0", "-1", "0.001", "fast", "10001"]) expect(rpsOf(bad)).toBeNaN();
    expect(rpsOf("0.5", 1)).toBeNaN();
  });
});

describe("the largest burst a declared rate takes", () => {
  it("is 100 seconds of requests at the lowest rate, read to a millionth", () => {
    expect(burstMax([])).toBe(0);
    expect(burstMax([0.01])).toBe(1);
    expect(burstMax([2, 0.5])).toBe(50);
    // 100 * 0.29 is 28.999999999999996 in floating point; the server reads 29 too.
    expect(burstMax([0.29])).toBe(29);
  });
});

describe("a private channel's listing state and members read", () => {
  it("has words for every code the server answers", () => {
    for (const code of ["fresh", "stale", "unknown", "ok", "unread", "members_over_limit"]) {
      expect(CONTAINER_STATE_WORDS[code]).toBeTruthy();
      expect(containerStateWords(code)).toBe(CONTAINER_STATE_WORDS[code]);
    }
  });

  it("words a state the server could not read, and a source not listed yet, as the source's evidence does", () => {
    expect(containerStateWords("unknown")).toMatch(/could not be read/);
    expect(containerStateWords("stale")).toMatch(/not listed yet/);
  });

  it("says when a channel's members read leaves its copies admitting nobody", () => {
    expect(containerStateWords("ok")).toBe("Members read");
    expect(containerStateWords("unread")).toMatch(/could not be read: nobody is admitted/);
    expect(containerStateWords("members_over_limit")).toMatch(/limit: nobody is admitted/);
  });

  it("shows a code this build does not know as it is", () => {
    expect(containerStateWords("withheld")).toBe("withheld");
  });
});

describe("groupEvidenceLine", () => {
  const org = { mode: "org" as const, authoritative_directory: false, identity_source: null, identity_read_at: "" };
  it("says where group entries find their members", () => {
    expect(groupEvidenceLine({ ...org, mode: "source" })).toBe("Group entries admit the members this source reads.");
    expect(groupEvidenceLine(org)).toBe("Group entries admit the members of the org directory's group by group id.");
    expect(groupEvidenceLine({ ...org, authoritative_directory: true, identity_source: ["it", "directory"] })).toBe(
      "Group entries admit the members of the org directory's group by group id or address, read from directory in it.",
    );
  });

  it("tells only the place's administrator that no identity source is designated", () => {
    expect(NO_IDENTITY_SOURCE_LINE).toBe("No identity source is designated, so group entries admit nobody.");
    expect(noIdentitySource(org, true)).toBe(true);
    // The server names the identity source to the administrator alone.
    expect(noIdentitySource(org, false)).toBe(false);
    expect(noIdentitySource({ ...org, identity_source: ["it", "directory"] }, true)).toBe(false);
    expect(noIdentitySource({ ...org, mode: "source" }, true)).toBe(false);
  });
});

describe("unfurl", () => {
  const shared = { kind: "gdrive", credential_mode: "shared", access: "namespace" };
  // Fails when the dashboard offers the option where the server refuses it, or hides it
  // where the server takes it.
  it("is taken by a namespace source and an assigned one alone", () => {
    expect(takesUnfurl(shared)).toBe(true);
    for (const access of ["namespace", "mirrored"]) {
      expect(
        takesUnfurl({ kind: "mcp", credential_mode: "worker", access, worker_subject: "svc:r", managed_by: "user:a" }),
      ).toBe(true);
    }
    expect(takesUnfurl({ kind: "mcp", credential_mode: "worker", access: "namespace" })).toBe(false);
    expect(takesUnfurl({ ...shared, credential_mode: "connected" })).toBe(false);
    expect(takesUnfurl({ ...shared, access: "mirrored" })).toBe(false);
  });

  // Fails when a count of 0, an outcome nobody names, or a turn with none reads as a count.
  it("words the last sync's counts in outcome order", () => {
    expect(unfurlCountsLine({ failed: 1, fetched: 2, over_limit: 0, other: 5 })).toBe("Last sync: 2 fetched, 1 failed");
    expect(unfurlCountsLine(undefined)).toBe("");
    expect(unfurlCountsLine({ fetched: 0 })).toBe("");
  });

  it("says Off with no option and one link in the singular", () => {
    expect(unfurlLine(null)).toBe("Off");
    const limits = { per_item: 3, timeout_s: 10, max_chars: 10000 };
    const view = {
      hosts: ["a.example.com"],
      per_item: 1,
      timeout_s: 5,
      max_chars: 2000,
      key_pattern_count: 0,
      limits,
      readable: true,
      active: true,
    };
    expect(unfurlLine(view)).toBe("a.example.com · 1 link per item, 5 s, 2,000 characters per page");
  });
});

// Fails when a source running a mapped spec, which the server takes no declaration from,
// is asked to declare its upstream's rights, or any other worker source is not.
describe("declaresRights", () => {
  it("is false for a mapped spec's reader alone", () => {
    expect(declaresRights("mcp_mapped")).toBe(false);
    expect(declaresRights(" http_mapped ")).toBe(false);
    for (const reader of ["table", "push", "wiki_pages", ""]) expect(declaresRights(reader)).toBe(true);
  });
});
