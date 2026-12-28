import { describe, expect, it } from "vitest";
import {
  ATTENDEES_ONLY_TEXT,
  BLANK_SYNC,
  emptySourceForm,
  MEDIA_CODE_LABEL,
  noticeFormChange,
  probeReach,
  RECORDING_REASONS,
  recordingAbout,
  recordingConfig,
  recordingFormOf,
  recordingReadsRows,
  recordingRefusalText,
  recordingWindowLines,
  sourceAddBody,
  sourceFormFingerprint,
  sourceFormProblems,
  syncBadge,
  transcriptionCodeLines,
  unconvertedDetail,
  type SourceForm,
} from "./knowledgeSources";

function recording(over: Partial<SourceForm> = {}): SourceForm {
  return {
    ...emptySourceForm(),
    kind: "recording",
    name: "calls",
    credential: '{"account_id":"a"}',
    ...over,
  };
}

const configOf = (f: SourceForm) => (sourceAddBody("o", "ns", f, true) as { config: Record<string, unknown> }).config;

describe("a recording source's config", () => {
  it("is built for each scope, never with the statement", () => {
    expect(configOf(recording({ meetings: "85746065432" }))).toEqual({
      provider: "zoom",
      ids: ["85746065432"],
    });
    const people = recording({
      recordingScope: "users",
      people: "ada@example.com\n\nu-grace\nada@example.com",
      excludedPeople: "u-grace",
      recordingBackfillDays: "90",
      audience: "namespace",
    });
    expect(configOf(people)).toEqual({
      provider: "zoom",
      scope: "users",
      users: ["ada@example.com", "u-grace"],
      exclude_users: ["u-grace"],
      backfill_days: 90,
      audience: "namespace",
    });
    const account = recording({
      recordingScope: "account",
      audience: "participants",
      audienceGroups: "team@example.com",
    });
    expect(configOf(account)).toEqual({
      provider: "zoom",
      scope: "account",
      backfill_days: 30,
      audience: "participants",
      audience_groups: ["team@example.com"],
    });
    // The content options go only off their defaults, on every scope.
    expect(
      configOf(recording({ meetings: "85746065432", recordingTranscripts: "cloud", recordingSummaries: true })),
    ).toEqual({ provider: "zoom", ids: ["85746065432"], transcripts: "cloud", summaries: true });
    expect(configOf({ ...account, recordingSummaries: true }).summaries).toBe(true);
    expect(configOf({ ...account, recordingTranscribe: true }).transcribe).toBe(true);
    expect(configOf(account).transcribe).toBeUndefined();
  });

  it("waits for an audience before a scope other than listed meetings is checked", () => {
    const account = recording({ recordingScope: "account" });
    expect(sourceFormProblems(account)).toContain("Choose who reads the copies.");
    expect(sourceFormProblems({ ...account, audience: "namespace" })).toEqual([]);
  });

  it("holds every scope with only attendees to the server's bound of 20 groups", () => {
    const groups = (n: number) => Array.from({ length: n }, (_, k) => `team${k}@example.com`).join("\n");
    const bound = "Groups: at most 20.";
    for (const scope of [{ meetings: "85746065432" }, { recordingScope: "account" as const }]) {
      const f = recording({ ...scope, audience: "participants", audienceGroups: groups(21) });
      expect(sourceFormProblems(f)).toContain(bound);
      expect(sourceFormProblems({ ...f, audienceGroups: groups(20) })).not.toContain(bound);
      // Everyone in the namespace sends no groups, so none holds it back.
      expect(sourceFormProblems({ ...f, audience: "namespace" })).not.toContain(bound);
    }
  });

  it("sends the statement once ticked, which moves neither the check nor the statement", () => {
    const f = recording({ recordingScope: "account", audience: "namespace" });
    const ticked = { ...f, participantsNotified: true };
    expect(configOf(f).participants_notified).toBeUndefined();
    expect(configOf(ticked).participants_notified).toBe(true);
    expect(sourceFormFingerprint(ticked)).toBe(sourceFormFingerprint(f));
    expect(noticeFormChange(f, ticked).participantsNotified).toBe(true);
    for (const change of [
      { recordingScope: "users" as const, people: "ada@example.com" },
      { recordingBackfillDays: "60" },
      { audience: "participants" as const },
      { excludedPeople: "u-grace" },
      { recordingSummaries: true },
      { recordingTranscribe: true },
    ])
      expect(noticeFormChange(ticked, { ...ticked, ...change }).participantsNotified).toBe(false);
  });

  it("drops retention and recording links for only attendees", () => {
    const f = recording({
      recordingScope: "account",
      audience: "participants",
      retentionOn: true,
      retentionDays: "30",
      recordingLinks: true,
    });
    const body = sourceAddBody("o", "ns", f, true) as Record<string, unknown>;
    expect(body.retention).toBeUndefined();
    expect(body.recording_links).toBeUndefined();
    const everyone = sourceAddBody("o", "ns", { ...f, audience: "namespace" }, true) as Record<string, unknown>;
    expect(everyone.recording_links).toBe(true);
    expect(everyone.retention).toEqual({ retention_days: 30 });
  });

  // Fails when a recording add sends `access`, which the server reads from the audience,
  // whatever path the form holds.
  it("sends no access for a recording source, whose audience decides who reads", () => {
    for (const audience of ["participants", "namespace"] as const)
      for (const access of ["mirrored", "observed", "namespace", ""] as const) {
        const body = sourceAddBody(
          "o",
          "ns",
          recording({ recordingScope: "account", audience, access }),
          true,
        ) as Record<string, unknown>;
        expect(body).not.toHaveProperty("access");
        expect(body.config).toMatchObject({ audience });
      }
  });
});

describe("a recording refusal", () => {
  it("names the line of the person the store does not know", () => {
    const f = recording({ recordingScope: "users", people: "a@x.test\n\nb@x.test" });
    expect(recordingRefusalText({ reason: "unknown_user", index: 1 }, f)).toBe(
      "People, line 3: not a user of this account",
    );
  });

  it("answers only attendees' refusals in the form's words", () => {
    const f = recording({ audience: "participants" });
    expect(recordingRefusalText({ reason: "not_governable", message: "retention" }, f)).toBe(ATTENDEES_ONLY_TEXT);
    expect(recordingRefusalText({ reason: "mirrored_sources_off" }, f)).toBe(
      "Per item (only attendees) needs mirrored sources, which are off or not ready yet on this deployment",
    );
    expect(recordingRefusalText({ reason: "not_governable" }, { ...f, audience: "namespace" })).toBeNull();
    const over = "The account has more than 10 active users";
    expect(recordingRefusalText({ reason: "too_many_users", message: over }, f)).toBe(over);
  });

  it("labels every reason a recording turn records", () => {
    for (const reason of RECORDING_REASONS) expect(unconvertedDetail({ [reason]: 1 })).not.toContain(reason);
    expect(RECORDING_REASONS).toContain("no_extractor");
    expect(RECORDING_REASONS).toContain("transcription_failed:source_gone");
    expect(unconvertedDetail({ no_extractor: 1 })).toBe("no extractor or transcriber for this file type: 1");
  });

  it("words a failed media item by its code, and an unknown code as itself", () => {
    for (const [code, label] of Object.entries(MEDIA_CODE_LABEL))
      expect(unconvertedDetail({ [`transcription_failed:${code}`]: 2 })).toBe(`transcription failed (${label}): 2`);
    expect(unconvertedDetail({ "transcription_failed:new_code": 1 })).toBe("transcription failed (new_code): 1");
  });

  it("reads a mirrored source's transcription codes as lines without numbers", () => {
    const lines = transcriptionCodeLines("recording", ["no_extractor", "pending_transcription"]);
    expect(lines).toEqual([
      "Some meetings wait for transcription",
      "Not transcribed: no extractor or transcriber for this file type",
    ]);
    expect(lines.join(" ")).not.toMatch(/\d/);
    expect(transcriptionCodeLines("gdrive", ["pending_transcription", "transcription_failed:no_speech"])).toEqual([
      "Some files wait for transcription",
      "Not transcribed: no speech",
    ]);
    expect(transcriptionCodeLines("gdrive", ["transcription_failed:new_code"])).toEqual(["Not transcribed: new_code"]);
    expect(transcriptionCodeLines("recording", null)).toEqual([]);
  });

  // Fails when the badge of an account over the user bound falls to the raw status code.
  it("words a turn that ended on an account over the user bound", () => {
    const over = "The account has more than 10 active users";
    const badge = syncBadge({ ...BLANK_SYNC, status: "too_many_users", error: over });
    expect(badge).toEqual({ text: "Account over the user limit", tone: "danger", tip: over });
    // An attendees source's row holds no error: the tip says what to do.
    const shown = syncBadge({ ...BLANK_SYNC, status: "too_many_users" });
    expect(shown.tip).toContain("raise the limit");
  });
});

describe("a recording source's progress", () => {
  const scoped = { provider: "zoom", scope: "users", backfill_days: 90 };
  const walk = { days_listed: 30, days_total: 90, users_walked: 2, users_total: 3 };

  it("reads in days and users for each phase", () => {
    expect(recordingWindowLines({ ...BLANK_SYNC, ...walk, window_phase: "backfill" }, scoped)).toEqual([
      "Backfill: 30 of 90 days listed, user 2 of 3",
    ]);
    expect(recordingWindowLines({ ...BLANK_SYNC, ...walk, window_phase: "full" }, scoped)).toEqual([
      "Listing the last 90 days again: 30 listed, user 2 of 3",
    ]);
    const [up] = recordingWindowLines(
      {
        ...BLANK_SYNC,
        window_phase: "incremental",
        window_advanced_at: "2026-12-15T09:00:00+00:00",
      },
      scoped,
    );
    expect(up.startsWith("Up to date, listed ")).toBe(true);
    expect(recordingWindowLines({ ...BLANK_SYNC, users_not_found: 2, window_phase: "full" }, scoped)).toContain(
      "2 users not found at the meeting store; their copies stay",
    );
  });

  it("says not listed yet before a first turn, and nothing for listed meetings", () => {
    const shown = recordingWindowLines({ ...BLANK_SYNC, window_phase: null }, scoped);
    expect(shown).toEqual(["Not listed yet"]);
    expect(recordingWindowLines({ ...BLANK_SYNC, window_phase: null }, { provider: "zoom", ids: ["1"] })).toEqual([]);
    expect(shown.join(" ")).not.toContain("undefined");
  });

  it("shows a source's scope, audience and groups read-only", () => {
    const rows = recordingReadsRows({
      provider: "zoom",
      scope: "account",
      exclude_users: ["u-1", "u-2"],
      audience: "participants",
      audience_groups: ["team@example.com"],
    });
    expect(rows).toEqual([
      { label: "Reads", value: "Whole account" },
      { label: "Excluded", value: "2" },
      { label: "Backfill", value: "30 days" },
      { label: "Transcripts", value: "All transcripts" },
      { label: "Summaries", value: "Not copied" },
      { label: "No transcript", value: "Waits for one" },
      { label: "Who reads the copies", value: "Only attendees" },
      { label: "Groups", value: "team@example.com" },
    ]);
    expect(recordingReadsRows({ provider: "zoom", scope: "users" })[0].value).toBe("Named people");
    expect(
      recordingReadsRows({ provider: "zoom", ids: ["81234567890", "81234567891"], audience: "participants" }),
    ).toEqual([
      { label: "Reads", value: "Listed meetings: 81234567890, 81234567891" },
      { label: "Transcripts", value: "All transcripts" },
      { label: "Summaries", value: "Not copied" },
      { label: "No transcript", value: "Waits for one" },
      { label: "Who reads the copies", value: "Only attendees" },
    ]);
    expect(recordingReadsRows({ provider: "zoom", scope: "users", transcribe: true })).toContainEqual({
      label: "No transcript",
      value: "Transcribed from the audio",
    });
  });
});

describe("a recording dry run", () => {
  it("says about when the count may hold excluded people", () => {
    const probe = { documents: 12, more: false, sample: [], users: 9000 };
    expect(probeReach({ ...probe, users_estimated: true }, "It")[0]).toBe(
      "It reads the meetings of about 9000 people.",
    );
    expect(probeReach({ ...probe, users_estimated: false }, "It")[0]).toBe("It reads the meetings of 9000 people.");
  });

  it("words its about text per scope", () => {
    expect(recordingAbout("ids")).toContain("every meeting id");
    expect(recordingAbout("users")).toContain("the first 20 people");
    expect(recordingAbout("account")).toContain("counts the account's active users");
    expect(recordingAbout("account")).not.toContain("every meeting id");
  });
});

describe("a recording source's edit", () => {
  it("starts from the stored config and sends it back as it was", () => {
    for (const config of [
      { provider: "zoom", ids: ["85746065432"] },
      {
        provider: "zoom",
        scope: "users",
        users: ["ada@example.com", "u-grace"],
        exclude_users: ["u-grace"],
        backfill_days: 90,
        transcripts: "cloud",
        summaries: true,
        transcribe: true,
        audience: "namespace",
      },
      {
        provider: "zoom",
        scope: "account",
        backfill_days: 30,
        audience: "participants",
        audience_groups: ["team@example.com"],
      },
    ])
      expect(recordingConfig(recordingFormOf(config))).toEqual(config);
  });
});
