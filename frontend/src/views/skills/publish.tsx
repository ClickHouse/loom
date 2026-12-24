import { useState } from "react";
import {
  decideSkill,
  getNamespace,
  type SkillCheckResponse,
  type SkillSaveResponse,
  type WhoAmI,
  type NamespaceInfo,
} from "../../api";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, errorToastMs } from "../../components/Toast";
import { Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ACCESS_LOADING, callReason } from "../../lib/callReason";
import { humanizeError } from "../../lib/errorWords";
import { allGrants } from "../../lib/grantPages";
import { mySpellings, namesMe } from "../../lib/grantSubject";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { reviewDecided, useIdentity, useStore, type AppState } from "../../lib/state";
import { isPersonSubject } from "../../lib/subjectLabel";
import { reviewQuery, savedToast, signInOff, singleUser, STAYS_DRAFT, reviewLine } from "./revision";

/** Why the caller is no person who can publish, or null: a publish is recorded under a
 *  signed-in person's own name, or as the single user of a server only this machine
 *  reaches, whose whoami carries no subject. */
export function personReason(whoami: WhoAmI | null, signInOffLine: string): string | null {
  if (!whoami) return ACCESS_LOADING;
  if (singleUser(whoami)) return null;
  // The server's sentence for this draft when it answered one, so the page says it once.
  if (signInOff(whoami)) return signInOffLine || STAYS_DRAFT;
  if (!whoami.subject) return "Publishing needs an administrator signed in as a person.";
  if (whoami.is_service_account !== false)
    return "This token is a service account's. Publishing needs an administrator signed in as a person.";
  return null;
}

/** A namespace's review rule as the page read it: on, off, or null while unread, after a
 *  failed read, and from a server that answers no rule. */
export type Rule = "on" | "off" | null;

/** The rule of a namespace.get answer: a namespace with no record holds none, and every
 *  stored word but `off` turns it on (server/memory/domain/review_policy.py). */
export function ruleOf(info: NamespaceInfo | null): Rule {
  if (info === null) return "off";
  const word = info.review_policy;
  if (word === undefined || word === null) return null;
  return word === "" || word === "off" ? "off" : "on";
}

/** A shared namespace can have just one admin. Count the people, not the admins,
 * to keep the review queue available even before a second admin joins. */
export function useSkillSave(namespace: string, open = true) {
  const { org } = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const read = useNamespaceRoleRead(namespace);
  const admin =
    open &&
    personReason(whoami, "") === null &&
    (singleUser(whoami) || (read.role === "admin" && callReason("skill.decide", read, whoami, namespace) === null));
  const subject = whoami?.subject ?? "";
  const key = JSON.stringify([org, namespace, subject]);
  const [choice, setChoice] = useState<{ key: string; rule: Rule; other: boolean } | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      setChoice(null);
      if (!admin || singleUser(whoami)) return;
      const id = { org, namespace };
      let rule: Rule = null;
      try {
        const info = await getNamespace(id, { signal });
        if (!live()) return;
        rule = ruleOf(info);
        let other = info?.visibility === "public";
        if (rule === "off" && info?.visibility === "private") {
          setChoice({ key, rule, other: false });
          const { rows, cut } = await allGrants(id, signal);
          const me = mySpellings(subject, rows);
          other =
            cut ||
            rows.some(
              (r) =>
                r.status === "active" &&
                (r.subject === "everyone" ||
                  r.subject.startsWith("group:") ||
                  (isPersonSubject(r.subject) && !namesMe(r, me))),
            );
        }
        if (live()) setChoice({ key, rule, other });
      } catch {
        // A membership lookup never determines permission to publish.
        if (live()) setChoice({ key, rule, other: false });
      }
    },
    [org, namespace, subject, admin, whoami],
  );
  const scope = choice?.key === key ? choice : null;
  const publish = admin && (singleUser(whoami) || scope?.rule === "off");
  const review = publish && scope?.other && !singleUser(whoami);
  const line = publish
    ? review
      ? `Publish in ${namespace} yourself or leave a draft in the review queue. An administrator can publish it later.`
      : `Publish in ${namespace} yourself or save a draft for later.`
    : admin && scope?.rule === "on"
      ? `${namespace} requires independent review. Another administrator must approve or publish your draft.`
      : admin
        ? `Save a draft in ${namespace}. Publishing depends on its review settings.`
        : reviewLine(whoami, namespace);
  return {
    publish,
    label: (publish && !review) || (admin && scope?.rule == null) ? "Save draft" : "Send for review",
    line,
  };
}

export function SkillSaveButtons({
  choice,
  namespace,
  report,
  busy,
  reason,
  save,
}: {
  choice: ReturnType<typeof useSkillSave>;
  namespace: string;
  report: SkillCheckResponse | null;
  busy: boolean;
  reason: string | null;
  save: (publish: boolean) => Promise<void>;
}) {
  const mounted = useMounted();
  const publish = async () => {
    if (busy || reason || !report || !choice.publish) return;
    const yes = await confirmAction({
      title: `Publish ${report.name} in ${namespace}?`,
      message: `This saves the files and makes this revision available to readers of ${namespace}. The audit log records that you published your own work. A later revision can replace it.`,
      confirmLabel: "Publish",
    });
    if (yes && mounted.current) await save(true);
  };
  return (
    <>
      <Unavailable reason={reason}>
        <BusyButton
          type={choice.publish ? "secondary" : "primary"}
          htmlType="button"
          busy={busy}
          onClick={() => void save(false)}
        >
          {choice.label}
        </BusyButton>
      </Unavailable>
      {choice.publish && (
        <Unavailable reason={reason}>
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={() => void publish()}>
            Publish
          </BusyButton>
        </Unavailable>
      )}
    </>
  );
}

/** The save and the decision are separate writes. A refusal of the second
 * leaves a real draft, so open that revision instead of offering to save it again. */
export async function finishSave(
  org: string,
  namespace: string,
  answer: SkillSaveResponse,
  expectedRevision: number,
  report: SkillCheckResponse | null,
  publish: boolean,
  navigate: AppState["navigate"],
) {
  if (!publish) {
    savedToast(answer, namespace, navigate);
    return;
  }
  const { name, revision } = answer;
  const open = () => navigate("skills", { query: reviewQuery(namespace, name, revision) });
  const failed = (reason: string) => {
    const line = `Revision ${revision} of ${namespace}/${name}. ${reason}`;
    toast(line, "error", {
      durationMs: errorToastMs(line),
      action: { label: "Open revision", run: open },
    });
  };
  // An unchanged save returns no publisher hints. Publish only the same draft
  // the user opened, even when a newer revision has identical files.
  const sameDraft = answer.revision_state === "draft" && revision === expectedRevision;
  if (
    !(answer.written ? answer.self_publish : sameDraft) ||
    !report?.content_sha256 ||
    report.name !== name ||
    namespace !== answer.namespace ||
    (answer.content_sha256 && answer.content_sha256 !== report.content_sha256)
  ) {
    failed("Nothing was published. Open the revision to check its status and who can publish it.");
    return;
  }
  try {
    const result = await decideSkill({ org, namespace }, name, {
      decision: "publish",
      revision,
      approvedSha256: report.content_sha256,
    });
    const missing = result.operations?.filter((op) => !op.known).length ?? 0;
    toast(
      `Published revision ${revision} of ${namespace}/${name}.${missing ? " Check the operations this server does not serve." : ""}`,
      "ok",
    );
    reviewDecided();
  } catch (e) {
    failed(`Could not confirm publication. ${humanizeError(e)}`);
  }
}
