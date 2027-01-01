import { describe, expect, it } from "vitest";
import type { AuditEntry } from "../api/auditLog";
import { sourcePurge } from "./sourcePurges";

const row = (subject: Record<string, unknown>): AuditEntry => ({
  ts: "2026-04-01 09:41:00",
  event_type: "knowledge.source.copies_purged",
  actor: "worker:knowledge-revocation-purge",
  subject: JSON.stringify(subject),
  request_id: "r-1",
});

const base = {
  source: "notes",
  source_id: "s-1",
  kind: "gdrive",
  cause: "credential_revoked",
  mechanism: "revocation",
  done_at: "2026-04-01T09:40:00+00:00",
};

describe("sourcePurge", () => {
  it("words a revocation purge with the holds that defer copies, and a late one", () => {
    const purge = sourcePurge(row({ ...base, removed: 14, purged: 12, deferred: 2, hold_ids: [3, 7], late: true }));
    expect(purge.source).toBe("notes (Google Drive)");
    expect(purge.doneAt).toBe("2026-04-01T09:40:00+00:00");
    expect(purge.words).toBe(
      "12 copies deleted for good after its credential was revoked; 2 copies deferred by holds H-3, H-7; finished past its due time",
    );
  });

  it("counts a receipt without `purged` as its removed copies less the deferred ones", () => {
    const purge = sourcePurge(row({ ...base, kind: "slack", removed: 5, deferred: 1 }));
    expect(purge.words).toBe(
      "4 copies deleted for good after its credential was revoked; 1 copy deferred by legal holds",
    );
  });

  it("says a receipt served without its counts withholds them, with no number", () => {
    const purge = sourcePurge(row({ ...base, removed: null, purged: null, deferred: null, late: true }));
    expect(purge.words).toBe(
      "Copies deleted for good after its credential was revoked, or deferred by legal holds; counts withheld; finished past its due time",
    );
  });

  it("reads an unreadable subject as nothing deleted, at the row's time", () => {
    const purge = sourcePurge({ ...row({}), subject: "not json" });
    expect(purge.doneAt).toBe("2026-04-01 09:41:00");
    expect(purge.words).toBe("0 copies deleted for good for privacy");
  });
});
