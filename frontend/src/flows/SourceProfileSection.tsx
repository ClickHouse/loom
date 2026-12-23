import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Switch } from "@clickhouse/click-ui/Switch";
import { inspectKnowledgeSource, previewSourceProfile, setSourceProfile } from "../api/knowledgeSources";
import { Alert } from "../components/ui/Alert";
import { SectionHeading } from "../components/ui/SectionHeading";
import { ApiError, errorRequestId } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import type { KnowledgeSourceDetail } from "../lib/knowledgeSources";
import {
  canonicalJson,
  changedKeys,
  type PreviewLink,
  type ProfileAnswer,
  type ProfilePreview,
  type ProfileRule,
  profileUnread,
  refusalField,
  refusedRow,
  type SourceProfile,
  unservedKeyLine,
  unservedKeyRetry,
  unservedProfileKey,
} from "../lib/sourceProfile";
import { PROFILE_RULE_KINDS } from "./profileRuleKinds";
import { ProfileRuleList } from "./ProfileRuleList";

export const PROFILE_PREVIEWING = "Previewing up to 200 items…";
export const PROFILE_UNSERVED = "This server does not run source profiles yet.";
export const PROFILE_UNREAD = "This source's stored link profile could not be read.";

/** The part of a source's inspect answer the section reads. */
export type ProfileDetail = Pick<KnowledgeSourceDetail, "name" | "profile" | "degraded">;

const SWITCHES = [
  {
    key: "link_edges",
    label: "Write links",
    help: "Off: the profile writes no link of this source's items.",
  },
  {
    key: "person_edges",
    label: "Write person edges",
    help: "Links from an item to the people its fields name. Off by default.",
  },
] as const;

/** "Previewed 1 item", "Previewed 200 items". */
export const previewedLine = (n: number) => `Previewed ${fmtInt(n)} ${n === 1 ? "item" : "items"}`;

const counted = (counts: Readonly<Record<string, number>> | undefined) =>
  Object.entries(counts ?? {})
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([reason, n]) => `${reason.replaceAll("_", " ")} ${fmtInt(n)}`)
    .join(", ");

/** One previewed link, with its asserter: a field rule and the text may state the same link. */
const linkLine = (sign: string, l: PreviewLink) =>
  `${sign} ${l.relation} ${l.from} -> ${l.to} (${l.authority}${l.authority_rule ? `, ${l.authority_rule}` : ""}, ${l.asserter})`;

/** A dry run's answer: how many items it read, the rule changes, the totals and each
 *  listed item's links, added (+), rewritten (~) and removed (-). */
function Preview({ preview }: { preview: ProfilePreview }) {
  const rules = Object.entries(preview.rules ?? {}).flatMap(([key, changes]) =>
    (["added", "removed", "changed"] as const)
      .filter((word) => changes[word]?.length)
      .map((word) => `${key} ${word}: ${changes[word].join(", ")}`),
  );
  const totals = counted(preview.totals);
  return (
    <div className="space-y-1 text-xs">
      <p className="text-sm font-semibold">{previewedLine(preview.sampled)}</p>
      {rules.length > 0 && (
        <ul aria-label="Rule changes">
          {rules.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      )}
      {totals && <p className="text-text-muted">{totals}</p>}
      {preview.items.length > 0 && (
        <ul aria-label="Items previewed" className="divide-y divide-border">
          {preview.items.map((item) => (
            <li key={item.source_uri} className="space-y-0.5 py-1">
              <div className="break-all font-mono">{item.source_uri}</div>
              {item.title && <div>{item.title}</div>}
              {(
                [
                  ["+", item.added],
                  ["~", item.changed],
                  ["-", item.removed],
                ] as const
              ).flatMap(([sign, links]) =>
                links.map((l, i) => (
                  <div key={`${sign}${i}:${l.asserter}`} className="break-all font-mono">
                    {linkLine(sign, l)}
                  </div>
                )),
              )}
              <div className="text-text-muted">{fmtInt(item.unchanged)} unchanged</div>
              {(["refused", "invalid", "dropped"] as const).map(
                (word) =>
                  Object.keys(item[word] ?? {}).length > 0 && (
                    <div key={word} className="text-text-muted">
                      {word}: {counted(item[word])}
                    </div>
                  ),
              )}
            </li>
          ))}
        </ul>
      )}
      {preview.truncated && <p className="text-text-muted">More items or links than listed.</p>}
    </div>
  );
}

/** What the editor's error line says of a failed dry run or apply. */
function errorText(error: unknown): string {
  const key = unservedProfileKey(error);
  return key ? unservedKeyRetry(key) : humanizeError(error);
}

/** The refusal text under each list's rows, by list key and row. */
function rowRefusals(error: unknown): Map<string, Map<number, string>> {
  const field = refusalField(error);
  const text = error instanceof ApiError ? error.serverMessage || humanizeError(error) : "";
  const out = new Map<string, Map<number, string>>();
  for (const kind of PROFILE_RULE_KINDS) {
    const row = field ? refusedRow(field, kind.key) : null;
    if (row !== null) out.set(kind.key, new Map([[row, text]]));
  }
  return out;
}

/**
 * A source's link profile, for a namespace admin: the edge switches and a list per rule
 * key, edited as a copy of the stored profile the dialog's inspect answer holds. "Dry
 * run" previews the keys that differ from it; "Apply" writes exactly the body the last
 * successful dry run previewed, and the profile is read again after it.
 */
export function SourceProfileSection({
  org,
  namespace,
  detail,
}: {
  org: string;
  namespace: string;
  detail: ProfileDetail;
}) {
  const { name } = detail;
  const headingId = useId();
  // The answer the editor edits: the dialog's, then the one read after each apply.
  const [read, setRead] = useState<ProfileDetail>(detail);
  const [readError, setReadError] = useState<unknown>(null);
  const [draft, setDraft] = useState<SourceProfile>(detail.profile ?? {});
  const [applies, setApplies] = useState(0);
  const [busy, setBusy] = useState<"dry" | "apply" | null>(null);
  const [previewed, setPreviewed] = useState<{ body: string; preview: ProfilePreview } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [applied, setApplied] = useState<ProfileAnswer | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      // Inspect is the dialog's heavy read: only an apply asks for the new version.
      if (applies === 0) return;
      try {
        const fresh = await inspectKnowledgeSource({ org, namespace }, name, { signal });
        if (!live()) return;
        setRead(fresh);
        setDraft(fresh.profile ?? {});
        setReadError(null);
      } catch (e) {
        if (live()) setReadError(e);
      }
    },
    [org, namespace, name, applies],
  );

  if (readError) return <Alert role="alert" state="danger" text={humanizeError(readError, { read: true })} />;
  const loaded = read.profile;
  if (!loaded) {
    // A server that answers no profile, or one that could not read the stored one.
    const line = profileUnread(read.degraded) ? PROFILE_UNREAD : PROFILE_UNSERVED;
    return <p className="text-sm text-text-muted">{line}</p>;
  }

  const body = changedKeys(loaded, draft);
  const bodyText = canonicalJson(body);
  const differs = Object.keys(body).length > 0;
  const refusals = rowRefusals(error);
  const edit = (next: SourceProfile) => {
    setDraft(next);
    // Apply writes what a dry run previewed: an edit asks for a new one.
    setPreviewed(null);
    setError(null);
    setApplied(null);
  };
  const dryRun = async () => {
    setBusy("dry");
    setError(null);
    setApplied(null);
    setPreviewed(null);
    try {
      const preview = await previewSourceProfile({ org, namespace }, name, body);
      setPreviewed({ body: bodyText, preview });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  };
  const apply = async () => {
    setBusy("apply");
    setError(null);
    try {
      setApplied(await setSourceProfile({ org, namespace }, name, body));
      setPreviewed(null);
      setApplies((n) => n + 1);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  };
  const field = refusalField(error);
  const requestId = errorRequestId(error);
  return (
    <section aria-labelledby={headingId} className="space-y-3">
      <SectionHeading id={headingId} label="Link profile" level={4} />
      <p className="text-sm text-text-muted">
        How this source's items link to each other and to people. A dry run previews a change on a sample of the items;
        an apply writes it. Each item takes it when it is derived again: at its next write or, for a source whose sync
        compares its stored copies, at the sync turns that follow, up to 2,000 items a turn.
      </p>
      {SWITCHES.map((s) =>
        s.key in loaded ? (
          <div key={s.key}>
            <Switch
              label={s.label}
              checked={draft[s.key] === true}
              disabled={busy !== null}
              onCheckedChange={(on) => edit({ ...draft, [s.key]: on === true })}
              aria-describedby={`${headingId}-${s.key}`}
            />
            <p id={`${headingId}-${s.key}`} className="mt-1 text-xs text-text-muted">
              {s.help}
            </p>
          </div>
        ) : (
          <p key={s.key} className="text-xs text-text-muted">
            {unservedKeyLine(s.key)}
          </p>
        ),
      )}
      {PROFILE_RULE_KINDS.map((kind) =>
        kind.key in loaded ? (
          <ProfileRuleList
            key={kind.key}
            kind={kind}
            rules={(draft[kind.key] as ProfileRule[] | undefined) ?? []}
            onChange={(rules) => edit({ ...draft, [kind.key]: rules })}
            refusals={refusals.get(kind.key)}
            disabled={busy !== null}
          />
        ) : (
          <p key={kind.key} className="text-xs text-text-muted">
            {unservedKeyLine(kind.key)}
          </p>
        ),
      )}
      {error !== null && (
        <div role="alert" className="space-y-1">
          <Alert state="danger" text={errorText(error)} />
          {field && (
            <p className="text-xs text-text-muted">
              field <code className="font-mono">{field}</code>
            </p>
          )}
          {requestId && (
            <p className="text-xs text-text-muted">
              request id <code className="font-mono">{requestId}</code>
            </p>
          )}
        </div>
      )}
      {busy === "dry" && (
        <p role="status" className="text-xs text-text-muted">
          {PROFILE_PREVIEWING}
        </p>
      )}
      {previewed && <Preview preview={previewed.preview} />}
      {applied && (
        <p role="status" className="text-sm">
          {applied.changed
            ? `Applied: profile version ${fmtInt(applied.profile_version)}.`
            : "Nothing changed: the profile sent equals the stored one."}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="secondary" htmlType="button" disabled={!differs || busy !== null} onClick={() => void dryRun()}>
          Dry run
        </Button>
        <Button
          type="primary"
          htmlType="button"
          disabled={busy !== null || previewed?.body !== bodyText}
          onClick={() => void apply()}
        >
          Apply
        </Button>
      </div>
    </section>
  );
}
