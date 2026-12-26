import type { OrgChange } from "../../api/structure";
import { docsCount, docsText } from "../../lib/docsText";
import { listTime } from "../../lib/format";

/**
 * A namespace's notice of what its org changed in the org's vocabulary in the last 7 days:
 * the latest changes, each with what it does here (the server's sentence), and how many
 * more there are. None when the org changed nothing.
 */
export function OrgNotice({ org, changes, total }: { org: string; changes: readonly OrgChange[]; total: number }) {
  if (!changes.length) return null;
  const more = Math.max(total - changes.length, 0);
  return (
    <section aria-label={docsText("ui.structure.org_changes_label", { org })} className="mt-1 text-xs">
      <p className="m-0 text-text-muted">
        {docsCount("ui.structure.org_changes", Math.max(total, changes.length), { org })}
      </p>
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
    </section>
  );
}
