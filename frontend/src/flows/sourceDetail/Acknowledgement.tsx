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
 * and when. A source running a mapped spec declares nothing: Renew acknowledges it.
 * A due source names its deadline in a banner every reader sees, and one past it is
 * withheld: the banner says it serves nothing until an admin acts. One that declares
 * `none` takes the acknowledgement only for what its card says, which the rule does not
 * carry, so its banner also names the declaration that ends a stamp it no longer takes
 * once Renew finds nothing to acknowledge. Any other source shows no row.
 */
export function Acknowledgement({
  org,
  namespace,
  name,
  rule,
  admin,
  declares = false,
  onRenewed,
}: {
  org: string;
  namespace: string;
  name: string;
  rule: AccessRule | null | undefined;
  admin: boolean;
  /** A source assigned to a worker that declares its upstream's rights, whose rule states
   *  the declaration once it holds one: any but one running a mapped spec. */
  declares?: boolean;
  /** The server stored the renewed acknowledgement. */
  onRenewed: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const state = rule?.reader_policy === "collection_wide" ? rule.acknowledgement : null;
  // A deadline ahead or past is told to every reader: the source stops serving at it.
  const banner =
    state === "withheld" || ((state === "ack_due" || state === "declaration_due") && !!rule?.acknowledgement_due_at);
  if (!rule || !state || (!rule.acknowledged_at && !admin && !banner)) return null;
  // A withheld worker source with no declaration waits for that first, which Renew cannot give.
  const undeclared = state === "declaration_due" || (state === "withheld" && declares && !rule.upstream_rights);
  // Its card (mail, ignored access columns) may no longer say it needs the acknowledgement:
  // a stamp left then takes none, and only a declaration of `none` again ends it.
  const redeclare =
    declares && rule.upstream_rights === "none"
      ? `loom knowledge source update --namespace ${namespace} --name ${name} --upstream-rights none`
      : "";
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
      {banner && (
        <Alert
          role="status"
          state={state === "withheld" ? "danger" : "warning"}
          text={bannerWords(rule, state === "withheld", undeclared, redeclare)}
        />
      )}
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

/** The banner of a source with a deadline: by when it must be acknowledged or declared,
 *  or, past it, since when it is withheld; and what keeps it serving, with `redeclare`,
 *  the command that declares `none` again, for a source that declares it. */
function bannerWords(rule: AccessRule, withheld: boolean, undeclared: boolean, redeclare: string): string {
  const due = rule.acknowledgement_due_at ? listTimeTitle(rule.acknowledgement_due_at) : "";
  const renews = "an admin renews its acknowledgement";
  const act = undeclared
    ? "its upstream rights are declared in Edit assignment"
    : redeclare
      ? `${renews} or, where Renew finds nothing to acknowledge, declares its upstream rights again with \`${redeclare}\``
      : renews;
  if (!withheld) {
    return `${undeclared ? "Declaration" : "Acknowledgement"} due by ${due}: from then it serves nothing until ${act}.`;
  }
  return `Withheld${due ? ` since ${due}` : ""}: it serves nothing and syncs nothing new until ${act}.`;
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
