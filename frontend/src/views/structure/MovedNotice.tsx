import { Button } from "@clickhouse/click-ui/Button";
import type { OntologyEntry, TermMoved } from "../../api/structure";
import { docsText, type DocsTextKey } from "../../lib/docsText";
import { fmtInt, listTime } from "../../lib/format";
import { Alert } from "../../components/ui";

const t = docsText;

/** A save refused because the term changed after it was read, as a sentence: who changed it
 *  and when, under `key` (`ui.structure.moved` or `ui.structure.moved_row`). */
export function movedWords(key: DocsTextKey, moved: TermMoved, name: string): string {
  const by = moved.changed_by || t("ui.structure.moved_someone");
  return t(key, { by, name, ago: listTime(moved.changed_at) });
}

/** The fields Before / Now compares, in the dialog's order, with their labels. */
const FIELDS: [keyof OntologyEntry, DocsTextKey][] = [
  ["status", "ui.structure.status"],
  ["description", "ui.structure.description"],
  ["usage_notes", "ui.structure.notes"],
  ["aliases", "ui.structure.aliases"],
  ["parent_type", "ui.structure.parent_type"],
  ["code_refs", "ui.structure.refs"],
  ["cardinality", "ui.structure.relation_cardinality"],
  ["transitive", "ui.structure.transitive"],
  ["inverse", "ui.structure.relation_inverse"],
  ["direction", "ui.structure.relation_direction"],
  ["authority_class", "ui.structure.relation_authority"],
  ["from_types", "ui.structure.relation_from_types"],
  ["to_types", "ui.structure.relation_to_types"],
  ["attributes", "ui.structure.relation_attributes"],
];

/** A field's value as the table shows it; a term not stored shows each as none. The code
 *  refs count those in repositories the reader cannot read, as the digest does, so a change
 *  to those alone shows too. */
function shown(e: OntologyEntry | null, field: keyof OntologyEntry, status: (e: OntologyEntry) => string): string {
  const v = e?.[field];
  if (e && field === "status") return status(e);
  if (e && field === "code_refs" && e.code_refs_hidden > 0) {
    const hidden = t("ui.structure.refs_hidden", { n: fmtInt(e.code_refs_hidden) });
    return e.code_refs.length ? `${e.code_refs.join(", ")} ${hidden}` : hidden;
  }
  if (typeof v === "boolean") return t(v ? "ui.structure.moved_yes" : "ui.structure.moved_no");
  if (Array.isArray(v)) {
    const items = v.map((x) => (typeof x === "string" ? x : String((x as { name?: unknown }).name ?? "")));
    return items.join(", ") || t("ui.structure.moved_none");
  }
  return typeof v === "string" && v ? v : t("ui.structure.moved_none");
}

/**
 * The term dialog's notice of a save refused because someone changed the term after the
 * dialog opened (409 `ontology_entry_moved`): who and when, then, once the term is read
 * again, the fields that changed between the term as opened and as read, Before and Now,
 * or a line saying the change is to fields the table does not show (an entity kind, an
 * attribute's type). "Save mine over it" saves the form over the change; "Reload" opens the
 * term as read, or reads it again when the read failed (`now` null). `now` is undefined
 * while it is read.
 */
export function MovedNotice({
  name,
  moved,
  opened,
  now,
  status,
  busy,
  onSaveMine,
  onReload,
}: {
  name: string;
  moved: TermMoved;
  /** The term as the dialog opened it; null for a new one. */
  opened: OntologyEntry | null;
  now: OntologyEntry | null | undefined;
  /** A term's status word, as its badge says it. */
  status: (e: OntologyEntry) => string;
  busy: boolean;
  onSaveMine: () => void;
  onReload: () => void;
}) {
  const rows = now ? FIELDS.filter(([f]) => shown(opened, f, status) !== shown(now, f, status)) : [];
  return (
    <div className="space-y-2">
      <Alert role="alert" state="warning" text={movedWords("ui.structure.moved", moved, name)} />
      {now === undefined && <p className="m-0 text-sm text-text-muted">{t("ui.structure.moved_checking")}</p>}
      {now === null && <p className="m-0 text-sm text-text-muted">{t("ui.structure.moved_unread")}</p>}
      {now && rows.length === 0 && <p className="m-0 text-sm text-text-muted">{t("ui.structure.moved_unshown")}</p>}
      {rows.length > 0 && now && (
        <div className="overflow-x-auto">
          <table className="native-table text-sm">
            <caption className="sr-only">{t("ui.structure.what_changed_named", { name })}</caption>
            <thead>
              <tr>
                <th scope="col">{t("ui.structure.moved_field")}</th>
                <th scope="col">{t("ui.structure.diff_before")}</th>
                <th scope="col">{t("ui.structure.diff_now")}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(([field, label]) => (
                <tr key={field}>
                  <th scope="row">{t(label)}</th>
                  <td className="break-words">{shown(opened, field, status)}</td>
                  <td className="break-words">{shown(now, field, status)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="flex flex-wrap gap-2">
        <Button type="secondary" htmlType="button" onClick={onSaveMine} disabled={busy}>
          {t("ui.structure.moved_save_mine")}
        </Button>
        <Button type="secondary" htmlType="button" onClick={onReload} disabled={busy || now === undefined}>
          {t("ui.structure.moved_reload")}
        </Button>
      </div>
    </div>
  );
}
