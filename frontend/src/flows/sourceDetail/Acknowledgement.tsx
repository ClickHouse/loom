import { useState } from "react";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert, MetaRow } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { humanizeError } from "../../lib/errorWords";
import { listTimeTitle } from "../../lib/format";
import { actorName } from "../../lib/grantSubject";
import { type AccessRule, readerPolicyShort, renewMessage } from "../../lib/knowledgeSources";

/**
 * The acknowledgement of a collection-wide source that takes one (the rule's
 * `acknowledgement`), in the Library column's words, and its administrator's Renew: a dry
 * run of `knowledge.source.update` answers what the source exposes and its readers now,
 * and the confirm sends its hash as `collection_wide_ack`, which stores the
 * acknowledgement at today's count. A worker source that has not declared its upstream's
 * rights says so, and where: its assigner's Edit assignment, which then asks for the
 * acknowledgement the declaration needs; one that has shows its declaration, who made it
 * and when.
 * A due source names its deadline, and one past it is withheld: a banner every reader
 * sees says it serves nothing until an admin acts. Any other source shows no row.
 */
export function Acknowledgement({
  org,
  namespace,
  name,
  rule,
  admin,
  worker = false,
  onRenewed,
}: {
  org: string;
  namespace: string;
  name: string;
  rule: AccessRule | null | undefined;
  admin: boolean;
  /** A source assigned to a worker, whose rule states its declaration once it holds one. */
  worker?: boolean;
  /** The server stored the renewed acknowledgement. */
  onRenewed: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const state = rule?.reader_policy === "collection_wide" ? rule.acknowledgement : null;
  if (!rule || !state || (!rule.acknowledged_at && !admin && state !== "withheld")) return null;
  // A withheld worker source with no declaration waits for that first, which Renew cannot give.
  const undeclared = state === "declaration_due" || (state === "withheld" && worker && !rule.upstream_rights);
  const renew = async () => {
    setBusy(true);
    setError(null);
    try {
      const id = { org, namespace };
      const preview = await updateKnowledgeSource(id, name, { dry_run: true });
      if (!preview.ack_hash) return;
      const ok = await confirmAction({
        title: "Renew the acknowledgement?",
        message: renewMessage(preview.reader_count ?? 0, preview.exposure ?? null),
        confirmLabel: "Renew",
      });
      if (!ok) return;
      await updateKnowledgeSource(id, name, { collection_wide_ack: preview.ack_hash });
      onRenewed();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const declared = declarationWords(rule);
  return (
    <MetaRow label="Acknowledgement">
      {state === "withheld" && <Alert role="status" state="danger" text={withheldWords(rule, undeclared)} />}
      <span>{acknowledgementWords(rule, state, undeclared)}</span>
      {declared && <div>{declared}</div>}
      {admin && !undeclared && (
        <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void renew()}>
          Renew
        </BusyButton>
      )}
      {error !== null && <Alert role="alert" state="danger" text={humanizeError(error)} />}
    </MetaRow>
  );
}

/** The banner of a source past its deadline: since when, and what serves it again. */
function withheldWords(rule: AccessRule, undeclared: boolean): string {
  const since = rule.acknowledgement_due_at ? ` since ${listTimeTitle(rule.acknowledgement_due_at)}` : "";
  const act = undeclared
    ? "its upstream rights are declared in Edit assignment"
    : "an admin renews its acknowledgement";
  return `Withheld${since}: it serves nothing and syncs nothing new until ${act}.`;
}

/** The declaration a worker source holds, who made it and when; "" for none. */
function declarationWords(rule: AccessRule): string {
  if (!rule.upstream_rights) return "";
  const what = rule.upstream_rights === "per_item" ? "restricted per item" : "not restricted per item";
  const by = rule.upstream_rights_by ? ` by ${actorName(rule.upstream_rights_by)}` : "";
  const at = rule.upstream_rights_at ? ` ${listTimeTitle(rule.upstream_rights_at)}` : "";
  return by || at ? `Upstream rights: ${what}, declared${by}${at}` : `Upstream rights: ${what}`;
}

// A worker source with no declaration: its assigner declares it in Edit assignment.
export const DECLARATION_DUE = "Upstream rights not declared: declare them in Edit assignment";

/** The row's words: the Library column's for a held acknowledgement, saying when a grant
 *  since makes it due, and by when a due source must be acknowledged or declared. */
function acknowledgementWords(
  rule: AccessRule,
  state: NonNullable<AccessRule["acknowledgement"]>,
  undeclared: boolean,
): string {
  const by =
    state !== "withheld" && rule.acknowledgement_due_at ? ` by ${listTimeTitle(rule.acknowledgement_due_at)}` : "";
  if (undeclared) return `${DECLARATION_DUE}${by}`;
  if (!rule.acknowledged_at) return `Not acknowledged${by ? ` · due${by}` : ""}`;
  return state === "ok" ? readerPolicyShort(rule) : `${readerPolicyShort(rule)} · renewal due${by}`;
}
