import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { type FacetExplain, getKnowledge } from "../../api/knowledge";
import { docsText } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { FoldedPanel } from "./FoldedPanel";

function PropertyTable({ properties }: { properties: Record<string, string> }) {
  const rows = Object.entries(properties);
  return (
    <table className="native-table text-xs">
      <caption className="sr-only">{docsText("ui.links.properties")}</caption>
      <thead>
        <tr>
          <th scope="col">{docsText("ui.links.property")}</th>
          <th scope="col">{docsText("ui.links.value")}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(([key, value]) => (
          <tr key={key}>
            <th scope="row" className="align-top font-mono font-normal">
              {key}
            </th>
            <td className="break-words">{value}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** Where one value came from: its rule and input, then the text at its span in a quote,
 *  else the map entry, template generation or derived inputs the entry names. */
function ExplainLine({ entry }: { entry: FacetExplain }) {
  const where = docsText("ui.facets.from", { rule: entry.rule_id, input: entry.input });
  let detail = "";
  if (entry.entry != null) detail = docsText("ui.facets.entry", { n: String(entry.entry) });
  else if (entry.generation) detail = docsText("ui.facets.generation", { generation: entry.generation });
  else if (entry.inputs?.length) detail = docsText("ui.facets.inputs", { inputs: entry.inputs.join(", ") });
  return (
    <span className="block text-text-muted">
      {where}
      {entry.excerpt ? (
        <q className="ml-1 break-words text-text">{entry.excerpt}</q>
      ) : (
        detail && <span className="ml-1">{detail}</span>
      )}
    </span>
  );
}

/** `unserved`: the answer named `explain` in `ignored_args`, an older server's. */
type Explained = { entries: FacetExplain[] } | { error: unknown } | "unserved" | null;

interface FacetBlockProps {
  facets: Record<string, string[]>;
  place: { org: string; namespace: string };
  sourceUri: string;
}

/** The document's facet values by field, and with Explain on, where each came from: read
 *  once per mounted document with `explain: "facets"`, and kept while the toggle turns off
 *  and on again. */
function FacetBlock({ facets, place, sourceUri }: FacetBlockProps) {
  const [on, setOn] = useState(false);
  // The explain reads asked for: none until the first turn-on, one more for each retry.
  const [asked, setAsked] = useState(0);
  const [read, setRead] = useState<Explained>(null);
  useAbortableEffect(
    async (signal, live) => {
      if (asked === 0) return;
      setRead(null);
      try {
        const answer = await getKnowledge(place, sourceUri, { explain: "facets", signal });
        if (!live()) return;
        if (answer.ignored_args?.includes("explain")) {
          setRead("unserved");
          setOn(false);
        } else {
          setRead({ entries: answer.facet_explain ?? [] });
        }
      } catch (error) {
        if (live()) setRead({ error });
      }
    },
    [asked, place.org, place.namespace, sourceUri],
  );
  const toggle = () => {
    if (on) return setOn(false);
    setOn(true);
    if (asked === 0 || read === "unserved") setAsked((n) => n + 1);
  };
  const explained = on && read !== null && read !== "unserved" && "entries" in read ? read.entries : null;
  const explainOf = (field: string, value: string) =>
    explained?.filter((e) => e.field === field && e.value === value) ?? [];
  return (
    <div className="mt-3 space-y-2">
      <div>
        <Button type="secondary" htmlType="button" aria-pressed={on} onClick={toggle}>
          {docsText("ui.facets.explain")}
        </Button>
      </div>
      <div aria-live="polite" className="text-xs">
        {on && read === null && <p className="m-0 text-text-muted">{docsText("ui.facets.explain_loading")}</p>}
        {read === "unserved" && <p className="m-0 text-text-muted">{docsText("ui.facets.explain_unserved")}</p>}
      </div>
      {on && read !== null && read !== "unserved" && "error" in read && (
        <div role="alert" className="space-y-1 text-xs">
          <p className="m-0 text-danger">{errorLine(read.error, { read: true })}</p>
          <Button type="secondary" htmlType="button" onClick={() => setAsked((n) => n + 1)}>
            {docsText("ui.facets.explain_retry")}
          </Button>
        </div>
      )}
      <table className="native-table text-xs">
        <caption className="text-left font-semibold">{docsText("ui.facets.title")}</caption>
        <thead>
          <tr>
            <th scope="col">{docsText("ui.facets.field")}</th>
            <th scope="col">{docsText("ui.facets.values")}</th>
          </tr>
        </thead>
        <tbody>
          {Object.entries(facets).map(([field, values]) => (
            <tr key={field}>
              <th scope="row" className="align-top font-mono font-normal">
                {field}
              </th>
              <td className="break-words">
                {explained
                  ? values.map((value) => (
                      <span key={value} className="block">
                        {value}
                        {explainOf(field, value).map((e) => (
                          <ExplainLine key={`${e.rule_id}:${e.input}`} entry={e} />
                        ))}
                      </span>
                    ))
                  : values.join(", ")}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export interface PropertiesPanelProps {
  /** `knowledge.get`'s `properties`. */
  properties: Record<string, string> | null | undefined;
  /** `knowledge.get`'s `facets`. */
  facets?: Record<string, string[]> | null;
  /** The document, for Explain's read of where each facet value came from. */
  place: { org: string; namespace: string };
  sourceUri: string;
}

/** The frontmatter properties of the revision read, and the facet values its source's
 *  profile read of it, as `knowledge.get` serves them. A document with neither (a copy of
 *  a source has no properties) and a server that serves neither show no panel. */
export function PropertiesPanel({ properties, facets, place, sourceUri }: PropertiesPanelProps) {
  const hasProperties = !!properties && Object.keys(properties).length > 0;
  const hasFacets = !!facets && Object.keys(facets).length > 0;
  if (!hasProperties && !hasFacets) return null;
  return (
    <FoldedPanel name="properties" label={docsText("ui.links.properties")}>
      {() => (
        <>
          {hasProperties && <PropertyTable properties={properties} />}
          {hasFacets && <FacetBlock facets={facets} place={place} sourceUri={sourceUri} />}
        </>
      )}
    </FoldedPanel>
  );
}
