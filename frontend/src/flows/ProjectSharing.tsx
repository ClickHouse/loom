import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { getNamespace, type Identity, type MyNamespaceEntry, type WhoAmI } from "../api";
import { listCopyRules, runCopyRule, setCopyRule, type CopyRule, type CopyRuleList } from "../api/copyRules";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { sameConditions } from "../lib/copyRules";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { isOwnPlace } from "../lib/namespace";
import { notAPerson } from "../lib/reviewPolicy";
import { useIdentity, useStore } from "../lib/state";
import { PROJECT_LESSONS } from "../lib/teamRules";

type Team = Pick<Identity, "org" | "namespace">;

function personalSource(who: WhoAmI | null, rows: readonly MyNamespaceEntry[] | null, team: Team) {
  if (!who?.authenticated || who.org !== team.org || notAPerson(who) || who.read_scope || who.delegated) return;
  const homes = rows?.filter(
    (r) =>
      r.namespace !== team.namespace &&
      r.status !== "pending" &&
      !r.inherited &&
      r.role === "admin" &&
      r.kind === "memory" &&
      isOwnPlace(r.namespace, who.subject),
  );
  return homes?.length === 1 ? homes[0].namespace : undefined;
}

function projectConditions(team: string, rule_id: string) {
  return {
    memory_type: "semantic",
    key_prefix: `${PROJECT_LESSONS.key_prefix}${rule_id}/`,
    tags_all: ["auto-publish", PROJECT_LESSONS.topic, `project-team:${team}`, "share-with-team"],
    tags_any: ["decision", "gotcha", "investigation", "limit", "runbook"],
  };
}

export function isProjectRule(team: string, rule: CopyRule) {
  return (
    /^project-[a-f0-9]{32}$/.test(rule.rule_id) &&
    rule.readable &&
    sameConditions(rule.conditions, projectConditions(team, rule.rule_id))
  );
}

export async function startProjectSharing(team: Team, source: string, rule_id: string) {
  const conditions = projectConditions(team.namespace, rule_id);
  const body = { rule_id, from_namespace: source, conditions };
  const { rule } = await setCopyRule(team, { ...body, enabled: false });
  const preview = await runCopyRule(team, { ruleId: rule_id, limit: 1 });
  if (
    rule.enabled ||
    !rule.readable ||
    !sameConditions(rule.conditions, conditions) ||
    preview.revision !== rule.revision ||
    preview.from_namespace !== source ||
    preview.matched !== 0 ||
    preview.truncated !== false ||
    preview.dry_run !== true
  ) {
    throw new Error("The preview changed or matched existing memories. Review the paused rule in Copy rules.");
  }
  const saved = await setCopyRule(team, {
    ...body,
    enabled: true,
    schedule_hours: 1,
    schedule_revision: rule.revision,
  });
  if (!saved.rule.schedule?.live || saved.rule.revision !== rule.revision || saved.ignored_args?.length) {
    throw new Error("Loom could not confirm the schedule. Check Copy rules before sharing.");
  }
  return saved.rule;
}

function canOffer(rules: CopyRuleList, team: string, subject: string | undefined) {
  return (
    rules.unattended_runs_enabled === true &&
    rules.project_rule_id === "" &&
    !rules.rules.some((r) => r.owner === subject && isProjectRule(team, r))
  );
}

interface Props {
  listed?: CopyRuleList;
  onSaved?: (rule: CopyRule) => void;
  onClose?: () => void;
}

export function ProjectSharing({ listed, onSaved, onClose }: Props) {
  const { org, namespace } = useIdentity();
  const who = useStore((s) => s.whoami);
  const source = personalSource(
    who,
    useStore((s) => s.myNamespaces),
    { org, namespace },
  );
  const eligible = listed && canOffer(listed, namespace, who?.subject);
  const [audience, setAudience] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [ruleId] = useState(() => {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return "project-" + Array.from(bytes, (x) => x.toString(16).padStart(2, "0")).join("");
  });
  useAbortableEffect(
    async (signal, live) => {
      setAudience("");
      if (!source || isOwnPlace(namespace) || eligible === false) return;
      const [home, team, rules] = await Promise.all([
        getNamespace({ org, namespace: source }, { signal }),
        getNamespace({ org, namespace }, { signal }),
        eligible ? null : listCopyRules({ org, namespace }, { signal }),
      ]);
      if (
        !live() ||
        !home?.own ||
        !home.active ||
        home.classification === "restricted" ||
        !team?.active ||
        team.kind !== "memory" ||
        team.own !== false ||
        team.classification === "restricted" ||
        isOwnPlace(namespace, team.owner_email) ||
        (rules && !canOffer(rules, namespace, who?.subject))
      )
        return;
      setAudience(team.visibility === "private" ? "Team readers" : "Anyone in the organization who joins");
    },
    [org, namespace, source, who?.subject, eligible],
  );
  if (!source || !audience || eligible === false) return null;

  const enable = async () => {
    setBusy(true);
    setError("");
    try {
      const rule = await startProjectSharing({ org, namespace }, source, ruleId);
      toast(`Sharing future project lessons with ${namespace}. Pause sharing in Memories → Copy rules.`, "ok");
      onSaved?.(rule);
      onClose?.();
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  const title = `Share future project lessons with ${namespace}?`;
  const content = (
    <>
      <p className="text-sm">
        For work you identify as belonging to this team, your agent can contribute investigation findings, decisions,
        system limits, runbooks and recurring gotchas.
      </p>
      <p className="text-sm">
        Every hour Loom checks <strong>{source}</strong> for lessons marked for this team. Existing notes stay put. Keep
        preferences, session logs, customer details and secrets out of lessons.
      </p>
      <p className="text-sm">
        {audience} can read the full proposal. Team policy may publish it automatically after successful trials. Pause
        future sharing in Memories → Copy rules.
      </p>
      {error && <Alert state="danger" role="alert" text={error} />}
    </>
  );
  const action = (
    <Button type="primary" htmlType="button" loading={busy} disabled={busy} onClick={() => void enable()}>
      Enable automatic sharing
    </Button>
  );
  if (onClose)
    return (
      <Modal
        open
        onOpenChange={(open) => {
          if (!open && !busy) onClose();
        }}
        title={title}
      >
        <div className="space-y-3">{content}</div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Keep private
          </Button>
          {action}
        </ModalFooter>
      </Modal>
    );
  return (
    <section aria-label="Automatic sharing" className="space-y-3 rounded-lg border border-border p-4">
      <h2 className="m-0 text-base font-semibold">{title}</h2>
      {content}
      {action}
    </section>
  );
}
