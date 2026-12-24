/**
 * Grant readable outside the org… in a collection's Share dialog: a dry run of what a grant
 * to `public` opens, then its confirm with the dry run's hash. Also the words a place's
 * withheld rows take, which Remove's confirm for everyone or the public shares.
 */
import { useState } from "react";
import { createGrant, type PublicGrantCounts } from "../api";
import { toast } from "../components/Toast";
import { Alert, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { humanizeError } from "../lib/errorWords";
import { andList, fmtCount, fmtInt } from "../lib/format";
import { NotAppliedError, unknownToServer } from "../lib/notApplied";
import {
  PUBLIC_CHANGED_LINE,
  PUBLIC_DRY_RUN_TITLE,
  PUBLIC_GRANT_ACTION,
  PUBLIC_SUBJECT,
} from "../lib/publicGrantWords";
import { PUBLIC_COLLECTION_REASON } from "../lib/role";
import { DryRunConfirm } from "./namespaceSettings/DryRunConfirm";

/** Names each of `namespaces` by its collection title, loaded on demand as the boot loads it:
 *  only when there is a place to name. */
export async function placeTitles(org: string, namespaces: readonly string[]): Promise<(ns: string) => string> {
  if (!namespaces.length) return (ns) => ns;
  const places = await import("../lib/collectionPlaces");
  const page = await places.sharedCollections(org).catch(() => null);
  return (ns) => places.collectionTitleOf(ns, page?.collections ?? null, null);
}

/** How many rows of a place the confirm names: its estimate, a lower bound while one of the
 *  place's entries is not counted yet, or none at all before any count. The noun is "row" for
 *  one row either way, and the sentence after it is singular too. */
export function rowsWords(p: { rows: number; counted: boolean }): string {
  const noun = p.rows === 1 ? "row" : "rows";
  if (p.counted) return `About ${fmtInt(p.rows)} ${noun}`;
  return p.rows ? `At least ${fmtInt(p.rows)} ${noun}` : "Some rows";
}

/** Why a place's rows stay withheld from a public grant, by the removal rule they were
 *  written under: everyone in the org read the namespace they came from, by a grant to
 *  everyone or as org-readable code. A public grant lapses no other rule's entries: a
 *  `default_label` or `public` one holds while the label or the public grant it rests on
 *  does. */
const WITHHELD_RULE_WORDS: Readonly<Record<string, string>> = {
  everyone: "written from places shared with everyone in the org",
  org_readable: "written from code everyone in the org reads",
};

/** A place's withheld rows by rule (`by_rule`), in words, a rule with no words by its name;
 *  a rule no count has estimated yet adds nothing. */
const byRuleWords = (byRule: Readonly<Record<string, number>> = {}): string[] =>
  Object.entries(byRule).flatMap(([rule, n]) =>
    n > 0 ? [`${fmtInt(n)} ${WITHHELD_RULE_WORDS[rule] ?? `by rule ${rule.replaceAll("_", " ")}`}`] : [],
  );

/** What a public grant's dry run counts, one line each, with its places by title and each
 *  place's withheld rows by rule. A count this dashboard has no words for is shown by name. */
export function publicPreviewLines(p: PublicGrantCounts, title: (ns: string) => string): string[] {
  const named = new Set(["items_readable", "rows_readable", "shadow_rows_withheld"]);
  const names = p.feeding_sources.map((f) => f.name);
  return [
    `${fmtInt(p.items_readable)} ${p.items_readable === 1 ? "item becomes" : "items become"} readable outside the org.`,
    `${fmtInt(p.rows_readable)} ${p.rows_readable === 1 ? "row becomes" : "rows become"} readable outside the org.`,
    names.length
      ? `Sources that write into it: ${andList(p.feeding_sources_truncated ? [...names, "more"] : names)}.`
      : "No source writes into it.",
    ...p.lapsed_withheld.map((w) => {
      const rules = byRuleWords(w.by_rule);
      return `${rowsWords({ rows: w.rows, counted: w.counted !== false })} in ${title(w.namespace)} ${w.rows === 1 ? "stays" : "stay"} withheld from readers outside the org${rules.length ? `: ${andList(rules)}` : ""}.`;
    }),
    ...(p.lapsed_withheld_truncated ? ["More places hold such rows than shown."] : []),
    ...(p.shadow_rows_withheld
      ? [
          `${fmtCount(p.shadow_rows_withheld, "row")} written from places the public does not read ${p.shadow_rows_withheld === 1 ? "stays" : "stay"} withheld.`,
        ]
      : []),
    ...Object.entries(p).flatMap(([key, n]) =>
      typeof n === "number" && !named.has(key) ? [`${key.replaceAll("_", " ")}: ${fmtInt(n)}`] : [],
    ),
  ];
}

// A server without `dry_run` or `preview_sha256` refuses the key (422 `UNKNOWN_ARGUMENT`) and
// changes nothing, so an answer never names one as not applied: that refusal is the grant
// not applied.
const PUBLIC_NOT_APPLIED = { governance: true, labels: { subject: "a grant readable outside the org" } };

/** Grant readable outside the org…: a grant of the collection to `public`, as viewer, after a
 *  dry run of what it opens, confirmed with the dry run's hash. `allowed`: the caller is a
 *  collection admin who is also an org admin, or a platform admin; anyone else sees the
 *  control disabled with who may use it. A restricted collection is refused by the server,
 *  in its words, and a server a release behind as not applied. */
export function PublicGrant({
  org,
  namespace,
  allowed,
  onGranted,
}: {
  org: string;
  namespace: string;
  allowed: boolean;
  onGranted: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [asked, setAsked] = useState<{ hash: string; lines: string[]; counts: PublicGrantCounts } | null>(null);
  const id = { org, namespace };

  /** One create of the grant to the public, which a server a release behind refuses. */
  const send = (opts: { dryRun?: boolean; previewSha256?: string }) =>
    createGrant(id, PUBLIC_SUBJECT, "viewer", opts).catch((e: unknown) => {
      throw unknownToServer(e, "dry_run") || unknownToServer(e, "preview_sha256")
        ? new NotAppliedError("grants.create", ["subject"], PUBLIC_NOT_APPLIED)
        : e;
    });

  const dryRun = async () => {
    const p = (await send({ dryRun: true })).preview;
    if (!p) throw new Error("This server answered no dry run; nothing was granted.");
    const title = await placeTitles(
      org,
      p.lapsed_withheld.map((w) => w.namespace),
    );
    setAsked({ hash: p.preview_sha256, lines: publicPreviewLines(p, title), counts: p });
  };

  const start = async () => {
    setBusy(true);
    setError(null);
    try {
      await dryRun();
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };

  const confirm = async (hash: string) => {
    const a = (await send({ previewSha256: hash })).applied;
    toast(
      a
        ? `Readable outside the org: ${fmtCount(a.items_readable, "item")} and ${fmtCount(a.rows_readable, "row")}.`
        : "Readable outside the org.",
      "ok",
    );
    setAsked(null);
    onGranted();
  };

  return (
    <div className="mt-4 space-y-2 border-t border-border pt-4">
      <Unavailable reason={allowed ? null : PUBLIC_COLLECTION_REASON}>
        <BusyButton
          type="secondary"
          htmlType="button"
          busy={busy}
          disabled={asked !== null}
          onClick={() => void start()}
        >
          {PUBLIC_GRANT_ACTION}
        </BusyButton>
      </Unavailable>
      {error && <Alert role="alert" state="danger" size="small" text={error} />}
      {asked && (
        <section aria-label={PUBLIC_DRY_RUN_TITLE} className="space-y-1">
          <h3 className="m-0 text-sm font-medium">{PUBLIC_DRY_RUN_TITLE}</h3>
          <DryRunConfirm
            subject={{ kind: "collection", org, collection: namespace, address: namespace }}
            preview={{ hash: asked.hash, counts: [], answer: { ...asked.counts } }}
            changedLine={PUBLIC_CHANGED_LINE}
            body={
              <ul className="m-0 list-none space-y-0.5 p-0 text-sm">
                {asked.lines.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            }
            confirm={confirm}
            rerun={dryRun}
            cancel={() => setAsked(null)}
          />
        </section>
      )}
    </div>
  );
}
