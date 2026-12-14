import { describe, expect, it } from "vitest";
import { ApiError } from "./errors";
import {
  attestationLabel,
  channelPhrase,
  credentialLabel,
  emptySourceForm,
  KIND_FORM,
  KIND_OPTIONS,
  kindLabel,
  missingScopeLine,
  noticeWithContact,
  slackChannelIds,
  slackFormChange,
  slackRefusalLines,
  slackRowLine,
  sourceAddBody,
  sourceFormFingerprint,
  sourceFormProblems,
  windowPhrase,
  type SourceForm,
} from "./knowledgeSources";

const TOKEN = "xoxb-1234567890-abcdefghij";

function slackForm(over: Partial<SourceForm> = {}): SourceForm {
  return {
    ...emptySourceForm(),
    name: "eng-slack",
    kind: "slack",
    credentialMode: "shared",
    channels: "https://acme.slack.com/archives/C0123ABCD",
    credential: TOKEN,
    ...over,
  };
}

function refusal(detail: Record<string, unknown>): ApiError {
  return new ApiError({ status: 422, code: "SOURCE_UNREACHABLE", message: "refused", detail });
}

describe("a slack source's form", () => {
  it("offers the kind as Slack channels, with its credential and form words", () => {
    expect(KIND_OPTIONS.find((o) => o.value === "slack")?.label).toBe("Slack channels");
    expect(kindLabel("slack")).toBe("Slack channels");
    expect(credentialLabel("slack")).toBe("Bot token (xoxb-…; stored encrypted, never shown again)");
    expect(KIND_FORM.slack.noCredential).toBe("Paste the app's bot token.");
    expect(KIND_FORM.slack.about).toContain("Invite the app to each channel.");
    const f = emptySourceForm();
    expect([f.channels, f.backfillDays, f.membersNotified, f.contact]).toEqual(["", "30", false, ""]);
  });

  it("reads channel ids from ids and channel links, and keeps a message link as typed", () => {
    const text = [
      "c0123abcd",
      "https://acme.slack.com/archives/C0456EFGH",
      "https://app.slack.com/client/T0123ABCD/C0789IJKL",
      "https://acme.slack.com/archives/C0123ABCD/p1712345678123456",
      "",
      "C0123ABCD",
    ].join("\n");
    expect(slackChannelIds(text)).toEqual([
      "C0123ABCD",
      "C0456EFGH",
      "C0789IJKL",
      "https://acme.slack.com/archives/C0123ABCD/p1712345678123456",
    ]);
  });

  it("names what keeps the form from a check", () => {
    expect(sourceFormProblems(slackForm())).toEqual([]);
    expect(sourceFormProblems(slackForm({ channels: "" }))).toContain("Add at least one channel.");
    const many = Array.from({ length: 51 }, (_, i) => `C${String(i).padStart(8, "0")}`).join("\n");
    expect(sourceFormProblems(slackForm({ channels: many }))).toContain("At most 50 channels.");
    const message = "https://acme.slack.com/archives/C0123ABCD/p1712345678123456";
    expect(sourceFormProblems(slackForm({ channels: message }))).toContain(
      `${message}: a message link; link the channel (…/archives/C…), or exclude the thread with an exclusion rule`,
    );
    expect(sourceFormProblems(slackForm({ channels: "#design" }))).toContain(
      "Not a public channel link or id: #design",
    );
    for (const days of ["", "-1", "366", "2.5"])
      expect(sourceFormProblems(slackForm({ backfillDays: days }))).toContain("Read back 0 to 365 days.");
    expect(sourceFormProblems(slackForm({ backfillDays: "0" }))).toEqual([]);
    expect(sourceFormProblems(slackForm({ credential: "xoxp-123" }))).toContain(
      "Paste a bot token: it starts with xoxb-.",
    );
    expect(sourceFormProblems(slackForm({ credential: "" }))).toContain("Paste the app's bot token.");
  });

  it("sends the channels as items, the bare token and the statement, never the contact", () => {
    const body = sourceAddBody("acme", "eng", slackForm({ membersNotified: true, contact: "privacy@acme.io" }), false);
    expect(body).toEqual({
      org: "acme",
      namespace: "eng",
      name: "eng-slack",
      kind: "slack",
      items: [{ type: "channel", id: "C0123ABCD" }],
      credential: TOKEN,
      backfill_days: 30,
      members_notified: true,
      dry_run: false,
    });
    expect(JSON.stringify(body)).not.toContain("privacy@acme.io");
    expect(sourceAddBody("acme", "eng", slackForm({ mineDecisions: false }), true)).toMatchObject({
      mine_decisions: false,
      members_notified: false,
      dry_run: true,
    });
  });

  it("keeps the check over a tick, and clears the tick when the channels, window or contact change", () => {
    const ticked = slackForm({ membersNotified: true });
    expect(sourceFormFingerprint(ticked)).toBe(sourceFormFingerprint(slackForm()));
    expect(slackFormChange(slackForm(), ticked).membersNotified).toBe(true);
    for (const change of [
      { channels: "C0456EFGH" },
      { backfillDays: "7" },
      { contact: "#privacy" },
      { credential: `${TOKEN}x` },
    ])
      expect(slackFormChange(ticked, { ...ticked, ...change }).membersNotified).toBe(false);
  });
});

describe("the members' statement", () => {
  it("names the channels and the window", () => {
    expect(channelPhrase(["#design"])).toBe("#design");
    expect(channelPhrase(["#design", "#eng"])).toBe("#design and #eng");
    expect(channelPhrase(["#design", "#eng", "#ops"])).toBe("#design, #eng and #ops");
    expect(channelPhrase(["#design", "#eng", "#ops", "C0123ABCD"])).toBe("#design, #eng and 2 more channels");
    expect(channelPhrase(["design", "C0123ABCD"])).toBe("#design and C0123ABCD");
    expect(windowPhrase(0)).toBe("from now on");
    expect(windowPhrase(1)).toBe("including threads started in the last day");
    expect(windowPhrase(30)).toBe("including threads started in the last 30 days");
    expect(attestationLabel(["#design", "#eng"], 30)).toBe(
      "I've told the members of #design and #eng that Loom reads these channels, including threads started in the last 30 days",
    );
    expect(attestationLabel(["#design"], 0)).toBe(
      "I've told the members of #design that Loom reads this channel from now on",
    );
    expect(attestationLabel(["#design"], 7, true)).toBe(
      "I've told the members of #design that Loom reads this channel again, including threads started in the last 7 days",
    );
  });

  it("adds a typed contact to the notice", () => {
    expect(noticeWithContact("Loom now reads.", "")).toBe("Loom now reads.");
    expect(noticeWithContact("Loom now reads.", "  privacy@acme.io ")).toBe(
      "Loom now reads. You can also write to privacy@acme.io.",
    );
  });
});

describe("a refused slack check", () => {
  it("names each channel that cannot be read, with the app to invite", () => {
    const lines = slackRefusalLines(
      refusal({
        reason: "not_in_channel",
        bot_name: "loom",
        channels: [
          { id: "C1", name: "design", reason: "not_in_channel" },
          { id: "C2", name: "leadership", reason: "channel_private" },
          { id: "C3", name: "partners", reason: "channel_external" },
          { id: "C0123ABCD", name: "", reason: "channel_not_found" },
          { id: "C5", name: "old-proj", reason: "archived" },
        ],
      }),
    );
    expect(lines).toEqual([
      "The app is not in #design. Invite it with /invite @loom, then check again.",
      "#leadership is private. Loom reads public channels only.",
      "#partners is shared with another organisation. Loom does not read shared channels.",
      "C0123ABCD is not a channel of this workspace.",
      "#old-proj is archived. There is nothing new to read.",
    ]);
    expect(slackRefusalLines(refusal({ channels: [{ id: "C1", name: "design", reason: "not_in_channel" }] }))).toEqual([
      "Invite the app to #design, then check again.",
    ]);
  });

  it("words a refused token by its reason", () => {
    const by = (detail: Record<string, unknown>) => slackRefusalLines(refusal(detail))?.[0];
    expect(by({ reason: "scope_refused", scope: "groups:history" })).toBe(
      "This token can read or change more than Loom allows (groups:history). Create a token without that scope.",
    );
    expect(by({ reason: "scope_missing", scope: "channels:history" })).toBe(
      "This token lacks channels:history. Add it to the app and reinstall it.",
    );
    expect(by({ reason: "scopes_unknown" })).toBe(
      "Slack did not say which scopes this token holds, so Loom cannot accept it.",
    );
    expect(by({ reason: "org_install" })).toBe(
      "The app is installed for a whole Enterprise org. Install it in one workspace.",
    );
    expect(by({ reason: "rotating_token" })).toBe(
      "Token rotation is on for this app. Turn it off, reinstall, and paste the new xoxb- token.",
    );
    expect(by({ reason: "not_a_bot_token" })).toBe("Paste the app's bot token: it starts with xoxb-.");
    expect(by({ reason: "other_workspace" })).toBe("This token belongs to another Slack workspace than the source's.");
    expect(by({ reason: "rate_limited", retry_after_s: 20 })).toBe("Slack limited the requests. Check again in 20 s.");
    expect(by({ reason: "rate_limited" })).toBe("Slack limited the requests. Check again in a minute.");
    expect(slackRefusalLines(refusal({ reason: "something_else" }))).toBeNull();
    expect(slackRefusalLines(new Error("lost"))).toBeNull();
  });
});

describe("a slack source's scopes and row", () => {
  it("says what a token without the people scopes cannot do", () => {
    expect(missingScopeLine({ participants: "unavailable", missing_scope: "users:read" })).toBe(
      "Without users:read, threads show member IDs instead of names, and people cannot be found by name or email.",
    );
    expect(missingScopeLine({ participants: "unavailable", missing_scope: "users:read.email" })).toBe(
      "Without users:read.email, people cannot be found by email address.",
    );
    expect(missingScopeLine({ participants: "available", missing_scope: "" })).toBe("");
  });

  it("counts the channels", () => {
    expect(slackRowLine({ channels: [{ id: "C1", name: "a", status: "ok", read_from: "" }] })).toBe("1 channel");
    expect(
      slackRowLine({
        items: [
          { type: "channel", id: "C1" },
          { type: "channel", id: "C2" },
        ],
      }),
    ).toBe("2 channels");
  });
});
