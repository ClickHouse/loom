import { useRef } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { type OntologyEntry, scopeWords } from "../../api/structure";
import { Unavailable } from "../../components/ui";
import { Modal } from "../../components/ui/Modal";
import { parseChTime } from "../../lib/chTime";
import { docsText } from "../../lib/docsText";

/** The fields a copy of an org term keeps of its own, compared with the org's. */
const SHARED_FIELDS = [
  "description",
  "cardinality",
  "usage_notes",
  "parent_type",
  "aliases",
  "transitive",
  "inverse",
  "direction",
  "authority_class",
  "from_types",
  "to_types",
  "attributes",
] as const;

// Per browser: Loom keeps no per-user preference on the server. Versioned, as
// `lib/onboarding.ts` keys its ticks.
const KEPT_PREFIX = "loom_ontology_kept_v1";

/** Where this browser keeps the org version a copy was kept over. */
export function keptKey(scope: { org: string; namespace: string }, e: Pick<OntologyEntry, "kind" | "name">): string {
  return `${KEPT_PREFIX}:${[scope.org, scope.namespace, e.kind, e.name].map(encodeURIComponent).join("/")}`;
}

/**
 * Whether the row says the org changed its term after this copy was made: a namespace's copy
 * of an org term whose org row changed after the copy did, unless this browser kept the copy
 * over that very version (Keep this copy). The next org change shows it again. A store the
 * browser blocks reads as nothing kept.
 */
export function orgChangedCopy(scope: { org: string; namespace: string }, e: OntologyEntry): boolean {
  if (e.origin !== "org" || e.copy_of !== "org") return false;
  const orgAt = parseChTime(e.inherited_updated_at);
  const copyAt = parseChTime(e.updated_at);
  if (!orgAt || !copyAt || orgAt <= copyAt) return false;
  try {
    return localStorage.getItem(keptKey(scope, e)) !== e.inherited_sha256;
  } catch {
    return true;
  }
}

/** Keep the copy over the org version the row read: its line stays away until the org
 *  changes the term again. Not persisted when the browser blocks the store. */
export function keepCopy(scope: { org: string; namespace: string }, e: OntologyEntry): void {
  try {
    localStorage.setItem(keptKey(scope, e), e.inherited_sha256 ?? "");
  } catch {
    // a blocked store: the line shows again on the next read
  }
}

/** A field's value as the table shows it: a list joined, nothing as "none". */
function shown(value: unknown): string {
  if (Array.isArray(value))
    return value.length ? value.map((v) => (typeof v === "string" ? v : JSON.stringify(v))).join(", ") : "";
  if (typeof value === "boolean") return value ? docsText("ui.structure.org_change_yes") : "";
  return value == null ? "" : String(value);
}

/** Each shared field whose value differs between the copy and the org's term now. */
export function changedFields(e: OntologyEntry): { field: string; mine: string; org: string }[] {
  const org = e.inherited ?? {};
  const mine = e as unknown as Record<string, unknown>;
  return SHARED_FIELDS.map((field) => ({ field, mine: shown(mine[field]), org: shown(org[field]) })).filter(
    (row) => row.mine !== row.org,
  );
}

/**
 * Review org change on a namespace's copy of an org term the org changed after the copy:
 * the copy beside the org's term, one row per shared field that differs, with Follow the
 * org (which drops the copy, so the org's later changes reach it again), Keep this copy
 * (kept in this browser, so the row's line stays away until the next org change) and
 * Cancel. A viewer may compare and keep, as keeping writes only to this browser; Follow the
 * org is unavailable with its role reason. The focus goes back to the opener (`Modal`),
 * unless `onCloseAutoFocus` places it.
 */
export function OrgChangeDialog({
  scope,
  entry,
  followReason,
  busy,
  onFollow,
  onKeep,
  onClose,
  onCloseAutoFocus,
}: {
  scope: { org: string; namespace: string };
  entry: OntologyEntry;
  /** The role reason Follow the org is unavailable with; null for an admin. */
  followReason: string | null;
  busy: boolean;
  onFollow: () => void;
  onKeep: () => void;
  onClose: () => void;
  /** Where the focus goes as the dialog closes, in place of its opener. */
  onCloseAutoFocus?: (e: Event) => void;
}) {
  const cancel = useRef<HTMLButtonElement>(null);
  const rows = changedFields(entry);
  const words = { name: entry.name, org: scope.org, namespace: scopeWords(scope) };
  return (
    <Modal
      open
      onOpenAutoFocus={(e) => {
        e.preventDefault();
        cancel.current?.focus();
      }}
      onOpenChange={(v) => !v && onClose()}
      onCloseAutoFocus={onCloseAutoFocus}
      title={docsText("ui.structure.org_change_title", words)}
      description={docsText("ui.structure.org_change_body", words)}
      className="w-full max-w-[640px]"
    >
      <table className="mt-4 w-full text-left text-sm">
        <thead>
          <tr>
            <th scope="col" className="pr-3 font-normal text-text-muted">
              {docsText("ui.structure.org_change_field")}
            </th>
            <th scope="col" className="pr-3 font-normal text-text-muted">
              {docsText("ui.structure.org_change_mine")}
            </th>
            <th scope="col" className="font-normal text-text-muted">
              {docsText("ui.structure.org_change_org")}
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.field} className="align-top">
              <th scope="row" className="pr-3 font-mono text-xs font-normal">
                {r.field}
              </th>
              <td className="break-words pr-3">{r.mine || docsText("ui.structure.org_change_none")}</td>
              <td className="break-words">{r.org || docsText("ui.structure.org_change_none")}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="mt-4 flex flex-wrap justify-end gap-2">
        <Button ref={cancel} type="secondary" htmlType="button" onClick={onClose}>
          {docsText("ui.dialog.cancel")}
        </Button>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={onKeep}>
          {docsText("ui.structure.org_change_keep")}
        </Button>
        <Unavailable reason={followReason}>
          <Button type="primary" htmlType="button" disabled={busy} onClick={onFollow}>
            {docsText("ui.structure.inherited.follow_org")}
          </Button>
        </Unavailable>
      </div>
    </Modal>
  );
}
