/**
 * Grant readable outside the org… in a collection's Share dialog: a dry run of what a grant
 * to `public` opens, then its confirm with the dry run's hash.
 */
import { useState } from "react";
import { createGrant, type PublicGrantCounts } from "../api";
import { toast } from "../components/Toast";
import { Alert, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { humanizeError } from "../lib/errorWords";
import { GRANTS_READ } from "../lib/grantPages";
import { andList, fmtCount, fmtInt } from "../lib/format";
import { NotAppliedError, unknownToServer } from "../lib/notApplied";
import {
  PUBLIC_CHANGED_LINE,
  PUBLIC_DRY_RUN_TITLE,
  PUBLIC_GRANT_ACTION,
  PUBLIC_SUBJECT,
} from "../lib/publicGrantWords";
import { PUBLIC_COLLECTION_REASON } from "../lib/publicGrantGate";
import { placeTitles, rowsWords } from "../lib/withheldPlaces";
import { DryRunConfirm } from "./namespaceSettings/DryRunConfirm";
import { countWords } from "./namespaceSettings/fields";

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
 *  place's withheld rows by rule. The items it opens are those that carry no removal entry,
 *  which every reader reads; any other item the caller reads carries one, which can keep it
 *  from readers outside the org. Any other count is worded as every dry run words it. */
export function publicPreviewLines(p: PublicGrantCounts, title: (ns: string) => string): string[] {
  const named = new Set(["items_readable", "items_without_removals", "rows_readable", "shadow_rows_withheld"]);
  const names = p.feeding_sources.map((f) => f.name);
  const removed = p.items_readable - p.items_without_removals;
  return [
    `${fmtCount(p.items_without_removals, "item", "items")} with no removal entry ${p.items_without_removals === 1 ? "becomes" : "become"} readable outside the org.`,
    ...(removed > 0
      ? [
          `${fmtCount(removed, "more item you read carries", "more items you read carry")} a removal entry, which can withhold ${removed === 1 ? "it" : "them"} from readers outside the org.`,
        ]
      : []),
    `${fmtCount(p.rows_readable, "row becomes", "rows become")} readable outside the org.`,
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
      typeof n === "number" && !named.has(key) ? [`${countWords(key)}: ${fmtInt(n)}`] : [],
    ),
  ];
}

// A server without `dry_run` or `preview_sha256` refuses the key (422 `UNKNOWN_ARGUMENT`) and
// changes nothing, so an answer never names one as not applied: that refusal is the grant
// not applied.
const PUBLIC_NOT_APPLIED = { governance: true, labels: { subject: "a grant readable outside the org" } };

/** Why the control is disabled while the dialog read only part of the collection's grants: a
 *  grant to the public past them would be granted again, with a second audit row. */
const PUBLIC_UNSEEN_REASON = `Only the first ${fmtInt(GRANTS_READ)} grants were read, so it may be readable outside the org already.`;

/** Grant readable outside the org…: a grant of the collection to `public`, as viewer, after a
 *  dry run of what it opens, confirmed with the dry run's hash. `allowed`: the caller is a
 *  collection admin who is also an org admin, or a platform admin; anyone else sees the
 *  control disabled with who may use it. `cut`: the members list holds only the first grants
 *  read, so a grant to the public may be among the rest; the control is disabled, saying so.
 *  `reread`: a dry run or a confirm answered or was refused, so the members are read again.
 *  A restricted collection is refused by the server, in its words, and a server a release
 *  behind as not applied. */
export function PublicGrant({
  org,
  namespace,
  allowed,
  cut,
  reread,
}: {
  org: string;
  namespace: string;
  allowed: boolean;
  cut: boolean;
  reread: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [asked, setAsked] = useState<{ hash: string; lines: string[]; counts: PublicGrantCounts } | null>(null);
  const id = { org, namespace };

  /** One create of the grant to the public, which a server a release behind refuses. The
   *  members are read again after every answer and refusal: the server answers a dry run
   *  with its preview even when another admin granted the collection to the public before
   *  it, so the read is what shows that grant and takes this control away. A grant stored
   *  after the dry run refuses its confirm with `preview_changed`. */
  const send = (opts: { dryRun?: boolean; previewSha256?: string }) =>
    createGrant(id, PUBLIC_SUBJECT, "viewer", opts)
      .catch((e: unknown) => {
        throw unknownToServer(e, "dry_run", "preview_sha256")
          ? new NotAppliedError("grants.create", ["subject"], PUBLIC_NOT_APPLIED)
          : e;
      })
      .finally(reread);

  const dryRun = async () => {
    // The server answers every dry run of a grant to the public with its preview.
    const p = (await send({ dryRun: true })).preview!;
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
        ? `Readable outside the org: ${fmtCount(a.items_without_removals, "item")} with no removal entry and ${fmtCount(a.rows_readable, "row")}.`
        : "Readable outside the org.",
      "ok",
    );
    setAsked(null);
  };

  return (
    <div className="mt-4 space-y-2 border-t border-border pt-4">
      <Unavailable reason={allowed ? (cut ? PUBLIC_UNSEEN_REASON : null) : PUBLIC_COLLECTION_REASON}>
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
                {asked.lines.map((line, i) => (
                  <li key={i}>{line}</li>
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
