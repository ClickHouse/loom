import { describe, expect, it } from "vitest";
import {
  approvalChange,
  approvalChanged,
  approvalLine,
  emptyWorkerSourceForm,
  enrollProblems,
  evidenceExpired,
  APPROVE_WORDS,
  ENROLL_WORDS,
  MAX_SELECTION,
  offeredModes,
  parseSelection,
  previewEvidence,
  PREVIEW_WORDS,
  PROFILES_WORDS,
  PROTECTED_ONLY,
  REGISTER_WORDS,
  selectionProblems,
  usableProfile,
  workerSetup,
  workerSourceProblems,
  type WorkerProfile,
} from "./sourceWorkers";

const WORKER = "0f8b2c4e-1a2b-4c3d-8e9f-0123456789ab";
const CONNECTION = "11111111-2222-4333-8444-555555555555";
const DIGEST = "a".repeat(64);

const profile = (over: Partial<WorkerProfile> = {}): WorkerProfile => ({
  worker_id: WORKER,
  profile_digest: DIGEST,
  provisioned_modes: ["live", "snapshot"],
  approved_modes: ["live"],
  provisioned_team_access: false,
  approved_team_access: false,
  enrollment_configured: true,
  approval_active: true,
  approval_generation: "3",
  ...over,
});

describe("offered modes", () => {
  it("offers only live without a profile read, the mode this build registers", () => {
    expect(offeredModes(null)).toEqual(["live"]);
  });

  it("offers the approved modes the operator still provides, in order", () => {
    const p = profile({
      approved_modes: ["selected_refresh", "snapshot", "live"],
      provisioned_modes: ["snapshot", "live"],
    });
    expect(offeredModes(p)).toEqual(["live", "snapshot"]);
  });

  it("a profile is usable only with an active approval and a served mode", () => {
    expect(usableProfile(profile())).toBe(true);
    expect(usableProfile(profile({ approval_active: false }))).toBe(false);
    expect(usableProfile(profile({ provisioned_modes: [] }))).toBe(false);
  });
});

describe("approval", () => {
  it("drops team access without a mode, and orders modes", () => {
    expect(approvalChange([], true)).toEqual({ modes: [], team_access: false });
    expect(approvalChange(["snapshot", "live"], true)).toEqual({ modes: ["live", "snapshot"], team_access: true });
  });

  it("tells a changed draft from the stored approval", () => {
    const p = profile();
    expect(approvalChanged(p, ["live"], false)).toBe(false);
    expect(approvalChanged(p, ["live", "snapshot"], false)).toBe(true);
    expect(approvalChanged(profile({ approval_active: false }), [], false)).toBe(false);
  });

  it("words each approval state", () => {
    expect(approvalLine(profile({ approval_active: false }))).toBe("Not approved");
    expect(approvalLine(profile())).toBe("Approved: Live");
    expect(approvalLine(profile({ provisioned_modes: [] }))).toMatch(/no longer provides/);
    expect(approvalLine(profile({ approved_modes: ["selected_refresh"] }))).toMatch(/no longer allows/);
  });
});

describe("selection", () => {
  it("keeps each id exactly, one per line, skipping blank lines", () => {
    expect(parseSelection(" a \r\n\nb\n  \n")).toEqual([" a ", "b"]);
  });

  it("refuses an empty, repeated, oversized or control-character selection", () => {
    expect(selectionProblems([])).toHaveLength(1);
    expect(selectionProblems(["a", "a"])).toEqual(["Each resource id may be listed once."]);
    expect(selectionProblems(["a\tb"])).toHaveLength(1);
    expect(selectionProblems(["x".repeat(2049)])).toHaveLength(1);
    expect(selectionProblems(Array.from({ length: MAX_SELECTION + 1 }, (_, i) => `r${i}`))).toHaveLength(1);
    expect(selectionProblems(["café", "doc/1"])).toEqual([]);
  });
});

describe("forms", () => {
  const form = emptyWorkerSourceForm({
    name: "notes",
    workerId: WORKER.toUpperCase(),
    profileDigest: DIGEST,
    connectionId: CONNECTION,
    selection: "doc-1\ndoc-2",
  });

  it("a complete form has no problems and becomes the op's setup", () => {
    expect(workerSourceProblems(form)).toEqual([]);
    expect(workerSetup(form)).toEqual({
      name: "notes",
      worker_id: WORKER,
      profile_digest: DIGEST,
      connection_id: CONNECTION,
      mode: "live",
      team_access: false,
      selection: [
        { type: "resource", id: "doc-1" },
        { type: "resource", id: "doc-2" },
      ],
    });
  });

  it("names each missing part", () => {
    expect(workerSourceProblems(emptyWorkerSourceForm())).toHaveLength(5);
    expect(
      enrollProblems({ workerId: WORKER, profileDigest: DIGEST, connectionId: CONNECTION, connectionGeneration: "0" }),
    ).toHaveLength(1);
    expect(
      enrollProblems({ workerId: WORKER, profileDigest: DIGEST, connectionId: CONNECTION, connectionGeneration: "7" }),
    ).toEqual([]);
  });
});

describe("preview evidence", () => {
  const setup = workerSetup(
    emptyWorkerSourceForm({
      name: "notes",
      workerId: WORKER,
      profileDigest: DIGEST,
      connectionId: CONNECTION,
      selection: "a",
    }),
  );

  it("takes an ok answer's fingerprint, evidence and expiry", () => {
    const e = previewEvidence(setup, { status: "ok", fingerprint: "f".repeat(64), evidence: "ev", expires_at: 100 });
    expect(e).toEqual({ setup, fingerprint: "f".repeat(64), evidence: "ev", expiresAt: 100 });
    expect(evidenceExpired(e!, 99_999)).toBe(false);
    expect(evidenceExpired(e!, 100_000)).toBe(true);
  });

  it("takes none from a refusal or an answer missing a part", () => {
    expect(previewEvidence(setup, { status: "denied" })).toBeNull();
    expect(previewEvidence(setup, { status: "ok", fingerprint: "f", expires_at: 1 })).toBeNull();
  });
});

describe("denied words", () => {
  it("each says the server serves setup only to a client that declares session protection", () => {
    for (const words of [PROFILES_WORDS, APPROVE_WORDS, ENROLL_WORDS, PREVIEW_WORDS, REGISTER_WORDS])
      expect(words.denied.endsWith(PROTECTED_ONLY)).toBe(true);
  });
});
