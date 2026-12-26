// An answer's charts as Ask AI draws them: each mark from a spec built as the server builds
// one, its accessible name and data table, the colours and markers that tell series apart,
// and every spec outside the server's shape refused before anything is drawn.
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import type { Chart, ChartMark } from "../../api/assistantChat";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import { AnswerChart, DroppedCharts, REASON_WORDS, VEGA_LITE_V5, chartModel } from "./AnswerChart";

type Value = { x?: unknown; y?: unknown; color?: unknown };

/** A spec as server/assistant/app/charts.py's `vega_lite` writes one. */
function specOf(
  mark: ChartMark,
  values: Value[],
  {
    xType = "ordinal",
    x = "month",
    y = "escalations",
    color,
  }: { xType?: string; x?: string; y?: string; color?: string } = {},
) {
  const yAxis = { field: "y", type: "quantitative", title: y };
  const encoding =
    mark === "arc"
      ? { theta: yAxis, color: { field: "x", type: "nominal", sort: null, title: x } }
      : {
          x:
            xType === "ordinal"
              ? { field: "x", type: "ordinal", sort: null, title: x }
              : { field: "x", type: xType, title: x },
          y: yAxis,
          ...(color && {
            color: { field: "color", type: "nominal", title: color },
            ...(mark === "bar" && { xOffset: { field: "color" } }),
          }),
        };
  const data = values.some((v) => typeof v.y === "string")
    ? { values, format: { parse: { y: "number" } } }
    : { values };
  return { $schema: VEGA_LITE_V5, title: "Escalations by month", data, mark: { type: mark }, encoding };
}

const chart = (spec: unknown, points = 0): Chart => ({
  title: "Escalations by month",
  mark: "bar",
  x: "month",
  y: "escalations",
  color: null,
  receipt: "sha256:ab12/40",
  points,
  lowerBound: false,
  spec,
});

const MONTHS: Value[] = [
  { x: "2026-01", y: 12 },
  { x: "2026-02", y: 7 },
  { x: "2026-03", y: 9 },
];
/** Each month split by region, `n` regions. */
const byRegion = (n: number, months = ["2026-01", "2026-02"]): Value[] =>
  months.flatMap((x, i) => Array.from({ length: n }, (_, k) => ({ x, y: i + k + 1, color: `r${k + 1}` })));

const draw = (spec: unknown, points = 0) => render(<AnswerChart chart={chart(spec, points)} />);
const plot = () => screen.getByRole("img");
const marks = (selector: string) => plot().querySelectorAll(selector);

/** The x positions a path's M and L commands visit, in order. */
const pathXs = (d: string) => [...d.matchAll(/[ML](-?[\d.]+),/g)].map((m) => Number(m[1]));

afterEach(cleanup);

describe("each mark", () => {
  it("draws one bar per value, and one per series in each band with a colour", () => {
    draw(specOf("bar", MONTHS));
    expect(marks('[data-mark="bar"]')).toHaveLength(3);
    cleanup();
    draw(specOf("bar", byRegion(2, ["2026-01", "2026-02", "2026-03"]), { color: "region" }));
    expect(marks('[data-mark="bar"]')).toHaveLength(6);
  });

  it("draws one line per series, in time order, labelled by month", () => {
    const values = [
      { x: "2026-03-01", y: 3, color: "eu" },
      { x: "2026-01-01", y: 1, color: "eu" },
      { x: "2026-02-01", y: 2, color: "eu" },
      { x: "2026-01-01", y: 5, color: "us" },
      { x: "2026-02-01", y: 4, color: "us" },
    ];
    draw(specOf("line", values, { xType: "temporal", color: "region" }));
    const lines = [...marks('[data-mark="line"]')];
    expect(lines).toHaveLength(2);
    const xs = pathXs(lines[0].getAttribute("d") ?? "");
    expect(xs).toHaveLength(3);
    expect(xs).toEqual([...xs].sort((a, b) => a - b));
    for (const month of ["Jan 2026", "Feb 2026", "Mar 2026"])
      expect(within(plot()).getByText(month)).toBeInTheDocument();
  });

  it("keeps the data order of an ordinal line and breaks it at a gap", () => {
    draw(
      specOf("line", [
        { x: "c", y: 1 },
        { x: "a", y: null },
        { x: "b", y: 2 },
        { x: "d", y: 3 },
      ]),
    );
    const d = marks('[data-mark="line"]')[0].getAttribute("d") ?? "";
    // c, then a gap at a, then b and d drawn on: two runs.
    expect(d.match(/M/g)).toHaveLength(2);
    expect(pathXs(d)).toEqual([...pathXs(d)].sort((a, b) => a - b));
    expect(marks("[data-marker]")).toHaveLength(3);
  });

  it("draws one marker per point: circles for three series, then squares and triangles", () => {
    const numbered = byRegion(3).map((v, i) => ({ ...v, x: i % 2 }));
    draw(specOf("point", numbered, { xType: "quantitative", color: "region" }));
    expect(marks('[data-marker="circle"]')).toHaveLength(6);
    cleanup();
    draw(specOf("point", byRegion(5), { color: "region" }));
    expect(marks('[data-marker="circle"]')).toHaveLength(6);
    expect(marks('[data-marker="square"]')).toHaveLength(2);
    expect(marks('[data-marker="triangle"]')).toHaveLength(2);
  });

  it("draws a pie slice per value above zero, and lists every category with its value and share", () => {
    draw(
      specOf(
        "arc",
        [
          { x: "eu", y: 3 },
          { x: "us", y: 0 },
          { x: "apac", y: 1 },
        ],
        { x: "region" },
      ),
    );
    expect(marks('[data-mark="slice"]')).toHaveLength(2);
    const legend = screen.getByRole("list", { name: "region" });
    expect(
      within(legend)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["eu: 3 (75%)", "us: 0 (0%)", "apac: 1 (25%)"]);
  });

  it("parses y written as text under the spec's parse rule", () => {
    const model = chartModel(
      specOf("bar", [
        { x: "a", y: "12.50" },
        { x: "b", y: "-3" },
        { x: "c", y: null },
      ]),
    );
    expect(model?.rows.map((r) => r.y)).toEqual([12.5, -3, null]);
    expect(model?.rows.map((r) => r.yText)).toEqual(["12.50", "-3", ""]);
  });
});

describe("its name and data", () => {
  it("is named by its mark, axes, series and points", () => {
    draw(specOf("bar", MONTHS), 3);
    expect(screen.getByRole("img", { name: "Bar chart of escalations by month, 3 points." })).toBeInTheDocument();
    cleanup();
    draw(specOf("bar", byRegion(2, ["2026-01", "2026-02", "2026-03"]), { color: "region" }), 6);
    expect(
      screen.getByRole("img", { name: "Bar chart of escalations by month, by region, 6 points." }),
    ).toBeInTheDocument();
    cleanup();
    const pie = specOf(
      "arc",
      [
        { x: "eu", y: 3 },
        { x: "us", y: 2 },
        { x: "apac", y: 1 },
      ],
      { x: "region" },
    );
    draw(pie, 3);
    expect(screen.getByRole("img", { name: "Pie chart of escalations by region, 3 points." })).toBeInTheDocument();
    cleanup();
    // A chart that reports no point count is named by its rows.
    draw(pie, 0);
    expect(screen.getByRole("img", { name: "Pie chart of escalations by region, 3 points." })).toBeInTheDocument();
  });

  it("opens its values in a table, one row each in data order, and closes it", async () => {
    draw(specOf("bar", byRegion(2), { color: "region" }));
    const toggle = screen.getByRole("button", { name: "Show data" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("table")).toBeNull();
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const table = screen.getByRole("table", { name: "Escalations by month" });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((th) => th.textContent),
    ).toEqual(["month", "escalations", "region"]);
    const rows = [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.children].map((c) => c.textContent));
    expect(rows).toEqual(byRegion(2).map((v) => [v.x, String(v.y), v.color]));
    await userEvent.click(toggle);
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("draws a string that looks like a link as text, and renders no link, image or href", async () => {
    const { container } = draw(specOf("bar", [{ x: "https://example.invalid/a", y: 1 }]));
    expect(within(plot()).getByText("https://example.invalid/a")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Show data" }));
    expect(within(screen.getByRole("table")).getByText("https://example.invalid/a")).toBeInTheDocument();
    expect(container.querySelector("a, image, img, [href], [xlink\\:href], foreignObject")).toBeNull();
  });
});

describe("a spec outside the server's shape", () => {
  const base = () => specOf("bar", MONTHS) as Record<string, unknown> & { data: Record<string, unknown> };
  const refused: [string, () => unknown][] = [
    ["a data URL", () => ({ ...base(), data: { url: "https://example.invalid/data.json" } })],
    ["a named dataset", () => ({ ...base(), data: { name: "rows" } })],
    ["datasets", () => ({ ...base(), datasets: { rows: MONTHS } })],
    ["a transform", () => ({ ...base(), transform: [{ filter: "datum.y > 1" }] })],
    [
      "a link on an axis",
      () => {
        const s = base();
        return { ...s, encoding: { ...(s.encoding as object), x: { field: "x", type: "ordinal", href: "x" } } };
      },
    ],
    ["an image mark", () => ({ ...base(), mark: { type: "image" } })],
    ["another schema", () => ({ ...base(), $schema: "https://vega.github.io/schema/vega/v5.json" })],
    ["an object inside its values", () => ({ ...base(), data: { values: [{ x: { url: "a" }, y: 1 }] } })],
    [
      "10,001 values",
      () => ({ ...base(), data: { values: Array.from({ length: 10_001 }, (_, i) => ({ x: i, y: i })) } }),
    ],
    ["a date parse", () => ({ ...base(), data: { values: [{ x: "a", y: "1" }], format: { parse: { y: "date" } } } })],
    ["text y with no parse rule", () => ({ ...base(), data: { values: [{ x: "a", y: "12" }] } })],
    ["a y that is no number", () => specOf("bar", [{ x: "a", y: "twelve" }])],
    ["a negative slice", () => specOf("arc", [{ x: "a", y: -1 }])],
    ["no spec at all", () => null],
  ];

  it.each(refused)("is refused for %s, and nothing is drawn", (_name, spec) => {
    const { container } = draw(spec());
    expect(screen.getByText("This chart could not be shown.")).toBeInTheDocument();
    expect(container.querySelector("svg")).toBeNull();
  });

  it("draws 10,000 values", () => {
    const values = Array.from({ length: 10_000 }, (_, i) => ({ x: i, y: i }));
    expect(chartModel(specOf("point", values, { xType: "quantitative" }))?.rows).toHaveLength(10_000);
  });
});

describe("colours and markers", () => {
  const paints = (el: Element) => [el.getAttribute("fill"), el.getAttribute("stroke")];

  it("draws one series in the accent and several in the chart colours, in order", () => {
    draw(specOf("bar", MONTHS));
    expect(new Set([...marks('[data-mark="bar"]')].map((b) => b.getAttribute("fill")))).toEqual(
      new Set(["var(--color-accent)"]),
    );
    cleanup();
    draw(specOf("bar", byRegion(3), { color: "region" }));
    expect([...marks('[data-mark="bar"]')].slice(0, 3).map((b) => b.getAttribute("fill"))).toEqual([
      "var(--click-chart-color-default-blue)",
      "var(--click-chart-color-default-teal)",
      "var(--click-chart-color-default-violet)",
    ]);
  });

  it("gives the eighth series the first one's colour and a ring, and paints no hex colour or sunrise", () => {
    const { container } = draw(specOf("point", byRegion(8, ["2026-01"]), { color: "region" }));
    const points = [...marks("[data-marker]")];
    expect(points).toHaveLength(8);
    expect(points[7].getAttribute("data-marker")).toBe("ring");
    expect(points[7].getAttribute("stroke")).toBe(points[0].getAttribute("fill"));
    for (const el of container.querySelectorAll("*"))
      for (const paint of paints(el)) {
        expect(paint ?? "").not.toMatch(/#[0-9a-f]{3,6}/i);
        expect(paint ?? "").not.toMatch(/sunrise/);
      }
  });

  it("draws the fourth line's markers as squares, and shows the square in its legend", () => {
    draw(specOf("line", byRegion(4), { color: "region" }));
    const fourth = plot().querySelector('[data-series="4"]');
    expect(fourth?.querySelectorAll('[data-marker="square"]')).toHaveLength(2);
    const legend = screen.getByRole("list", { name: "region" });
    const item = within(legend).getAllByRole("listitem")[3];
    expect(item).toHaveTextContent("r4");
    expect(item.querySelector('[data-marker="square"]')).not.toBeNull();
  });
});

describe("charts left out", () => {
  it("says why each was left out, in words, and a reason it does not know generally", () => {
    const dropped = [...Object.keys(REASON_WORDS), "constructor", "something_new"].map((reason) => ({
      title: "t",
      reason,
    }));
    render(<DroppedCharts dropped={dropped} />);
    const lines = screen.getAllByText(/^A chart was left out: /).map((p) => p.textContent);
    expect(lines).toEqual([
      "A chart was left out: it named a query this answer did not run.",
      "A chart was left out: it named a column the query did not return.",
      "A chart was left out: its values were not numbers.",
      "A chart was left out: it had more points than one chart may plot.",
      "A chart was left out: it had more series than one chart may draw.",
      "A chart was left out: the answer already had its most charts.",
      "A chart was left out: the query's rows were cut, so it would have missed some.",
      "A chart was left out: it could not be drawn.",
      "A chart was left out: it could not be drawn.",
    ]);
  });
});

describe("accessibility", () => {
  const specs: [ChartMark, unknown][] = [
    ["bar", specOf("bar", byRegion(2), { color: "region" })],
    ["line", specOf("line", byRegion(4), { color: "region" })],
    ["point", specOf("point", MONTHS)],
    [
      "arc",
      specOf(
        "arc",
        [
          { x: "eu", y: 3 },
          { x: "us", y: 1 },
        ],
        { x: "region" },
      ),
    ],
  ];

  it.each(specs)("leaves a %s chart with no axe violation, its table open or closed", async (_mark, spec) => {
    const { container } = draw(spec, 4);
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Show data" }));
    expect(await axeViolations(container)).toEqual([]);
  });
});
