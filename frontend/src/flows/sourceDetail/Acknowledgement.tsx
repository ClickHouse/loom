import { useState } from "react";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert, MetaRow } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { humanizeError } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";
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
 * acknowledgement the declaration needs, or the update command a person with the admin
 * role runs, its dry run first wherever the declaration needs the acknowledgement, whose
 * hash it then takes; one that has shows its declaration, who made it and when. A source
 * running a mapped spec declares nothing: Renew acknowledges it. A due source names its deadline in
 * a banner every reader sees, and one past it is withheld: the banner says it serves
 * nothing until a person with the admin role acts. One that declares `none` and whose rule
 * says it needs no acknowledgement now (`acknowledgement_needed`: its card no longer names
 * mail or ignored access columns) holds a stamp no Renew ends: its banner names the
 * declaration of `none` again, a person's act, and Renew says there is nothing to
 * acknowledge. Any other source shows no row.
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
  // What Renew's failure says, in words.
  const [error, setError] = useState<string | null>(null);
  const state = rule?.reader_policy === "collection_wide" ? rule.acknowledgement : null;
  // A deadline ahead or past is told to every reader: the source stops serving at it.
  const banner =
    state === "withheld" || ((state === "ack_due" || state === "declaration_due") && !!rule?.acknowledgement_due_at);
  if (!rule || !state || (!rule.acknowledged_at && !admin && !banner)) return null;
  // A withheld worker source with no declaration waits for that first, which Renew cannot give.
  const undeclared = state === "declaration_due" || (state === "withheld" && declares && !rule.upstream_rights);
  const update = `loom knowledge source update --namespace ${namespace} --name ${name} --upstream-rights`;
  const declare = undeclared ? declareSteps(update, rule.acknowledgement_needed) : "";
  // Its card (mail, ignored access columns) no longer says it needs the acknowledgement: the
  // stamp it holds takes none, and only a person's declaration of `none` again ends it, never
  // an assignment a bot or a service account sends again. A rule that does not say names no
  // declaration: an older server would take it whatever the card says, and on this one it
  // ends nothing where the card it could not read names mail or ignored access columns.
  const redeclare =
    declares && rule.upstream_rights === "none" && rule.acknowledgement_needed === false ? `${update} none` : "";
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
      // Renew of a stamp nothing needs finds nothing to preview: say so, and what ends it.
      setError(redeclare && nothingToPreview(e) ? nothingToAcknowledgeWords(redeclare) : humanizeError(e));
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
          text={bannerWords(rule, state === "withheld", declare, redeclare)}
        />
      )}
      <span>{acknowledgementWords(rule, state, declare)}</span>
      {declared && <div>{declared}</div>}
      {admin && !declare && (
        <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void renew()}>
          Renew
        </BusyButton>
      )}
      {error !== null && <Alert role="alert" state="danger" text={error} />}
    </MetaRow>
  );
}

/** The banner of a source with a deadline: by when it must be acknowledged or declared,
 *  or, past it, since when it is withheld; and what keeps it serving: for a source with no
 *  declaration, `declare`, how a person runs the command that declares it (`declareSteps`);
 *  for one whose stamp nothing needs now, `redeclare`, the command that declares `none`
 *  again; else Renew. */
function bannerWords(rule: AccessRule, withheld: boolean, declare: string, redeclare: string): string {
  const due = rule.acknowledgement_due_at ? listTimeTitle(rule.acknowledgement_due_at) : "";
  const undeclared = !!declare;
  const act = undeclared
    ? `its assigner declares its upstream rights in Edit assignment, or a person with the admin role ${declare}`
    : redeclare
      ? `a person with the admin role declares its upstream rights again with \`${redeclare}\``
      : "a person with the admin role renews its acknowledgement";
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

/** A worker source with no declaration, due `by` a deadline ("" for none): its assigner
 *  declares it in Edit assignment, or a person with the admin role as `declare` says
 *  (`declareSteps`). */
function declarationDueWords(declare: string, by = ""): string {
  const due = by ? ` · due${by}` : "";
  return `Upstream rights not declared${due}: its assigner declares them in Edit assignment, or a person with the admin role ${declare}`;
}

/** How a person runs `update`, the update command that declares the upstream rights. A
 *  declaration that needs the acknowledgement is refused sent alone: its dry run comes
 *  first, then the same command with the hash it printed. `per_item` always needs it, and
 *  `none` when the source needs it as it stands (`needed`, the rule's
 *  `acknowledgement_needed`); a `none` that needs none is sent alone, as its dry run has
 *  nothing to preview. A rule that does not say (an older server, a card that could not be
 *  read) names the dry run for both, and sending neither where it finds nothing. */
function declareSteps(update: string, needed: boolean | null | undefined): string {
  const confirm = "then the same command with `--collection-wide-ack <hash>` in place of `--dry-run`";
  if (needed === false) return `runs \`${update} none\`, or \`${update} per_item --dry-run\` and ${confirm}`;
  const steps = `runs \`${update} <none|per_item> --dry-run\`, ${confirm}`;
  return needed ? steps : `${steps} (or with neither, where the dry run finds nothing to acknowledge)`;
}

/** What Renew says when its dry run finds nothing to preview for a source whose stamp
 *  nothing needs now (`redeclare`, the declaration of `none` that ends it). */
function nothingToAcknowledgeWords(redeclare: string): string {
  return `Nothing to acknowledge: the source needs no acknowledgement now. A person with the admin role ends its deadline by declaring its upstream rights again with \`${redeclare}\`.`;
}

/** Whether `e` is the update's refusal of a dry run that previews nothing. */
function nothingToPreview(e: unknown): boolean {
  return e instanceof ApiError && e.detail.reason === "nothing_to_preview";
}

/** The row's words: the Library column's for a held acknowledgement, saying when a grant
 *  since makes it due, and by when a due source must be acknowledged or declared, with
 *  `declare`, how a person declares a source with no declaration (`declareSteps`). */
function acknowledgementWords(
  rule: AccessRule,
  state: NonNullable<AccessRule["acknowledgement"]>,
  declare: string,
): string {
  const by =
    state !== "withheld" && rule.acknowledgement_due_at ? ` by ${listTimeTitle(rule.acknowledgement_due_at)}` : "";
  if (declare) return declarationDueWords(declare, by);
  if (!rule.acknowledged_at) return `Not acknowledged${by ? ` · due${by}` : ""}`;
  return state === "ok" ? readerPolicyShort(rule) : `${readerPolicyShort(rule)} · renewal due${by}`;
}
