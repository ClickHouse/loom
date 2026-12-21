import { type ReactNode, useEffect, useId, useState } from "react";
import {
  previewOntologyEntry,
  type OntologyEntry,
  type OntologyKind,
  type TryPreview,
  type TryTerm,
  type VocabularyDelivery,
} from "../../api/structure";
import { docsCount, docsText, type DocsTextKey } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { isOpAbsent } from "../../lib/opAbsent";
import { SectionHeading } from "../../components/ui";

const t = docsText;

/** How long the form stays unchanged before its line is rendered again. */
const PREVIEW_WAIT_MS = 600;

/** How a prompt writes `word` as code, which the common-word guard lets match: in backticks,
 *  capitalised mid-sentence, before a `.`. */
export const codeForms = (word: string) =>
  t("ui.structure.code_forms", { key: word, Key: word.charAt(0).toUpperCase() + word.slice(1) });

/** Why agents are not told a term (the try op's `why`), in words; a reason this dashboard
 *  does not know (a newer server's) as the server wrote it. */
const WHY: Readonly<Record<string, DocsTextKey>> = {
  pending: "ui.structure.why.pending",
  retired: "ui.structure.why.retired",
  no_notes_or_refs: "ui.structure.why.no_notes_or_refs",
  delivery_off: "ui.structure.why.delivery_off",
  over_cap: "ui.structure.why.over_cap",
  over_budget: "ui.structure.why.over_budget",
};
export const whyWords = (why: string) => (WHY[why] ? t(WHY[why]) : why);

/** Why a term served not delivered is not, by the rule the server applies: its status, then
 *  its notes and refs, then the namespace's delivery. */
export function notDeliveredWhy(e: OntologyEntry, delivery: VocabularyDelivery | null): string {
  if (e.status !== "accepted") return e.status === "pending" ? "pending" : "retired";
  if (!e.usage_notes && !e.code_refs.length && !e.code_refs_hidden) return "no_notes_or_refs";
  return delivery?.enabled === false ? "delivery_off" : "over_cap";
}

/** The common-word sentence of a term only code names: without the file clause when it has
 *  no code refs, and for an attribute, which takes no aliases, with the remedy of a name of
 *  two or more words. */
function codeOnlyWords(name: string, kind: OntologyKind, refs: boolean): string {
  const key: DocsTextKey =
    kind === "attribute"
      ? refs
        ? "ui.structure.code_only_attribute"
        : "ui.structure.code_only_attribute_no_refs"
      : refs
        ? "ui.structure.code_only"
        : "ui.structure.code_only_no_refs";
  return t(key, { name, forms: codeForms(name) });
}

/** What the dialog asks a line of: the try op's `entry`, and the form key of each code ref it
 *  sends, in order, so a refusal of ref `index` lands on that ref's field. */
export interface PreviewAsk {
  entry: TryTerm;
  refKeys: number[];
}

/** A rendered line, and the tokens a prompt's block holds. */
interface Rendered {
  preview: TryPreview;
  budget: number;
}

/** The last answer to an ask, by the ask's key. */
type Outcome =
  | ({ key: string; kind: "answer" } & Rendered)
  | { key: string; kind: "refused"; refKey: number; words: string }
  | { key: string; kind: "failed"; text: string };

export interface PreviewState {
  /** No name yet: there is nothing to render. */
  idle: boolean;
  /** A server without the try op (a release behind, during an upgrade): no section. */
  gone: boolean;
  /** The last line rendered, kept while a newer ask runs or was refused. */
  good: Rendered | null;
  /** The form changed since its last answer. */
  updating: boolean;
  /** The current ask's refusal of a code ref: the ref's form key and its field's words. */
  refused: { refKey: number; words: string } | null;
  /** The current ask's other failure, in words. */
  failed: string | null;
}

/**
 * The line an agent reads for the term `ask` describes, rendered by the server from the form
 * as it stands, `PREVIEW_WAIT_MS` after its last change; an answer to an older ask is dropped.
 * A refusal of a code ref is worded by `refWords` from its detail (null for a reason it does
 * not word, shown as a failure); a 404 ends the previews for the dialog's life.
 */
export function useLinePreview(
  scope: { org: string; namespace: string },
  ask: PreviewAsk | null,
  refWords: (detail: Record<string, unknown>) => string | null,
): PreviewState {
  const key = ask ? JSON.stringify(ask) : "";
  const [good, setGood] = useState<Rendered | null>(null);
  const [last, setLast] = useState<Outcome | null>(null);
  const [gone, setGone] = useState(false);
  useEffect(() => {
    if (!ask) {
      setGood(null);
      setLast(null);
      return;
    }
    if (gone) return;
    const ctl = new AbortController();
    const wait = window.setTimeout(() => {
      previewOntologyEntry(scope, ask.entry, { signal: ctl.signal })
        .then(({ preview, budget_tokens }) => {
          if (ctl.signal.aborted) return;
          const rendered = { preview, budget: budget_tokens };
          setGood(rendered);
          setLast({ key, kind: "answer", ...rendered });
        })
        .catch((e: unknown) => {
          if (ctl.signal.aborted) return;
          if (isOpAbsent(e)) return setGone(true);
          const index = e instanceof ApiError && typeof e.detail.index === "number" ? e.detail.index : 0;
          const refKey = ask.refKeys[index - 1];
          const words = refKey === undefined ? null : refWords((e as ApiError).detail);
          setLast(
            refKey !== undefined && words
              ? { key, kind: "refused", refKey, words }
              : { key, kind: "failed", text: humanizeError(e, { read: true }) },
          );
        });
    }, PREVIEW_WAIT_MS);
    return () => {
      window.clearTimeout(wait);
      ctl.abort();
    };
  }, [key, gone]);
  const latest = last?.key === key ? last : null;
  return {
    idle: !ask,
    gone,
    good,
    updating: ask !== null && latest === null,
    refused: latest?.kind === "refused" ? latest : null,
    failed: latest?.kind === "failed" ? latest.text : null,
  };
}

/**
 * The term dialog's "The line an agent reads": the line a prompt that names the term delivers,
 * with its tokens against the prompt's budget, the line an agent opening one of its files
 * gets, the common-word sentence when only code names it, and why agents would not be told
 * it. It changes as the person types, so no live region announces it. `fixRef` is the field
 * number of a refused code ref.
 */
export function LinePreview({
  state,
  name,
  kind,
  fixRef,
}: {
  state: PreviewState;
  name: string;
  kind: OntologyKind;
  fixRef: number | null;
}) {
  const id = useId();
  if (state.gone) return null;
  const note = "m-0 text-xs text-text-muted";
  const shown = state.good;
  let body: ReactNode;
  if (state.idle) body = <p className={note}>{t("ui.structure.preview.no_name")}</p>;
  else if (state.failed)
    body = <p className="m-0 text-xs text-danger">{t("ui.structure.preview.failed", { error: state.failed })}</p>;
  else if (!shown) body = <p className={note}>{t("ui.structure.preview.rendering")}</p>;
  else {
    const { preview: p, budget } = shown;
    const tokens = fmtInt(p.tokens);
    body = (
      <>
        {state.updating && <p className={note}>{t("ui.structure.preview.updating")}</p>}
        {fixRef !== null && <p className={note}>{t("ui.structure.preview.fix_ref", { n: String(fixRef) })}</p>}
        <pre className="m-0 whitespace-pre-wrap break-words rounded bg-surface-2 p-2 font-mono text-xs">{p.line}</pre>
        <p className={note}>
          {budget
            ? t("ui.structure.preview.tokens", { tokens, budget: fmtInt(budget) })
            : t("ui.structure.preview.tokens_off", { tokens })}
        </p>
        {p.code === "count" && <p className={note}>{docsCount("ui.structure.preview.count", p.code_refs.length)}</p>}
        {p.code !== "none" && (
          <figure className="m-0" aria-labelledby={`${id}file`}>
            <figcaption id={`${id}file`} className={note}>
              {t("ui.structure.preview.file_line")}
            </figcaption>
            <pre className="m-0 mt-1 whitespace-pre-wrap break-words rounded bg-surface-2 p-2 font-mono text-xs">
              {p.file_line}
            </pre>
          </figure>
        )}
        {p.code_only && <p className="m-0 text-xs">{codeOnlyWords(name, kind, p.code_refs.length > 0)}</p>}
        {!p.delivered && (
          <p className="m-0 text-xs">{t("ui.structure.preview.not_delivered", { why: whyWords(p.why) })}</p>
        )}
      </>
    );
  }
  return (
    <section className="space-y-2">
      <SectionHeading label={t("ui.structure.preview.heading")} level={3} />
      {body}
    </section>
  );
}
