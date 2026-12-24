/**
 * A repository's audience grants, on its card for every reader of the trunk: the groups
 * (`group:<id>`), or `public`, that read the repository under an audience, each with who set
 * it, and a line saying who may set them. Whom the op's gate admits on the trunk adds and
 * removes groups, each change one call that sends the whole list (`code.repo.set_access`
 * with `audience_grants` alone). On a restricted repository only an org admin with a direct
 * admin grant on the trunk adds a group, and none is public. Adding `public` is a dry run on
 * the list stored now, then its confirm with the dry run's hash, offered by
 * `publicGrantAllowed`. A list the deployment's repository configuration sets is read-only.
 * A server that ignores the field says the change was not applied, as a failure.
 */
import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { type CodeRepoSummary, type RepoAudienceCounts, setCodeRepoAudienceGrants } from "../api";
import { toast } from "../components/Toast";
import { Alert, Unavailable } from "../components/ui";
import { DryRunConfirm } from "../flows/namespaceSettings/DryRunConfirm";
import { humanizeError } from "../lib/errorWords";
import { andList, fmtCount, fmtInt } from "../lib/format";
import { subjectLabel } from "../lib/grantSubject";
import { canCallOn } from "../lib/namespaceUpdate";
import { requireApplied } from "../lib/notApplied";
import {
  PUBLIC_CHANGED_LINE,
  PUBLIC_DRY_RUN_TITLE,
  PUBLIC_GRANT_ACTION,
  PUBLIC_RESTRICTED_REASON,
} from "../lib/publicGrantWords";
import { hasOrgAdminClaim, PUBLIC_REPO_REASON, publicGrantAllowed } from "../lib/role";
import { useStore } from "../lib/state";

const OP = "code.repo.set_access";
const PUBLIC = "public";
// The words a not-applied line names each sent field by.
const LABELS = { audience_grants: "audience grants", dry_run: "the dry run", preview_sha256: "the confirm" };

export const STANDARD_WHO_SETS =
  "Maintainers add and remove groups. Readable outside the org needs a maintainer who is also an org admin, or a platform admin.";
export const RESTRICTED_GROUP_REASON = "Only an org admin with a direct grant on this repository adds a group.";
export const RESTRICTED_WHO_SETS = `${RESTRICTED_GROUP_REASON} Its maintainers remove them. ${PUBLIC_RESTRICTED_REASON}`;
export const CONFIG_NOTE = "Set in the deployment's repository configuration";
/** Why the group field takes no `public`: that addition has a dry run of its own. */
export const PUBLIC_TYPED = `To make it readable outside the org, use ${PUBLIC_GRANT_ACTION}`;

/** What a public addition's dry run counts, in words, its namespaces by name. */
function countLines(counts: RepoAudienceCounts): string[] {
  return [
    `Code chunks: ${fmtInt(counts.chunks)}`,
    `Files: ${fmtInt(counts.files)}`,
    `Rows written for no one user: ${fmtInt(counts.rows)}`,
    `Namespaces: ${andList(counts.namespaces)}`,
  ];
}

/** The toast of a confirmed public addition, from its counts as it applied. */
export const appliedLine = (c: RepoAudienceCounts): string =>
  `Readable outside the org: ${fmtCount(c.chunks, "code chunk")}, ${fmtCount(c.files, "file")} and ${fmtCount(c.rows, "row")}.`;

/** Whether two lists hold the same entries, as the server keeps each entry once. */
const sameGrants = (a: readonly string[], b: readonly string[]): boolean =>
  a.length === b.length && a.every((g) => b.includes(g));

type Asked = { next: string[]; counts: RepoAudienceCounts; hash: string };

/** One entry as a person reads it: a group by name with its spelling in code beside it. */
function EntryName({ entry }: { entry: string }) {
  if (!entry.startsWith("group:")) return <span>{subjectLabel(entry)}</span>;
  return (
    <span>
      {subjectLabel(entry)} <code className="text-xs">{entry}</code>
    </span>
  );
}

export function RepoAudienceGrants({
  trunk,
  served,
  busy,
  onSaved,
}: {
  /** The trunk's row, whose grants every branch that takes its readers reads. */
  trunk: CodeRepoSummary;
  /** The trunk's audience grants as `code.repos` listed them. */
  served: string[];
  /** Another write of the card is out. */
  busy: boolean;
  /** The op stored a change: read the repositories again. */
  onSaved: () => void;
}) {
  const whoami = useStore((s) => s.whoami);
  const directAdmin = useStore(
    (s) =>
      !!s.myNamespaces?.some((m) => m.namespace === trunk.namespace && m.role === "admin" && m.status !== "pending"),
  );
  // The list the server answered last, kept over the row it changed until the repositories
  // are read again.
  const [stored, setStored] = useState<{ over: string; grants: string[] } | null>(null);
  const [adding, setAdding] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [preview, setPreview] = useState<Asked | null>(null);

  const key = served.join("\n");
  const grants = stored?.over === key ? stored.grants : served;
  const config = trunk.audience_grants_source === "config";
  const restricted = trunk.classification === "restricted";
  // The controls follow the op's gate on the trunk, as the card's other per-row controls do.
  const admin = canCallOn(OP, trunk, whoami);
  const maintainer = admin && !config;
  // On a restricted repository a group is added only by an org admin with a grant of their own.
  const addReason = restricted && !(hasOrgAdminClaim(whoami) && directAdmin) ? RESTRICTED_GROUP_REASON : null;
  const publicReason = restricted
    ? PUBLIC_RESTRICTED_REASON
    : publicGrantAllowed(whoami, admin)
      ? null
      : PUBLIC_REPO_REASON;
  // An open confirm holds the list it previewed: nothing else changes it meanwhile.
  const locked = busy || saving || preview !== null;

  /** One call that sends `next` as the whole list, its sent keys checked applied. */
  const send = async (next: string[], opts: { dryRun?: boolean; previewSha256?: string } = {}) =>
    requireApplied(
      OP,
      await setCodeRepoAudienceGrants(trunk.org, trunk.namespace, next, opts),
      ["audience_grants", ...(opts.dryRun ? ["dry_run"] : []), ...(opts.previewSha256 ? ["preview_sha256"] : [])],
      { governance: true, labels: LABELS },
    );

  /** Shows `list`, the one the server holds, until the repositories are read again. */
  const show = (list: string[]) => setStored({ over: key, grants: list });

  /** Runs `call` as the card's one write: the controls wait, and a refusal shows beside them. */
  const write = async (call: () => Promise<void>) => {
    setSaving(true);
    setError(null);
    try {
      await call();
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setSaving(false);
    }
  };

  /** Stores `next`: a group added, or an entry removed. */
  const save = (next: string[]) =>
    write(async () => {
      show((await send(next)).audience_grants);
      toast("Saved the audience grants", "ok");
      setAdding("");
      onSaved();
    });

  /** The dry run of adding `public` to `from`, the list shown. Its answer names the list
   *  stored now: when another change moved it since `from` was read, the card shows that
   *  list and the dry run runs again on it, so the confirm adds `public` to what is stored
   *  and never restores an entry that change removed or drops one it added. */
  const dryRun = async (from: readonly string[]) => {
    let base = from;
    for (let tries = 0; tries < 2; tries++) {
      const next = [...base, PUBLIC];
      const answer = await send(next, { dryRun: true });
      const now = answer.audience_grants;
      const p = answer.audience_preview;
      if (sameGrants(now, base)) {
        if (!p?.preview_sha256) throw new Error("This server answered no dry run; nothing was changed.");
        return setPreview({ next, counts: p, hash: p.preview_sha256 });
      }
      show(now);
      // Another change made it readable outside the org already.
      if (now.includes(PUBLIC)) return setPreview(null);
      base = now;
    }
    throw new Error(PUBLIC_CHANGED_LINE);
  };

  const confirm = async (next: string[], hash: string) => {
    const answer = await send(next, { previewSha256: hash });
    toast(answer.audience_applied ? appliedLine(answer.audience_applied) : "Saved the audience grants", "ok");
    show(answer.audience_grants);
    setPreview(null);
    onSaved();
  };

  const group = adding.trim();
  const add = () => {
    if (!group || addReason) return;
    if (group.toLowerCase() === PUBLIC) setError(PUBLIC_TYPED);
    else void save([...grants, group]);
  };
  return (
    <div className="space-y-2 text-sm">
      <p className="text-xs text-text-muted">{restricted ? RESTRICTED_WHO_SETS : STANDARD_WHO_SETS}</p>
      {grants.length === 0 ? (
        <p className="text-text-muted">No audience grants.</p>
      ) : (
        <ul className="space-y-1">
          {grants.map((entry) => (
            <li key={entry} className="flex flex-wrap items-center gap-2">
              <EntryName entry={entry} />
              <Badge size="sm" state="neutral" text={config ? "Configuration" : "Set here"} />
              {maintainer && (
                <Button
                  type="empty"
                  htmlType="button"
                  disabled={locked}
                  aria-label={`Remove ${subjectLabel(entry)}`}
                  onClick={() => void save(grants.filter((g) => g !== entry))}
                >
                  Remove
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
      {config && <p className="text-xs text-text-muted">{CONFIG_NOTE}</p>}
      {maintainer && (
        <div className="flex flex-wrap items-end gap-2">
          <div className="w-full sm:w-64">
            <TextField
              label="Group"
              placeholder="group:<id>"
              value={adding}
              disabled={locked || addReason !== null}
              onChange={(value) => setAdding(value)}
              onKeyDown={(e) => e.key === "Enter" && add()}
            />
          </div>
          <Unavailable reason={addReason}>
            <Button type="secondary" htmlType="button" disabled={locked || (!addReason && !group)} onClick={add}>
              Add group
            </Button>
          </Unavailable>
          {!grants.includes(PUBLIC) && (
            <Unavailable reason={publicReason}>
              <Button
                type="secondary"
                htmlType="button"
                disabled={locked}
                onClick={() => void write(() => dryRun(grants))}
              >
                {PUBLIC_GRANT_ACTION}
              </Button>
            </Unavailable>
          )}
        </div>
      )}
      {error && <Alert role="alert" state="danger" size="small" text={error} />}
      {preview && (
        <section aria-label={PUBLIC_DRY_RUN_TITLE} className="space-y-1">
          <h3 className="m-0 text-sm font-medium">{PUBLIC_DRY_RUN_TITLE}</h3>
          <DryRunConfirm
            subject={{ kind: "namespace", org: trunk.org, namespace: trunk.namespace }}
            preview={{ hash: preview.hash, counts: [], answer: { ...preview.counts } }}
            changedLine={PUBLIC_CHANGED_LINE}
            body={
              <ul className="m-0 list-none space-y-0.5 p-0 text-sm">
                {countLines(preview.counts).map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            }
            locked={busy}
            confirm={(hash) => confirm(preview.next, hash)}
            rerun={() => dryRun(grants)}
            cancel={() => setPreview(null)}
          />
        </section>
      )}
    </div>
  );
}
