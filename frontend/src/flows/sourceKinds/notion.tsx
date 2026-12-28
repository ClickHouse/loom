/**
 * A page store source's fields: the pages and databases it reads, or, for a source of its
 * whole workspace, the data sources and creators it leaves out, on the add form and in
 * Edit items.
 */
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { NOTION_WORKSPACE_WORDS, notionExclusions, notionWorkspace } from "../../lib/knowledgeSources";
import { ErrorNote } from "../TaskDialogFrame";
import type { KindFieldsProps } from "./index";

/** The pages and databases a new source reads by id, or its workspace's exclusion lists. */
export function NotionItemsFields({ form, set }: KindFieldsProps) {
  if (notionWorkspace(form))
    return (
      <NotionExclusionFields
        idPrefix="ksrc"
        dataSources={form.excludedDataSources}
        creators={form.excludedCreators}
        onDataSources={(v) => set("excludedDataSources", v)}
        onCreators={(v) => set("excludedCreators", v)}
      />
    );
  return (
    <>
      <TextAreaField
        id="ksrc-pages"
        label="Pages (ids or page links, one per line)"
        rows={2}
        className="font-mono"
        value={form.pages}
        onChange={(v) => set("pages", v)}
      />
      <TextAreaField
        id="ksrc-databases"
        label="Databases (ids or database links, one per line; 20 pages and databases in all)"
        rows={2}
        className="font-mono"
        value={form.databases}
        onChange={(v) => set("databases", v)}
      />
    </>
  );
}

/** A page store workspace source's exclusion lists, with the count of exclusions it would
 *  hold (`held`: those it holds already and keeps), on the add form and in Edit items. */
export function NotionExclusionFields({
  idPrefix,
  dataSources,
  creators,
  onDataSources,
  onCreators,
  held = 0,
}: {
  idPrefix: string;
  dataSources: string;
  creators: string;
  onDataSources: (value: string) => void;
  onCreators: (value: string) => void;
  held?: number;
}) {
  const count = held + notionExclusions(dataSources, creators).length;
  return (
    <>
      <TextAreaField
        id={`${idPrefix}-excluded-data-sources`}
        label={NOTION_WORKSPACE_WORDS.dataSources}
        rows={2}
        className="font-mono"
        value={dataSources}
        onChange={onDataSources}
        aria-describedby={`${idPrefix}-excluded-data-sources-note`}
      />
      <p id={`${idPrefix}-excluded-data-sources-note`} className="text-xs text-text-muted">
        {NOTION_WORKSPACE_WORDS.dataSourcesNote}
      </p>
      <TextAreaField
        id={`${idPrefix}-excluded-creators`}
        label={NOTION_WORKSPACE_WORDS.creators}
        rows={2}
        className="font-mono"
        value={creators}
        onChange={onCreators}
        aria-describedby={`${idPrefix}-excluded-creators-note`}
      />
      <p id={`${idPrefix}-excluded-creators-note`} className="text-xs text-text-muted">
        {NOTION_WORKSPACE_WORDS.creatorsNote}
      </p>
      <p className="text-xs text-text-muted" aria-live="polite">
        {NOTION_WORKSPACE_WORDS.count(count)}
      </p>
    </>
  );
}

/** A database's id given as an excluded data source: what to do instead, and a button that
 *  puts its data sources in its place. */
export function DatabaseRefusal({
  refusal,
  onReplace,
}: {
  refusal: { database: string; dataSources: string[] };
  onReplace: () => void;
}) {
  return (
    <div className="space-y-2">
      <ErrorNote>{NOTION_WORKSPACE_WORDS.database}</ErrorNote>
      {refusal.dataSources.length > 0 && (
        <Button type="secondary" htmlType="button" onClick={onReplace}>
          {NOTION_WORKSPACE_WORDS.replace(refusal.dataSources.length)}
        </Button>
      )}
    </div>
  );
}
