// Applying a card's mode advice: the one update Apply sends for each kind of move, none
// for a move the reader may not set, and the words of the confirm step and of a taken
// Apply.
import { describe, expect, it } from "vitest";
import type { ModeMove, RungView } from "../api/catalog";
import { appliedLine, applyQuestion, moveApply } from "./modeAdvice";

const LIVE: RungView = { name: "live", days: null, ttl_s: null };
const ROLLING: RungView = { name: "rolling", days: 28, ttl_s: null };
const INDEX: RungView = { name: "index", days: null, ttl_s: null };
const move = (over: Partial<ModeMove> = {}): ModeMove => ({
  data_set: "issues",
  current: LIVE,
  to: ROLLING,
  reasons: ["reads_high", "latency_over_share"],
  signals: { live_calls_per_day: 60, live_p95_share: 0.6 },
  applicable: true,
  ...over,
});

describe("moveApply", () => {
  // Fails when a move's rung is rebuilt rather than sent as served, or Apply sends a second
  // field beside it.
  it("sends the move's to unchanged as the data set's mode", () => {
    const m = move();
    const apply = moveApply("notion", m);
    expect(apply).toEqual({
      field: "modes",
      changes: { modes: { issues: { name: "rolling", days: 28, ttl_s: null } } },
    });
    expect(apply?.field === "modes" && apply.changes.modes.issues).toBe(m.to);
  });

  // Fails when a rolling kind's move to a rolling rung sends `modes`, which such a source
  // refuses, or a move to another rung (advised only to a rolling-kind source that keeps no
  // window, which takes `modes`) has no Apply.
  it("sets a rolling kind's window for a move to a rolling rung, and the mode for any other", () => {
    expect(moveApply("gdrive", move())).toEqual({
      field: "kind_options",
      changes: { kind_options: { rolling_days: 28 } },
    });
    expect(moveApply("gdrive", move({ to: INDEX }))).toEqual({
      field: "modes",
      changes: { modes: { issues: INDEX } },
    });
  });

  // Fails when a move the server does not mark applicable (a viewer's, or a role that may
  // not set the mode) gets Apply on any kind.
  it("gives no Apply for a move that is not applicable", () => {
    for (const kind of ["notion", "gdrive", "web"]) expect(moveApply(kind, move({ applicable: false }))).toBeNull();
  });
});

describe("the words", () => {
  // Fails when a rung reads as a code in the question, or the question leaves out that the
  // change is audited.
  it("asks before the change, in words", () => {
    expect(applyQuestion(move())).toBe("Change issues from live to rolling (28 days)? This is audited.");
    expect(applyQuestion(move({ to: { name: "cache", days: null, ttl_s: 900 } }))).toBe(
      "Change issues from live to cache (15 min)? This is audited.",
    );
  });

  // Fails when a taken Apply does not name the source, the data set and the rung set.
  it("says what was changed", () => {
    expect(appliedLine("team-wiki", move())).toBe("Changed issues of team-wiki to rolling (28 days).");
  });
});
