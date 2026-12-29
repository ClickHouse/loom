import { useState } from "react";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert, MetaRow } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { humanizeError } from "../../lib/errorWords";
import { type AccessRule, readerPolicyShort, renewMessage } from "../../lib/knowledgeSources";

/**
 * The acknowledgement of a collection-wide source that takes one (the rule's
 * `acknowledgement`), in the Library column's words, and its administrator's Renew: a dry
 * run of `knowledge.source.update` answers what the source exposes and its readers now,
 * and the confirm sends its hash as `collection_wide_ack`, which stores the
 * acknowledgement at today's count. A worker source that has not declared its upstream's
 * rights says so, and where: its assigner's Edit assignment, which then asks for the
 * acknowledgement the declaration needs. Any other source shows no row.
 */
export function Acknowledgement({
  org,
  namespace,
  name,
  rule,
  admin,
  onRenewed,
}: {
  org: string;
  namespace: string;
  name: string;
  rule: AccessRule | null | undefined;
  admin: boolean;
  /** The server stored the renewed acknowledgement. */
  onRenewed: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const state = rule?.reader_policy === "collection_wide" ? rule.acknowledgement : null;
  if (!rule || !state || (!rule.acknowledged_at && !admin)) return null;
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
  return (
    <MetaRow label="Acknowledgement">
      <span>{acknowledgementWords(rule, state)}</span>
      {admin && state !== "declaration_due" && (
        <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void renew()}>
          Renew
        </BusyButton>
      )}
      {error !== null && <Alert role="alert" state="danger" text={humanizeError(error)} />}
    </MetaRow>
  );
}

// A worker source with no declaration: its assigner declares it in Edit assignment.
export const DECLARATION_DUE = "Upstream rights not declared: declare them in Edit assignment";

/** The row's words: the Library column's for a held acknowledgement, saying when a grant
 *  since makes it due. */
function acknowledgementWords(rule: AccessRule, state: NonNullable<AccessRule["acknowledgement"]>): string {
  if (state === "declaration_due") return DECLARATION_DUE;
  if (!rule.acknowledged_at) return "Not acknowledged";
  return state === "ack_due" ? `${readerPolicyShort(rule)} · renewal due` : readerPolicyShort(rule);
}
