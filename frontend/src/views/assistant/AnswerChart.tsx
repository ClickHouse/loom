// An answer's charts in Ask AI (the server builds each spec over a query result the answer
// ran, server/assistant/app/charts.py): a whitelist check of the spec, then bars, lines,
// points or a pie drawn as SVG, each with its data in a table a person opens. The spec is
// untrusted, a stored turn's included, so it is checked where it is drawn: anything outside
// the shape the server writes draws nothing, and every value is drawn as text.
import { memo, useId, useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import dayjs from "dayjs";
import utc from "dayjs/plugin/utc";
import { CHART_MARKS, type Chart, type ChartDropped, type ChartMark } from "../../api/assistantChat";
import { isRecord } from "../../lib/guards";

dayjs.extend(utc);

export const VEGA_LITE_V5 = "https://vega.github.io/schema/vega-lite/v5.json";
// The most values one spec may hold, and the longest title or axis title it may carry.
const MAX_VALUES = 10_000;
const MAX_TITLE = 200;
// A number written as text, as the server accepts one for y.
const NUMERIC = /^[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?$/;

type Scalar = string | number | boolean | null;
type XType = "ordinal" | "temporal" | "quantitative";

export interface ChartRow {
  x: Scalar;
  /** y as the spec's format reads it; null is a gap. */
  y: number | null;
  /** y as the data holds it, for the data table. */
  yText: string;
  series: string;
}

/** What a checked spec draws. */
export interface ChartModel {
  title: string;
  mark: ChartMark;
  xTitle: string;
  yTitle: string;
  colorTitle: string | null;
  xType: XType;
  /** One per value, in data order. */
  rows: ChartRow[];
  /** In first-seen order; [""] for one. */
  series: string[];
}

type Plain = Record<string, unknown>;

/** `v` when it is an object that holds no key outside `keys`. */
function only(v: unknown, keys: readonly string[]): Plain | null {
  return isRecord(v) && Object.keys(v).every((k) => keys.includes(k)) ? v : null;
}

const isScalar = (v: unknown): v is Scalar =>
  v === null || typeof v === "string" || typeof v === "boolean" || (typeof v === "number" && Number.isFinite(v));

const isTitle = (v: unknown): v is string => typeof v === "string" && v.length <= MAX_TITLE;

const text = (v: Scalar) => (v === null ? "" : String(v));

/** An encoding channel as the server writes one: on `field`, of one of `types`, titled and
 *  unsorted; null when it holds anything else. */
function channel(v: unknown, field: string, types: readonly string[]): { type: string; title: string } | null {
  const ch = only(v, ["field", "type", "title", "sort"]);
  if (!ch || ch.field !== field || (ch.sort !== undefined && ch.sort !== null)) return null;
  const { type, title } = ch;
  return typeof type === "string" && types.includes(type) && isTitle(title) ? { type, title } : null;
}

type Axes = Pick<ChartModel, "xTitle" | "yTitle" | "colorTitle" | "xType">;

/** A pie's axes: its angle on y, its slices coloured by x, one series of x's categories. */
function pieAxes(e: Plain): Axes | null {
  if (e.x !== undefined || e.y !== undefined || e.xOffset !== undefined) return null;
  const angle = channel(e.theta, "y", ["quantitative"]);
  const slices = channel(e.color, "x", ["nominal"]);
  return angle && slices ? { xTitle: slices.title, yTitle: angle.title, colorTitle: null, xType: "ordinal" } : null;
}

/** The axes of bars, lines or points: x (a bar's in data order), y, and a colour that splits
 *  the rows into series, a bar's standing side by side (`xOffset`). */
function xyAxes(e: Plain, mark: ChartMark): Axes | null {
  if (e.theta !== undefined) return null;
  const x = channel(e.x, "x", mark === "bar" ? ["ordinal"] : ["ordinal", "temporal", "quantitative"]);
  const y = channel(e.y, "y", ["quantitative"]);
  const color = e.color === undefined ? undefined : channel(e.color, "color", ["nominal"]);
  if (!x || !y || color === null) return null;
  if (e.xOffset !== undefined && !(mark === "bar" && color && only(e.xOffset, ["field"])?.field === "color"))
    return null;
  return { xTitle: x.title, yTitle: y.title, colorTitle: color?.title ?? null, xType: x.type as XType };
}

/** The one format a spec may name: y parsed as a number. */
function parsesY(format: unknown): boolean {
  const parse = only(format, ["parse"])?.parse;
  return only(parse, ["y"])?.y === "number";
}

/** A y value as a number, null for a gap, undefined when it is no number: text reads as one
 *  only under the parse rule, written as the server accepts one. */
function yOf(v: Scalar, parse: boolean): number | null | undefined {
  if (v === null || typeof v === "number") return v;
  if (typeof v !== "string" || !parse || !NUMERIC.test(v)) return undefined;
  const n = Number(v);
  return Number.isFinite(n) ? n : undefined;
}

/** What `spec` draws, or null when it holds anything outside the shape the server writes: a
 *  key it does not write, a data URL, a named dataset or a transform, another schema, more
 *  values than one chart may hold, a value that is not a scalar, or a y that is no number. */
export function chartModel(spec: unknown): ChartModel | null {
  const s = only(spec, ["$schema", "title", "data", "mark", "encoding"]);
  if (!s || s.$schema !== VEGA_LITE_V5 || !isTitle(s.title)) return null;
  const mark = only(s.mark, ["type"])?.type;
  if (typeof mark !== "string" || !CHART_MARKS.includes(mark)) return null;
  const data = only(s.data, ["values", "format"]);
  if (!data || !Array.isArray(data.values) || data.values.length > MAX_VALUES) return null;
  const parse = data.format !== undefined;
  if (parse && !parsesY(data.format)) return null;
  const encoding = only(s.encoding, ["x", "y", "color", "xOffset", "theta"]);
  const axes = encoding && (mark === "arc" ? pieAxes(encoding) : xyAxes(encoding, mark as ChartMark));
  if (!axes) return null;
  const rows: ChartRow[] = [];
  const series = new Set<string>();
  for (const value of data.values) {
    const v = only(value, ["x", "y", "color"]);
    if (!v) return null;
    const { x = null, y: written = null, color = null } = v;
    if (!isScalar(x) || !isScalar(written) || !isScalar(color)) return null;
    const y = yOf(written, parse);
    // A slice below zero cannot be drawn.
    if (y === undefined || (mark === "arc" && y !== null && y < 0)) return null;
    const name = axes.colorTitle === null ? "" : text(color);
    series.add(name);
    rows.push({ x, y, yText: text(written), series: name });
  }
  return { title: s.title, mark: mark as ChartMark, ...axes, rows, series: series.size > 0 ? [...series] : [""] };
}

const MARK_WORDS: Record<ChartMark, string> = { bar: "Bar", line: "Line", point: "Point", arc: "Pie" };

/** The chart's accessible name: "Bar chart of escalations by month, by region, 6 points.",
 *  counting the rows when `points` is 0. */
export function chartLabel(model: ChartModel, points: number): string {
  const n = points > 0 ? points : model.rows.length;
  const by = model.colorTitle === null ? "" : `, by ${model.colorTitle}`;
  return `${MARK_WORDS[model.mark]} chart of ${model.yTitle} by ${model.xTitle}${by}, ${n} ${n === 1 ? "point" : "points"}.`;
}

// The drawing, in the SVG's own units, and its plot area inside the margins.
const W = 640;
const H = 320;
const LEFT = 56;
const RIGHT = 16;
const TOP = 16;
const BOTTOM = 48;
const PLOT_W = W - LEFT - RIGHT;
const PLOT_H = H - TOP - BOTTOM;
const PIE_R = 120;
const FONT = 11;
// At most this many x labels show, each cut to LABEL_CHARS, and fewer when they would not
// fit side by side at about CHAR_W a character.
const MAX_X_LABELS = 12;
const LABEL_CHARS = 16;
const CHAR_W = 6.5;

// One series is drawn in the accent, as the dashboard draws a single series. Several, and a
// pie's slices, take these chart colours in turn: red, orange, yellow and sunrise stay out,
// since they carry state and the accent in the dashboard.
const ACCENT = "var(--color-accent)";
const SERIES_COLORS = [
  "var(--click-chart-color-default-blue)",
  "var(--click-chart-color-default-teal)",
  "var(--click-chart-color-default-violet)",
  "var(--click-chart-color-default-green)",
  "var(--click-chart-color-default-fuchsia)",
  "var(--click-chart-color-default-babyblue)",
  "var(--click-chart-color-default-slate)",
];
const MUTED = "var(--color-text-muted)";

type Shape = "circle" | "square" | "triangle" | "diamond" | "cross" | "ring";
// A line's or point's markers: circles for the first three series, then these shapes in
// turn, so a series never differs from another by colour alone.
export const MARKERS: readonly Shape[] = ["square", "triangle", "diamond", "cross", "ring"];

const shapeOf = (k: number): Shape => (k < 3 ? "circle" : MARKERS[(k - 3) % MARKERS.length]);
const colorOf = (k: number, count: number) => (count === 1 ? ACCENT : SERIES_COLORS[k % SERIES_COLORS.length]);
const round = (v: number) => Math.round(v * 100) / 100;

const plainNumber = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const compactNumber = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });
const numberLabel = (v: number) => (Math.abs(v) >= 1e6 ? compactNumber : plainNumber).format(v);

/** About five ticks spanning [lo, hi], on a step of 1, 2 or 5 × 10^k. */
function niceTicks(lo: number, hi: number): number[] {
  const rough = (hi - lo) / 5;
  const unit = 10 ** Math.floor(Math.log10(rough));
  const ratio = rough / unit;
  const step = unit * (ratio >= Math.sqrt(50) ? 10 : ratio >= Math.sqrt(10) ? 5 : ratio >= Math.SQRT2 ? 2 : 1);
  const first = Math.floor(lo / step);
  return Array.from({ length: Math.ceil(hi / step) - first + 1 }, (_, i) =>
    Number(((first + i) * step).toPrecision(12)),
  );
}

/** A linear scale from the span of `ticks` onto [from, to]. */
function linear(ticks: number[], from: number, to: number): (v: number) => number {
  const lo = ticks[0];
  const span = ticks[ticks.length - 1] - lo;
  return (v) => from + ((v - lo) / span) * (to - from);
}

/** The ticks of a span, widened to one unit when it is a single value. */
const spanTicks = (lo: number, hi: number) => (lo === hi ? niceTicks(lo - 1, hi + 1) : niceTicks(lo, hi));

interface Label {
  at: number;
  text: string;
}

interface XAxis {
  /** A row's x position; null when its x cannot be placed (a time that does not parse). */
  at: (r: ChartRow) => number | null;
  labels: Label[];
  /** An ordinal band's width; 0 on a time or number scale. */
  band: number;
}

/** Every k-th label, so at most MAX_X_LABELS show and they fit side by side. */
function thinned(labels: Label[]): Label[] {
  const longest = labels.reduce((n, l) => Math.max(n, Math.min(l.text.length, LABEL_CHARS)), 1);
  const fit = Math.max(1, Math.floor(PLOT_W / (longest * CHAR_W + 8)));
  const k = Math.ceil(labels.length / Math.min(MAX_X_LABELS, fit));
  return labels.filter((_, i) => i % k === 0);
}

const timeOf = (x: Scalar): number | null => {
  if (typeof x !== "string" && typeof x !== "number") return null;
  const t = dayjs.utc(x);
  return t.isValid() ? t.valueOf() : null;
};

const numberOf = (x: Scalar): number | null =>
  typeof x === "number" ? x : typeof x === "string" && NUMERIC.test(x) ? Number(x) : null;

function xAxis(model: ChartModel): XAxis {
  if (model.xType === "ordinal") {
    // Bands in first-seen order: the query's order, never sorted.
    const index = new Map<string, number>();
    const names: string[] = [];
    for (const r of model.rows) {
      const key = JSON.stringify(r.x);
      if (!index.has(key)) {
        index.set(key, names.length);
        names.push(text(r.x));
      }
    }
    const band = PLOT_W / Math.max(1, names.length);
    const centre = (i: number) => LEFT + band * (i + 0.5);
    return {
      at: (r) => centre(index.get(JSON.stringify(r.x)) ?? 0),
      labels: thinned(names.map((name, i) => ({ at: centre(i), text: name }))),
      band,
    };
  }
  // A number or a time scale, each row's value read once.
  const valueOf = model.xType === "temporal" ? timeOf : numberOf;
  const value = new Map(model.rows.map((r) => [r, valueOf(r.x)]));
  const values = [...new Set(value.values())].filter((v): v is number => v !== null).sort((a, b) => a - b);
  const placed = (scale: (v: number) => number) => (r: ChartRow) => {
    const v = value.get(r) ?? null;
    return v === null ? null : scale(v);
  };
  if (model.xType === "quantitative") {
    const ticks = values.length > 0 ? spanTicks(values[0], values[values.length - 1]) : [0, 1];
    const scale = linear(ticks, LEFT, LEFT + PLOT_W);
    return { at: placed(scale), labels: ticks.map((t) => ({ at: scale(t), text: numberLabel(t) })), band: 0 };
  }
  // Labelled at the times the data holds: by month when each is the first of one, else by day.
  const lo = values[0];
  const hi = values[values.length - 1];
  const scale = (t: number) => (lo === hi ? LEFT + PLOT_W / 2 : LEFT + ((t - lo) / (hi - lo)) * PLOT_W);
  const times = values.map((t) => dayjs.utc(t));
  const format = times.every((t) => t.isSame(t.startOf("month"))) ? "MMM YYYY" : "D MMM YYYY";
  return {
    at: placed(scale),
    labels: thinned(times.map((t) => ({ at: scale(t.valueOf()), text: t.format(format) }))),
    band: 0,
  };
}

/** The y scale: a domain from the lowest value or 0 to the highest or 0, on nice ticks. */
function yAxis(rows: ChartRow[]): { ticks: number[]; at: (v: number) => number } {
  let lo = 0;
  let hi = 0;
  for (const r of rows) {
    if (r.y === null) continue;
    lo = Math.min(lo, r.y);
    hi = Math.max(hi, r.y);
  }
  const ticks = spanTicks(lo, hi);
  return { ticks, at: linear(ticks, TOP + PLOT_H, TOP) };
}

/** One series' marker at (x, y), filled in its colour (a cross and a ring are stroked). */
function Marker({ shape, x, y, r, color }: { shape: Shape; x: number; y: number; r: number; color: string }) {
  const tag = { "data-marker": shape };
  switch (shape) {
    case "circle":
      return <circle {...tag} cx={x} cy={y} r={r} fill={color} />;
    case "ring":
      return <circle {...tag} cx={x} cy={y} r={r} fill="none" stroke={color} strokeWidth={1.5} />;
    case "square":
      return <rect {...tag} x={round(x - r)} y={round(y - r)} width={2 * r} height={2 * r} fill={color} />;
    case "triangle":
      return (
        <path
          {...tag}
          d={`M${round(x)},${round(y - r * 1.2)}L${round(x + r * 1.1)},${round(y + r * 0.8)}L${round(x - r * 1.1)},${round(y + r * 0.8)}Z`}
          fill={color}
        />
      );
    case "diamond":
      return (
        <path
          {...tag}
          d={`M${round(x)},${round(y - r * 1.3)}L${round(x + r)},${round(y)}L${round(x)},${round(y + r * 1.3)}L${round(x - r)},${round(y)}Z`}
          fill={color}
        />
      );
    case "cross":
      return (
        <path
          {...tag}
          d={`M${round(x - r)},${round(y)}H${round(x + r)}M${round(x)},${round(y - r)}V${round(y + r)}`}
          fill="none"
          stroke={color}
          strokeWidth={1.5}
        />
      );
  }
}

/** A legend swatch: the series' marker, or a square for bars and slices. */
function Swatch({ shape, color }: { shape: Shape; color: string }) {
  return (
    <svg viewBox="-5 -5 10 10" width={10} height={10} aria-hidden="true" className="shrink-0">
      <Marker shape={shape} x={0} y={0} r={4} color={color} />
    </svg>
  );
}

/** An x label cut to LABEL_CHARS characters, its whole text in its tooltip. */
function XLabel({ label }: { label: Label }) {
  const chars = [...label.text];
  const cut = chars.length > LABEL_CHARS;
  return (
    <text x={round(label.at)} y={TOP + PLOT_H + 16} textAnchor="middle">
      {cut ? `${chars.slice(0, LABEL_CHARS - 1).join("")}…` : label.text}
      {cut && <title>{label.text}</title>}
    </text>
  );
}

/** The marks of bars, lines or points over their axes. */
function Marks({ model, x, y }: { model: ChartModel; x: XAxis; y: (v: number) => number }) {
  const count = model.series.length;
  const seriesOf = new Map(model.series.map((name, k) => [name, k]));
  if (model.mark === "bar") {
    // A band holds one bar per series, side by side.
    const width = (x.band * 0.8) / count;
    const base = y(0);
    return model.rows.map((r, i) => {
      if (r.y === null) return null;
      const k = seriesOf.get(r.series) ?? 0;
      const left = (x.at(r) ?? 0) - x.band * 0.4 + k * width;
      const top = y(r.y);
      return (
        <rect
          key={i}
          data-mark="bar"
          x={round(left)}
          y={round(Math.min(top, base))}
          width={round(Math.max(width - (count > 1 ? 1 : 0), 0.5))}
          height={round(Math.abs(base - top))}
          fill={colorOf(k, count)}
        />
      );
    });
  }
  const placed = model.rows.flatMap((r) => {
    const at = x.at(r);
    return at === null ? [] : [{ r, at }];
  });
  if (model.mark === "point")
    return placed.map(({ r, at }, i) => {
      if (r.y === null) return null;
      const k = seriesOf.get(r.series) ?? 0;
      return <Marker key={i} shape={shapeOf(k)} x={round(at)} y={round(y(r.y))} r={3.5} color={colorOf(k, count)} />;
    });
  // A line per series, in x order on a time or number scale and in data order otherwise; a
  // gap breaks it.
  const runs = new Map(model.series.map((name) => [name, [] as typeof placed]));
  for (const p of placed) runs.get(p.r.series)?.push(p);
  return model.series.map((name, k) => {
    const points = runs.get(name) ?? [];
    if (model.xType !== "ordinal") points.sort((a, b) => a.at - b.at);
    let d = "";
    let pen = false;
    for (const { r, at } of points) {
      if (r.y === null) {
        pen = false;
        continue;
      }
      d += `${pen ? "L" : "M"}${round(at)},${round(y(r.y))}`;
      pen = true;
    }
    const color = colorOf(k, count);
    return (
      <g key={name} data-series={k + 1}>
        <path data-mark="line" d={d} fill="none" stroke={color} strokeWidth={2} />
        {points.map(({ r, at }, i) =>
          r.y === null ? null : (
            <Marker key={i} shape={shapeOf(k)} x={round(at)} y={round(y(r.y))} r={3} color={color} />
          ),
        )}
      </g>
    );
  });
}

/** Bars, lines or points, with the y ticks and grid, the x labels and both axis titles. */
const XYPlot = memo(function XYPlot({ model, label }: { model: ChartModel; label: string }) {
  const y = yAxis(model.rows);
  const x = xAxis(model);
  return (
    <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={label} className="block h-auto w-full">
      <g fontSize={FONT} fill={MUTED}>
        {y.ticks.map((t) => (
          <g key={t}>
            <line x1={LEFT} x2={W - RIGHT} y1={round(y.at(t))} y2={round(y.at(t))} stroke="var(--color-border)" />
            <text x={LEFT - 6} y={round(y.at(t))} textAnchor="end" dominantBaseline="middle">
              {numberLabel(t)}
            </text>
          </g>
        ))}
        {x.labels.map((l, i) => (
          <XLabel key={i} label={l} />
        ))}
        <text x={4} y={10}>
          {model.yTitle}
        </text>
        <text x={LEFT + PLOT_W / 2} y={H - 6} textAnchor="middle">
          {model.xTitle}
        </text>
      </g>
      <Marks model={model} x={x} y={y.at} />
    </svg>
  );
});

/** A pie slice from `from` to `to`, as shares of a turn clockwise from 12 o'clock. */
function slicePath(from: number, to: number): string {
  const cx = W / 2;
  const cy = H / 2;
  if (to - from >= 1 - 1e-9)
    return `M${cx},${cy - PIE_R}A${PIE_R},${PIE_R} 0 1 1 ${cx},${cy + PIE_R}A${PIE_R},${PIE_R} 0 1 1 ${cx},${cy - PIE_R}Z`;
  const edge = (f: number) =>
    `${round(cx + PIE_R * Math.sin(f * 2 * Math.PI))},${round(cy - PIE_R * Math.cos(f * 2 * Math.PI))}`;
  return `M${cx},${cy}L${edge(from)}A${PIE_R},${PIE_R} 0 ${to - from > 0.5 ? 1 : 0} 1 ${edge(to)}Z`;
}

const pieTotal = (rows: ChartRow[]) => rows.reduce((n, r) => n + (r.y ?? 0), 0);

/** A pie of the rows in data order; a slice of no value or 0 is listed, not drawn. */
const Pie = memo(function Pie({ model, label }: { model: ChartModel; label: string }) {
  const total = pieTotal(model.rows);
  let turned = 0;
  return (
    <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={label} className="block h-auto w-full">
      {model.rows.map((r, i) => {
        if (!r.y || total <= 0) return null;
        const from = turned;
        turned += r.y / total;
        return (
          <path
            key={i}
            data-mark="slice"
            d={slicePath(from, turned)}
            fill={SERIES_COLORS[i % SERIES_COLORS.length]}
            stroke="var(--color-surface)"
          />
        );
      })}
    </svg>
  );
});

/** The series of bars, lines or points, or a pie's categories with each value and share. */
function Legend({ model }: { model: ChartModel }) {
  const list = "flex flex-wrap gap-x-3 gap-y-1 text-xs";
  const item = "inline-flex items-center gap-1";
  if (model.mark === "arc") {
    const total = pieTotal(model.rows);
    return (
      <ul aria-label={model.xTitle} className={list}>
        {model.rows.map((r, i) => (
          <li key={i} className={item}>
            <Swatch shape="square" color={SERIES_COLORS[i % SERIES_COLORS.length]} />
            {`${text(r.x)}: ${r.y === null ? "no value" : `${numberLabel(r.y)} (${percent.format(total > 0 ? r.y / total : 0)})`}`}
          </li>
        ))}
      </ul>
    );
  }
  const count = model.series.length;
  if (count < 2) return null;
  return (
    <ul aria-label={model.colorTitle ?? undefined} className={list}>
      {model.series.map((name, k) => (
        <li key={name} className={item}>
          <Swatch shape={model.mark === "bar" ? "square" : shapeOf(k)} color={colorOf(k, count)} />
          {name}
        </li>
      ))}
    </ul>
  );
}

/** The chart's values, one row each in data order. */
function DataTable({ model }: { model: ChartModel }) {
  return (
    <table className="tabular text-left text-xs">
      <caption className="sr-only">{model.title}</caption>
      <thead>
        <tr>
          <th scope="col" className="pr-3 font-medium">
            {model.xTitle}
          </th>
          <th scope="col" className="pr-3 font-medium">
            {model.yTitle}
          </th>
          {model.colorTitle !== null && (
            <th scope="col" className="font-medium">
              {model.colorTitle}
            </th>
          )}
        </tr>
      </thead>
      <tbody>
        {model.rows.map((r, i) => (
          <tr key={i}>
            <th scope="row" className="pr-3 font-normal">
              {text(r.x)}
            </th>
            <td className="pr-3">{r.yText}</td>
            {model.colorTitle !== null && <td>{r.series}</td>}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** One chart of an answer: its title, the drawing, its legend, and its data in a table a
 *  person opens (the drawing is for the eye, the table is what is read). A spec outside the
 *  shape the server writes shows one line and draws nothing. */
export function AnswerChart({ chart }: { chart: Chart }) {
  const model = useMemo(() => chartModel(chart.spec), [chart.spec]);
  const [table, setTable] = useState(false);
  const tableId = useId();
  if (!model) return <p className="mt-2 text-xs text-text-muted">This chart could not be shown.</p>;
  const label = chartLabel(model, chart.points);
  return (
    <figure className="mt-3 space-y-1">
      <figcaption className="text-sm text-text">{model.title}</figcaption>
      {model.mark === "arc" ? <Pie model={model} label={label} /> : <XYPlot model={model} label={label} />}
      <Legend model={model} />
      <Button
        type="empty"
        htmlType="button"
        aria-expanded={table}
        aria-controls={tableId}
        onClick={() => setTable((v) => !v)}
      >
        Show data
      </Button>
      <div id={tableId} hidden={!table}>
        {table && <DataTable model={model} />}
      </div>
    </figure>
  );
}

/** Why the server left a chart out, in words (server/assistant/app/charts.py's reasons). */
export const REASON_WORDS: Readonly<Record<string, string>> = {
  unknown_receipt: "it named a query this answer did not run",
  missing_column: "it named a column the query did not return",
  non_numeric: "its values were not numbers",
  too_many_points: "it had more points than one chart may plot",
  too_many_series: "it had more series than one chart may draw",
  too_many_charts: "the answer already had its most charts",
  rows_cut: "the query's rows were cut, so it would have missed some",
};

/** One muted line per chart the answer left out, with its reason in words. */
export function DroppedCharts({ dropped }: { dropped: readonly ChartDropped[] }) {
  return dropped.map((d, i) => (
    <p key={i} className="mt-1 text-xs text-text-muted">
      {`A chart was left out: ${Object.hasOwn(REASON_WORDS, d.reason) ? REASON_WORDS[d.reason] : "it could not be drawn"}.`}
    </p>
  ));
}
