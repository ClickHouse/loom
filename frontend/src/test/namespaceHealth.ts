import type { Calibration, ExtractionBatches, MemoryHealth, UserCorrectionList } from "../api/maintenance";

// The Health tab reads all four reports for a caller who can view the namespace.
export const namespaceReports: Record<string, unknown> = {
  "/v1/memory.health": {
    live: 0,
    recalled_ever: 0,
    silent: 0,
    silent_older: 0,
    silent_share: 0,
    silent_after_days: 30,
    staleness: { expiring_7d: 0 },
  } satisfies MemoryHealth,
  "/v1/calibration.get": {
    source: "scalar",
    embedder_model: "test",
    noise_floor: 0.2,
    abstain_threshold: 0.3,
    conflict_threshold: 0.8,
    duplicate_threshold: 0.95,
  } satisfies Calibration,
  "/v1/memory.extraction_status": { pending: 0, failed: 0, batches: [] } satisfies ExtractionBatches,
  "/v1/memory.user_corrections.list": { counting: true, shown: "own", events: [] } satisfies UserCorrectionList,
};
