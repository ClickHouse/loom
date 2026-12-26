// The dashboard draws the chat app's chart point for point: the chat app's recorded chart
// (chat_app/tests/fixtures/answers/chart.json) is drawn as each mark, and each drawn mark
// carries one value row of the spec, in order. The chat app's half is
// chat_app/tests/test_charts.py. The file is absent from a frontend-only checkout, which
// skips this.
import { afterEach, describe, expect, it } from "vitest";
import { type ChartMark, chartOf } from "../../api/assistantChat";
import { cleanup, render, screen } from "../../test/rtl";
import { repositoryText } from "../../test/opNames";
import { AnswerChart } from "./AnswerChart";

type Value = { x: string | number; y: string | number; color?: string };
type Spec = { data: { values: Value[] }; mark: { type: ChartMark }; encoding: Record<string, unknown> };

const fixtureText = await repositoryText("chat_app", "tests/fixtures/answers/chart.json");

/** The recorded spec drawn as `mark`, its encoding as the server writes one for that mark. */
function asMark(spec: Spec, mark: ChartMark): Spec {
  const { x, y } = spec.encoding as { x: { title: string }; y: unknown };
  const encoding =
    mark === "arc" ? { theta: y, color: { field: "x", type: "nominal", sort: null, title: x.title } } : spec.encoding;
  return { ...spec, mark: { type: mark }, encoding };
}

afterEach(cleanup);

describe("the chat app's chart in the dashboard", () => {
  it.skipIf(fixtureText === null).each(["bar", "line", "point", "arc"] as const)(
    "draws one %s mark per value row, in order",
    (mark) => {
      if (fixtureText === null) return;
      const recorded = chartOf((JSON.parse(fixtureText) as { chart: unknown }).chart);
      if (recorded === null) throw new Error("the recorded chart does not parse");
      const spec = asMark(recorded.spec as Spec, mark);
      render(<AnswerChart chart={{ ...recorded, mark, spec }} />);
      const drawn = [...screen.getByRole("img").querySelectorAll("[data-x]")].map((el) => [
        el.getAttribute("data-x"),
        el.getAttribute("data-y"),
        el.getAttribute("data-series"),
      ]);
      expect(drawn).toEqual(spec.data.values.map((v) => [String(v.x), String(v.y), v.color ?? ""]));
    },
  );
});
