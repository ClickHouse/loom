// A namespace admin's live source row as `live.source.list` answers it, for the Live tab's
// tests; each test overrides what it is about.
import type { LiveSourceRow } from "../api/live";
import { LIMIT_DEFAULTS } from "../lib/liveSources";

export function liveRow(over: Partial<LiveSourceRow> = {}): LiveSourceRow {
  return {
    name: "events",
    source_id: "src_1",
    engine: "clickhouse",
    credential_mode: "service",
    generation: 1,
    check_state: "ready",
    serving: "ready",
    checked_at: "2026-12-01T10:00:00Z",
    check_ok_at: "2026-12-01T10:00:00Z",
    check_expires_at: "2026-12-02T10:00:00Z",
    objects: ["analytics.events"],
    cluster_reads: false,
    active_spec: "",
    pending_spec: "",
    operations: [],
    ad_hoc_sql: false,
    checks: [],
    host: "db.example.com",
    login: "reader",
    port: 9440,
    secure: true,
    database: "analytics",
    replica_hosts: [],
    limits: { ...LIMIT_DEFAULTS },
    attested_objects: [],
    value_columns: [],
    required_filters: {},
    ad_hoc_sql_stored: false,
    ad_hoc_sql_off: null,
    ...over,
  };
}
