import { describe, expect, it } from "vitest";
import type { MemoryHistoryEntry } from "../api/admin";
import { earlierVersions, historyChange, listedWithoutText } from "./historyChange";

const base: MemoryHistoryEntry = {
  memory_id: "m-a",
  version: 1,
  value: "same text",
  content_sha256: "s1",
  created_at: "2026-01-01T00:00:00Z",
  tombstoned_at: null,
  redacted_at: null,
  source_trace: "",
  confidence: 0.75,
  status: "active",
  conflict_with: [],
  tags: ["kind:observation"],
  verified_at: null,
  verified_by: "",
  lock_mode: "",
  lock_reason: "",
  lock_until: null,
};
const next = (patch: Partial<MemoryHistoryEntry>): MemoryHistoryEntry => ({ ...base, version: 2, ...patch });

describe("historyChange", () => {
  it("names a conflict mark with the value unchanged", () => {
    expect(historyChange(next({ status: "conflicted", conflict_with: ["a", "b", "c"] }), [base])).toEqual([
      "marked conflicted · 3 memories",
    ]);
  });

  it("names conflict links that change while the status stays conflicted", () => {
    const one = next({ status: "conflicted", conflict_with: ["a"] });
    expect(historyChange({ ...one, version: 3, conflict_with: ["a", "b"] }, [one])).toEqual(["conflicts +1 memory"]);
    expect(historyChange({ ...one, version: 3, conflict_with: ["b"] }, [one])).toEqual([
      "conflicts +1 memory −1 memory",
    ]);
  });

  it("names tag, verification, lock and pin changes", () => {
    const h = next({
      tags: ["kind:observation", "owner:new"],
      verified_at: "2026-01-02T00:00:00Z",
      verified_by: "human:r1",
      lock_mode: "frozen",
      pinned: true,
    });
    expect(historyChange(h, [base])).toEqual(["tags +owner:new", "verified by human:r1", "locked frozen", "pinned"]);
    expect(historyChange(base, [h])).toEqual(["tags −owner:new", "verification revoked", "unlocked", "unpinned"]);
  });

  it("names no change of a tag the history leaves out beside a version listed without its text", () => {
    // Such a version lists its tags without the set-aside note, the labels set from the
    // text and, of a key with a `high` version, the people tags.
    const listed = ["kind:observation", "set-aside:priority"];
    const note = "set-aside-note:waiting on the vendor";
    const leftOut = [note, "sensitivity:high", "attribute:health", "decision:owner:ka", "decision:maker:lo"];
    const aside = next({ tags: [...listed, ...leftOut] });
    const unserved = { ...aside, version: 3, value: null, tags: listed };
    const redacted = { ...unserved, content_sha256: "s-marker", redacted_at: "2026-01-03T00:00:00Z" };
    const withheld = { ...unserved, content_sha256: "", withheld: "refused" };
    const noValue = { ...unserved, content_sha256: "" };
    for (const unread of [redacted, withheld, noValue]) {
      expect(historyChange(unread, [aside])).toEqual([]);
      expect(historyChange({ ...aside, version: 4 }, [unread])).toEqual([]);
      // Any other tag is compared.
      expect(historyChange({ ...aside, version: 4, tags: [...listed, ...leftOut, "owner:new"] }, [unread])).toEqual([
        "tags +owner:new",
      ]);
    }
    expect(historyChange({ ...aside, version: 3, tags: [...listed, ...leftOut.slice(1)] }, [aside])).toEqual([
      `tags −${note}`,
    ]);
  });

  it("leaves out a tag that holds a label's prefix in another case or past its start, and a people tag in another case", () => {
    // The server drops a tag that holds a label's prefix anywhere and a people tag that
    // starts with its prefix, each compared in lower case.
    const listed = ["kind:observation"];
    const spelled = ["Sensitivity:Medium", " attribute:health", "team-attribute:eu", "Decision:Owner:ka"];
    const full = next({ tags: [...listed, ...spelled] });
    const redacted = {
      ...full,
      version: 3,
      value: null,
      tags: listed,
      content_sha256: "s-marker",
      redacted_at: "2026-01-03T00:00:00Z",
    };
    expect(historyChange(redacted, [full])).toEqual([]);
    expect(historyChange({ ...full, version: 4 }, [redacted])).toEqual([]);
    // Between two versions served with their text every tag is compared.
    expect(historyChange({ ...full, version: 3, tags: listed }, [full])).toEqual([
      `tags ${spelled.map((t) => `−${t}`).join(" ")}`,
    ]);
  });

  it("names a second verifier within the same second", () => {
    const v1 = next({ verified_at: "2026-01-02T00:00:00Z", verified_by: "human:reviewer1" });
    expect(historyChange({ ...v1, version: 3, verified_by: "human:reviewer2" }, [v1])).toEqual([
      "re-verified by human:reviewer2",
    ]);
  });

  // The history serves `verified_sha256` on a version whose text it names: a revision of
  // an attested text carries the attestation's verifier and time, and no hash.
  const attested = next({ verified_at: "2026-01-02T00:00:00Z", verified_by: "human:r", verified_sha256: "s1" });
  const edited = { ...attested, version: 3, value: "edited", content_sha256: "s2", verified_sha256: "" };

  it("names a re-attestation of edited content by the same verifier within the same second", () => {
    expect(historyChange({ ...edited, version: 4, verified_sha256: "s2" }, [edited, attested])).toEqual([
      "re-verified by human:r",
    ]);
  });

  it("names no re-verification on a revision of an attested text", () => {
    expect(historyChange(edited, [attested])).toEqual([]);
  });

  it("names no re-verification on a revision that restores the attested text", () => {
    // It carries the attested text's hash again, and nobody attested again.
    expect(historyChange({ ...attested, version: 4 }, [edited, attested])).toEqual([]);
  });

  it("compares no attested hash with a version listed without its text", () => {
    const redacted = { ...edited, value: null, content_sha256: "s-marker", redacted_at: "2026-01-03T00:00:00Z" };
    expect(historyChange(redacted, [attested])).toEqual([]);
    // Such a version carries no hash: the nearest one listed before it is compared.
    const reattested = { ...edited, version: 4, verified_sha256: "s2" };
    expect(historyChange(reattested, [redacted, attested])).toEqual(["re-verified by human:r"]);
    // Who attested is served on every version.
    expect(historyChange({ ...redacted, verified_by: "human:r2" }, [attested])).toEqual(["re-verified by human:r2"]);
  });

  it("names a lock update that keeps its mode", () => {
    const finite = next({ lock_mode: "no_delete", lock_until: "2026-01-02T00:10:00Z", lock_reason: "audit" });
    expect(historyChange({ ...finite, version: 3, lock_until: null, lock_reason: "hold" }, [finite])).toEqual([
      "lock extended indefinitely",
    ]);
    expect(historyChange({ ...finite, version: 3, lock_until: "2026-01-03T00:00:00Z" }, [finite])).toEqual([
      "lock extended",
    ]);
    expect(historyChange({ ...finite, version: 3, lock_reason: "hold" }, [finite])).toEqual(["lock updated"]);
  });

  it("names no lock update beside a version listed without its text", () => {
    // Such a version carries the lock's mode and end, and no reason.
    const locked = next({ lock_mode: "no_delete", lock_reason: "audit" });
    const unserved = { ...locked, version: 3, value: null, lock_reason: "" };
    const redacted = { ...unserved, content_sha256: "s-marker", redacted_at: "2026-01-03T00:00:00Z" };
    const withheld = { ...unserved, content_sha256: "", withheld: "refused" };
    const noValue = { ...unserved, content_sha256: "" };
    for (const unread of [redacted, withheld, noValue]) {
      expect(historyChange(unread, [locked])).toEqual([]);
      expect(historyChange({ ...locked, version: 4 }, [unread])).toEqual([]);
    }
    expect(historyChange({ ...redacted, lock_until: "2026-01-04T00:00:00Z" }, [locked])).toEqual(["lock shortened"]);
  });

  it("says a same-value version changed metadata when no field it reads differs", () => {
    expect(historyChange(next({}), [base])).toEqual(["metadata updated"]);
    expect(historyChange(next({ value: "new", content_sha256: "s2" }), [base])).toEqual([]);
    expect(historyChange(base, [])).toEqual([]);
    // Two redacted versions carry the marker's hash, whatever their texts were.
    const redacted = next({ value: "[REDACTED]", content_sha256: "s-marker", redacted_at: "2026-01-03T00:00:00Z" });
    expect(historyChange({ ...redacted, version: 3 }, [redacted])).toEqual([]);
  });
});

describe("earlierVersions", () => {
  it("skips other writers' rows of the key", () => {
    const rows = [
      next({ version: 3, tags: ["owner:new"] }),
      next({ memory_id: "m-b", version: 2, verified_at: "2026-01-02T00:00:00Z", lock_mode: "frozen" }),
      { ...base, version: 2, tags: ["owner:mid"] },
      { ...base, tags: ["owner:old"] },
    ];
    expect(earlierVersions(rows, 0)).toEqual([rows[2], rows[3]]);
    expect(earlierVersions(rows, 1)).toEqual([]);
    expect(earlierVersions(rows, 3)).toEqual([]);
  });
});

describe("listedWithoutText", () => {
  it("holds for a redacted version, a withheld one and one with no value read", () => {
    expect(listedWithoutText(base)).toBe(false);
    expect(listedWithoutText({ ...base, redacted_at: "2026-01-03T00:00:00Z" })).toBe(true);
    expect(listedWithoutText({ ...base, withheld: "refused" })).toBe(true);
    expect(listedWithoutText({ ...base, value: null, content_sha256: "" })).toBe(true);
    // A version with a value and no hash field is one listed with its text.
    expect(listedWithoutText({ ...base, content_sha256: undefined })).toBe(false);
  });
});
