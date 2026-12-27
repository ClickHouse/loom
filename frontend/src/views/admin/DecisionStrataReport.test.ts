import { describe, expect, it } from "vitest";
import { figure } from "../../test/decisionStrata";
import { figureInterval, figureValue } from "./DecisionStrataReport";

// How a report prints a figure. These fail when a printed bound or value crosses a whole
// percent the figure does not reach, so a figure under a gate reads as on it, or when float
// noise moves a number that sits on a whole percent.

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
  it("rounds down, so a value just under a whole-percent threshold prints under it", () => {
    expect(figureValue(figure({ value: 0.597 }))).toBe("59%");
    expect(figureValue(figure({ value: 0.896 }))).toBe("89%");
    expect(figureValue(figure({ value: null }))).toBe("—");
  });

  it("keeps a value on a whole percent where it is", () => {
    expect(figureValue(figure({ value: 0.29 }))).toBe("29%");
  });
});
