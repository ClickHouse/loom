// A decision sample's report: per origin, every figure as its value and Wilson 95%
// interval with its state at the decision quality gate, then decision precision and
// recall per source, then the origins whose public stratum passed. Every number is the
// server's; nothing here computes a figure.
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Table } from "@clickhouse/click-ui/Table";
import {
  type DecisionSample,
  type Figure,
  type FigureState,
  inOriginOrder,
  type OriginFigures,
} from "../../api/decisionStrata";
import { SectionHeading } from "../../components/ui";
import { originName } from "../../lib/decisionStrataWords";
import { fmtInt } from "../../lib/format";

/** Each figure's printed name, in the order a table lists them. */
export const FIGURES: readonly (readonly [keyof OriginFigures, string])[] = [
  ["decision_precision", "Decision precision"],
  ["decision_recall", "Decision recall"],
  ["maker_precision", "Decision-maker precision"],
  ["owner_precision", "Owner precision"],
  ["owner_recall", "Owner recall"],
  ["due_precision", "Due precision"],
  ["lineage_precision", "Lineage precision"],
  ["lineage_recall", "Lineage recall"],
];

/** A figure's state as a badge: a pass, below the gate, or over too few items to compare
 *  (which never alerts). Not measured shows only on a report stored before every people
 *  field could be corrected. */
const STATES: Record<FigureState, { text: string; state: BadgeState }> = {
  pass: { text: "Pass", state: "success" },
  fail: { text: "Below the gate", state: "danger" },
  too_few: { text: "Too few", state: "neutral" },
  not_measured: { text: "Not measured", state: "neutral" },
};

/** `v` in whole percents, rounded by `round`; the float noise of `v * 100` (0.29 makes
 *  28.999…) is cut first, so a bound on a whole percent stays on it. */
const percent = (v: number, round: (x: number) => number) => `${round(Number((v * 100).toFixed(9)))}%`;

/** "82%", or a dash over no items. The value rounds down, as the interval's low end does:
 *  a figure gated on its value prints under a whole-percent threshold it fails. */
export const figureValue = (f: Figure): string => (f.value === null ? "—" : percent(f.value, Math.floor));

/** "74%–88%", or a dash over no items. The low end rounds down and the high end up, so a
 *  printed bound never crosses the gate the figure's state compares it with. */
export const figureInterval = (f: Figure): string =>
  f.ci_low === null || f.ci_high === null ? "—" : `${percent(f.ci_low, Math.floor)}–${percent(f.ci_high, Math.ceil)}`;

export function FigureBadge({ figure }: { figure: Figure }) {
  const s = STATES[figure.state] ?? STATES.too_few;
  return <Badge size="sm" state={s.state} text={s.text} />;
}

/** "Loom's public stratum passed: Meetings, Chat", or "…: none". */
export const publicPassed = (origins: readonly string[]): string =>
  `Loom's public stratum passed: ${origins.length ? origins.map(originName).join(", ") : "none"}.`;

/** One figure as its value and interval, with its state. */
export function FigureCell({ figure }: { figure: Figure }) {
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <span className="tabular">{figureValue(figure)}</span>
      <span className="tabular text-text-muted">{figureInterval(figure)}</span>
      <FigureBadge figure={figure} />
    </span>
  );
}

export function DecisionStrataReport({ sample }: { sample: DecisionSample }) {
  const sources = Object.keys(sample.by_source).sort();
  return (
    <div className="space-y-6">
      {inOriginOrder(Object.keys(sample.figures)).map((origin) => (
        <section key={origin} className="space-y-2">
          <SectionHeading label={originName(origin)} level={3} />
          <Table
            aria-label={`${originName(origin)} figures`}
            size="sm"
            headers={[
              { label: "Figure" },
              { label: "Value" },
              { label: "Interval" },
              { label: "Items" },
              { label: "State" },
            ]}
            rows={FIGURES.map(([key, name]) => {
              const f = sample.figures[origin][key];
              return {
                id: key,
                items: [
                  { label: name },
                  { label: <span className="tabular">{figureValue(f)}</span> },
                  { label: <span className="tabular">{figureInterval(f)}</span> },
                  { label: <span className="tabular">{`${fmtInt(f.hits)} of ${fmtInt(f.n)}`}</span> },
                  { label: <FigureBadge figure={f} /> },
                ],
              };
            })}
          />
        </section>
      ))}
      {sources.length > 0 && (
        <section className="space-y-2">
          <SectionHeading label="By source" level={3} />
          <Table
            aria-label="Figures by source"
            size="sm"
            headers={[{ label: "Source" }, { label: "Decision precision" }, { label: "Decision recall" }]}
            rows={sources.map((source) => ({
              id: source,
              items: [
                { label: <span className="font-mono [overflow-wrap:anywhere]">{source}</span>, overflowMode: "wrap" },
                { label: <FigureCell figure={sample.by_source[source].decision_precision} /> },
                { label: <FigureCell figure={sample.by_source[source].decision_recall} /> },
              ],
            }))}
          />
        </section>
      )}
      <p className="m-0 text-sm text-text-muted">{publicPassed(sample.public_default_origins)}</p>
    </div>
  );
}
