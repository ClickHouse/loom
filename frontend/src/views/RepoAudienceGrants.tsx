/**
 * A repository's audience grants, on its card for every reader of the trunk: the groups
 * (`group:<id>`), or `public`, that read the repository under an audience, each with who set
 * it, and a line saying who may set them. Whoever the op's gate admits on the trunk adds and
 * removes groups, each change one call that sends the whole list (`code.repo.set_access`
 * with `audience_grants` alone). On a restricted repository only an org admin with a direct
 * admin grant on the trunk adds a group, and none is public. Adding `public` is a dry run on
 * the list stored now, which counts what opens and names each place whose rows stay withheld
 * from readers outside the org, then its confirm with the dry run's hash, offered by
 * `publicGrantAllowed`. To a caller who reads the org's public grants switch it is disabled
 * while the switch is off, which also notes a stored `public` as serving nothing, and not
 * offered while the switch is read or when its read failed. A save or a confirm that
 * another change had moved the list under names what it put back or took away. A list the
 * deployment's repository configuration sets is read-only.
 * A server a release behind refuses the call, and the card says it was not applied. After
 * any refusal, a confirm's and its dry run's included, the card reads the repositories
 * again, as one can rest on a list another change moved.
 */
import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  type CodeRepoSummary,
  type RepoAudienceCounts,
  type RepoAudiencePreview,
  setCodeRepoAudienceGrants,
} from "../api";
import { toast } from "../components/Toast";
import { Alert, Unavailable } from "../components/ui";
import { DryRunConfirm } from "../flows/namespaceSettings/DryRunConfirm";
import { usePublicGrantsSwitch } from "../flows/PublicGrant";
import { humanizeError } from "../lib/errorWords";
import { andList, fmtCount, fmtInt } from "../lib/format";
import { subjectLabel } from "../lib/subjectLabel";
import { canCallOn } from "../lib/namespaceUpdate";
import { NotAppliedError, refusedField, requireApplied, unknownToServer } from "../lib/notApplied";
import {
  PUBLIC_CHANGED_LINE,
  PUBLIC_DRY_RUN_TITLE,
  PUBLIC_GRANT_ACTION,
  PUBLIC_OFF_ROW,
  PUBLIC_OFF_TYPED,
  PUBLIC_RESTRICTED_REASON,
  PUBLIC_SUBJECT,
  PUBLIC_SWITCH_UNREAD,
  PUBLIC_TYPED,
  publicLabel,
} from "../lib/publicGrantWords";
import { orgWideAdmin, PUBLIC_REPO_REASON, publicGrantAllowed } from "../lib/publicGrantGate";
import { hasOrgAdminClaim } from "../lib/role";
import { useStore } from "../lib/state";
import { MORE_WITHHELD_LINE, placeTitles, staysWithheldLine } from "../lib/withheldPlaces";

const OP = "code.repo.set_access";
// A server without `dry_run` or `preview_sha256` refuses the key (422 `UNKNOWN_ARGUMENT`) and
// changes nothing, so an answer never names one as not applied: only the list.
const SENT = ["audience_grants"];
const APPLIED = { governance: true };

export const STANDARD_WHO_SETS =
  "Maintainers add and remove groups. Readable outside the org needs a maintainer who is also an org admin, or a platform admin.";
export const RESTRICTED_GROUP_REASON = "Only an org admin with a direct grant on this repository adds a group.";
export const RESTRICTED_WHO_SETS = `${RESTRICTED_GROUP_REASON} Its maintainers remove groups. ${PUBLIC_RESTRICTED_REASON}`;
export const CONFIG_NOTE = "Set in the deployment's repository configuration";
/** A group save that would put back `public`, which another change removed: the server
 *  answers it as the dry run of that addition, and stores nothing. */
export const PUBLIC_REMOVED_LINE =
  "Another change made it no longer readable outside the org, so nothing was saved. The list shows what is stored now.";
/** A public dry run that finds the repository already public: another change made it so, and
 *  no confirm opens. */
export const PUBLIC_ALREADY_LINE = "Another change already made it readable outside the org.";

/** Whether `e` is a server a release behind refusing the call, with nothing stored: it asks
 *  for the classification and join policy its access call takes, or does not know a dry
 *  run's key. */
const releaseBehind = (e: unknown): boolean =>
  refusedField(e, ["classification", "join_policy"]) !== null || unknownToServer(e, "dry_run", "preview_sha256");

/** What a public addition's dry run counts, in words, its namespaces by name, then each
 *  place whose rows stay withheld from readers outside the org, by its `title`. */
function previewLines(p: RepoAudiencePreview, title: (ns: string) => string): string[] {
  return [
    `Code chunks: ${fmtInt(p.chunks)}`,
    `Files: ${fmtInt(p.files)}`,
    `Rows written for no one user: ${fmtInt(p.rows)}`,
    `Namespaces: ${andList(p.namespaces)}`,
    ...(p.withheld ?? []).map((w) => staysWithheldLine(w, title)),
    ...(p.withheld_truncated ? [MORE_WITHHELD_LINE] : []),
  ];
}

/** The toast of a confirmed public addition, from its counts as it applied. */
export const appliedLine = (c: RepoAudienceCounts): string =>
  `Readable outside the org: ${fmtCount(c.chunks, "code chunk")}, ${fmtCount(c.files, "file")} and ${fmtCount(c.rows, "row")}.`;

/** Whether two lists hold the same entries, as the server keeps each entry once. */
const sameGrants = (a: readonly string[], b: readonly string[]): boolean =>
  a.length === b.length && a.every((g) => b.includes(g));

/** What a save did past its own change when another change had moved the list since `read`,
 *  the list the save started from: the entries it put back that `before`, the list it
 *  replaced, no longer held, and those added meanwhile that `after` leaves out. Null when
 *  nothing had moved. */
export function movedLine(read: readonly string[], before: readonly string[], after: readonly string[]): string | null {
  const restored = after.filter((g) => read.includes(g) && !before.includes(g));
  const removed = before.filter((g) => !read.includes(g) && !after.includes(g));
  const did = [
    ...(restored.length ? [`restored ${andList(restored)}`] : []),
    ...(removed.length
      ? [`removed ${andList(removed.map((g) => (g === PUBLIC_SUBJECT ? "the grant readable outside the org" : g)))}`]
      : []),
  ];
  return did.length ? `Another change had moved the list since it was read: this save ${did.join(", and ")}.` : null;
}

/** A dry run of adding `public` to `from`, the list stored when it ran, with its lines. */
type Asked = { from: readonly string[]; counts: RepoAudienceCounts; hash: string; lines: string[] };

/** One entry as a person reads it: a group by name with its spelling in code beside it, and
 *  `public` named readable outside the org outright only when `publicOn`: the org's switch was
 *  read on. */
function EntryName({ entry, publicOn }: { entry: string; publicOn: boolean }) {
  if (entry === PUBLIC_SUBJECT) return <span>{publicLabel(publicOn)}</span>;
  if (!entry.startsWith("group:")) return <span>{subjectLabel(entry)}</span>;
  return (
    <span>
      {subjectLabel(entry)} <code className="text-xs">{entry}</code>
    </span>
  );
}

export function RepoAudienceGrants({
  trunk,
  busy,
  reread,
}: {
  /** The trunk's row, whose grants every branch that takes its readers reads. */
  trunk: CodeRepoSummary;
  /** Another write of the card is out. */
  busy: boolean;
  /** Reads the repositories again: after a stored change, and after a refusal. */
  reread: () => void;
}) {
  const whoami = useStore((s) => s.whoami);
  const directAdmin = useStore(
    (s) =>
      !!s.myNamespaces?.some((m) => m.namespace === trunk.namespace && m.role === "admin" && m.status !== "pending"),
  );
  // The list the server answered last, kept over the row it changed until a read lists
  // another list.
  const [stored, setStored] = useState<{ over: string; grants: string[] } | null>(null);
  const [adding, setAdding] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // What another change had done to the list under the last write, kept until the next write.
  const [moved, setMoved] = useState<string | null>(null);
  const [preview, setPreview] = useState<Asked | null>(null);

  const served = trunk.audience_grants ?? [];
  const key = served.join("\n");
  // A read that lists anything but the list the save replaced is newer than the save's answer,
  // which goes during render, so a list that later returns to the replaced one reads as served.
  if (stored && stored.over !== key) setStored(null);
  const grants = stored?.over === key ? stored.grants : served;
  const config = trunk.audience_grants_source === "config";
  const restricted = trunk.classification === "restricted";
  // The controls follow the op's gate on the trunk, as the card's other per-row controls do.
  const admin = canCallOn(OP, trunk, whoami);
  const maintainer = admin && !config;
  // On a restricted repository a group is added only by an org admin with a grant of their own.
  const addReason = restricted && !(orgWideAdmin(whoami) && directAdmin) ? RESTRICTED_GROUP_REASON : null;
  // Read by an org or platform admin, the role the read takes; the server refuses a public
  // grant while the switch is off whoever asks.
  const publicSwitch = usePublicGrantsSwitch(trunk.org, hasOrgAdminClaim(whoami));
  const publicOff = publicSwitch === "off";
  const publicReason = restricted
    ? PUBLIC_RESTRICTED_REASON
    : !publicGrantAllowed(whoami, admin)
      ? PUBLIC_REPO_REASON
      : publicOff
        ? PUBLIC_OFF_TYPED
        : null;
  // To a caller the switch decides for, Public waits for its read and is not offered when the
  // read failed, as a collection's Share does.
  const publicUnsettled = publicReason === null && publicSwitch !== "on";
  // An open confirm holds the list it previewed: nothing else changes it meanwhile.
  const locked = busy || saving || preview !== null;

  /** One call that sends `next` as the whole list; a server that did not apply it fails. */
  const send = async (next: string[], opts: { dryRun?: boolean; previewSha256?: string } = {}) => {
    const answer = await setCodeRepoAudienceGrants(trunk.org, trunk.namespace, next, opts).catch((e: unknown) => {
      throw releaseBehind(e) ? new NotAppliedError(OP, SENT, APPLIED) : e;
    });
    return requireApplied(OP, answer, SENT, APPLIED);
  };

  /** Shows `list`, the one the server holds, until the repositories are read again. */
  const show = (list: string[]) => setStored({ over: key, grants: list });

  /** Runs `call`, reading the repositories again when it is refused: a refusal can rest on a
   *  list another change moved (a 403 for a `public` the save puts back, a confirm's
   *  `preview_changed`), and the card then shows what is stored. */
  const rereadOnRefusal = (call: () => Promise<void>) =>
    call().catch((e: unknown) => {
      reread();
      throw e;
    });

  /** Runs `call` as the card's one write: the controls wait, and a refusal shows beside them. */
  const write = async (call: () => Promise<void>) => {
    setSaving(true);
    setError(null);
    setMoved(null);
    try {
      await rereadOnRefusal(call);
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setSaving(false);
    }
  };

  /** Stores `next`, the list shown with a group added or an entry removed. The server
   *  replaces what it stores with `next` whatever the card read, so the answer's list before
   *  the save says when another change had moved it, and what this save undid of it. */
  const save = (next: string[]) =>
    write(async () => {
      const answer = await send(next);
      show(answer.audience_grants);
      if (answer.audience_preview) throw new Error(PUBLIC_REMOVED_LINE);
      setMoved(movedLine(grants, answer.previous_audience_grants, answer.audience_grants));
      toast("Saved the audience grants", "ok");
      setAdding("");
      reread();
    });

  /** The dry run of adding `public` to `from`, the list shown. Its answer names the list
   *  stored now: when another change moved it since `from` was read, the card shows that
   *  list and the dry run runs again on it, so the confirm adds `public` to what is stored
   *  and never restores an entry that change removed or drops one it added. A list that
   *  moves under both runs closes any open step, so the card alone asks for the dry run
   *  again, and reads the repositories as after a refusal. */
  const dryRun = async (from: readonly string[]) => {
    let base = from;
    for (let tries = 0; tries < 2; tries++) {
      const next = [...base, PUBLIC_SUBJECT];
      const answer = await send(next, { dryRun: true });
      const now = answer.audience_grants;
      if (sameGrants(now, base)) {
        // The server answers every dry run of an audience grants change with its preview.
        const p = answer.audience_preview!;
        const title = await placeTitles(
          trunk.org,
          (p.withheld ?? []).map((w) => w.namespace),
        );
        setPreview({ from: base, counts: p, hash: p.preview_sha256, lines: previewLines(p, title) });
        return;
      }
      show(now);
      if (now.includes(PUBLIC_SUBJECT)) {
        setPreview(null);
        setMoved(PUBLIC_ALREADY_LINE);
        return;
      }
      base = now;
    }
    setPreview(null);
    setError(PUBLIC_CHANGED_LINE);
    reread();
  };

  /** Confirms the dry run of adding `public` to `from`. The server checks the hash only
   *  while the change adds `public`, so when another change made it public meanwhile, it
   *  stores the list sent unchecked, and the card names what that undid of `from`. */
  const confirm = async (from: readonly string[], hash: string) => {
    const answer = await send([...from, PUBLIC_SUBJECT], { previewSha256: hash });
    show(answer.audience_grants);
    setPreview(null);
    setMoved(movedLine(from, answer.previous_audience_grants, answer.audience_grants));
    toast(answer.audience_applied ? appliedLine(answer.audience_applied) : "Saved the audience grants", "ok");
    reread();
  };

  const group = adding.trim();
  const add = () => {
    if (!group || addReason) return;
    if (group.toLowerCase() === PUBLIC_SUBJECT)
      setError(publicOff ? PUBLIC_OFF_TYPED : publicSwitch === "unread" ? PUBLIC_SWITCH_UNREAD : PUBLIC_TYPED);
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
              <EntryName entry={entry} publicOn={publicSwitch === "on"} />
              <Badge size="sm" state="neutral" text={config ? "Configuration" : "Set here"} />
              {entry === PUBLIC_SUBJECT && publicOff && (
                <span className="text-xs text-text-muted">{PUBLIC_OFF_ROW}</span>
              )}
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
          {!grants.includes(PUBLIC_SUBJECT) && !publicUnsettled && (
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
      {moved && <Alert role="status" state="warning" size="small" text={moved} />}
      {preview && (
        <section aria-label={PUBLIC_DRY_RUN_TITLE} className="space-y-1">
          <h3 className="m-0 text-sm font-medium">{PUBLIC_DRY_RUN_TITLE}</h3>
          <DryRunConfirm
            subject={{ kind: "namespace", org: trunk.org, namespace: trunk.namespace }}
            preview={{ hash: preview.hash, counts: [], answer: { ...preview.counts } }}
            changedLine={PUBLIC_CHANGED_LINE}
            body={
              <ul className="m-0 list-none space-y-0.5 p-0 text-sm">
                {preview.lines.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            }
            locked={busy}
            confirm={(hash) => rereadOnRefusal(() => confirm(preview.from, hash))}
            rerun={() => rereadOnRefusal(() => dryRun(grants))}
            cancel={() => setPreview(null)}
          />
        </section>
      )}
    </div>
  );
}
