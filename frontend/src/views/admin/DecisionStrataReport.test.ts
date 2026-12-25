import { describe, expect, it } from "vitest";
import { figure } from "../../test/decisionStrata";
import { figureInterval, figureValue } from "./DecisionStrataReport";

// How a report prints a figure. These fail when a printed bound crosses a whole percent the
// interval does not reach, so a low end under a gate reads as on it, or when float noise
// moves a bound that sits on a whole percent.

describe("figureInterval", () => {
  it("rounds the low end down and the high end up", () => {
    expect(figureInterval(figure({ ci_low: 0.846, ci_high: 0.951 }))).toBe("84%–96%");
  });

  it("keeps a bound on a whole percent where it is", () => {
    // 0.29 * 100 is 28.999… in floating point.
    expect(figureInterval(figure({ ci_low: 0.29, ci_high: 0.85 }))).toBe("29%–85%");
  });

  it("prints a dash over no items", () => {
    expect(figureInterval(figure({ ci_low: null, ci_high: null }))).toBe("—");
  });
});

describe("figureValue", () => {
  it("rounds to the nearest whole percent", () => {
    expect(figureValue(figure({ value: 0.846 }))).toBe("85%");
    expect(figureValue(figure({ value: null }))).toBe("—");
  });
});
