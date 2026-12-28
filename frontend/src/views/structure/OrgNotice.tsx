import { Button } from "@clickhouse/click-ui/Button";
import type { OrgChange } from "../../api/structure";
import { docsCount, docsText } from "../../lib/docsText";
import { fmtInt, listTime } from "../../lib/format";

/**
 * A namespace's notice of what its org changed in the org's vocabulary in the last 7 days:
 * the latest changes, each with what it does here (the server's sentence), and how many
 * more there are. None when the org changed nothing. Show them lists the changed terms
 * (`onShow`); `listed` counts the rows that lists, and when it is fewer than the changes a
 * line says the rest were retired or hidden, and Show them is left out when it lists none.
 */
export function OrgNotice({
  scope,
  changes,
  total,
  listed,
  onShow,
}: {
  scope: { org: string; namespace: string };
  changes: readonly OrgChange[];
  total: number;
  listed: number;
  onShow: () => void;
}) {
  if (!changes.length) return null;
  const { org, namespace } = scope;
  const all = Math.max(total, changes.length);
  const more = all - changes.length;
  return (
    <section aria-label={docsText("ui.structure.org_changes_label", { org })} className="mt-1 text-xs">
      <p className="m-0 text-text-muted">{docsCount("ui.structure.org_changes", all, { org })}</p>
      <ul className="m-0 list-none p-0">
        {changes.map((c) => (
          <li key={`${c.kind}/${c.name}/${c.at}`}>
            {docsText(`ui.structure.org_change.${c.change}`, { name: c.name })}: {c.effect}
            <span className="text-text-muted">
              {" "}
              ({c.by ? docsText("ui.structure.org_change_by", { by: c.by, ago: listTime(c.at) }) : listTime(c.at)})
            </span>
          </li>
        ))}
      </ul>
      {more > 0 && <p className="m-0 text-text-muted">{docsCount("ui.structure.org_changes_more", more)}</p>}
      {listed < all && (
        <p className="m-0 text-text-muted">
          {docsCount("ui.structure.org_changes_listed", listed, { m: fmtInt(all - listed), org, namespace })}
        </p>
      )}
      {listed > 0 && (
        <Button type="secondary" htmlType="button" className="mt-1" onClick={onShow}>
          {docsText("ui.structure.org_changes_show")}
        </Button>
      )}
    </section>
  );
}
