import { type ReactNode, useEffect, useId, useState } from "react";
import {
  previewOntologyEntry,
  type LayerEffect,
  type OntologyKind,
  type TryPreview,
  type TryTerm,
} from "../../api/structure";
import { docsCount, docsText, type DocsTextKey } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { isOpAbsent } from "../../lib/opAbsent";
import { SectionHeading } from "../../components/ui";

const t = docsText;

/** How long the form stays unchanged before its line is rendered again. */
const PREVIEW_WAIT_MS = 600;
/** The longest line an agent opening one of a term's files gets; a longer one is left out
 *  (`LINE_TOKENS_MAX`, server/identity/domain/vocabulary_render.py). */
const FILE_LINE_TOKENS_MAX = 200;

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
};
export const whyWords = (why: string) => (WHY[why] ? t(WHY[why]) : why);

/** Why agents would not be told the term `p` renders. A line longer than a prompt's block
 *  is the prompt's alone: an agent opening one of its files still gets the file line when
 *  that fits (`fileGets`), so it is not said as "Not delivered to agents". */
function notDeliveredWords(p: TryPreview, fileGets: boolean): string {
  if (p.why !== "over_budget") return t("ui.structure.preview.not_delivered", { why: whyWords(p.why) });
  return t(fileGets ? "ui.structure.preview.over_budget_file" : "ui.structure.preview.over_budget");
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

export interface PreviewState<R> {
  /** Nothing to ask: no name yet, or a name the dialog refuses itself. */
  idle: boolean;
  /** A server without the try op (a release behind, during an upgrade): no section. */
  gone: boolean;
  /** The last line rendered, kept while a newer ask runs or was refused. */
  good: Rendered | null;
  /** The form changed since its last answer, and a line is asked of it. */
  updating: boolean;
  /** The last refusal of a field, as the caller placed it. Kept, as `good` is, until another
   *  answer renders a line or refuses again, since that answer checks the field again: an
   *  edit in the meantime neither hides it nor has it said again. */
  refused: R | null;
  /** Why the current ask has no line, in words: a refusal in the caller's words, or the
   *  failure behind the preview's lead-in. */
  failed: string | null;
  /** On a seed relation, what a save of the form as asked does; null while no answer to the
   *  current ask holds it. */
  layerEffect: LayerEffect | null;
}

/**
 * The line an agent reads for the term `ask` describes, rendered by the server from the form
 * as it stands, `PREVIEW_WAIT_MS` after its last change; an answer to an older ask is dropped.
 * `place` puts a refusal on the field it names, as a save's refusal is put; one that names no
 * field is said as the refusal it is when `place` gives its words, else (null) as the line's
 * failure, in the error's words. The answer of a server without the op (`isOpAbsent`) ends
 * the previews for the dialog's life. While `typing` (the form holds a value still being
 * typed, which a save would be refused for) no line is asked, and the last answer stays.
 */
export function useLinePreview<R>(
  scope: { org: string; namespace: string },
  ask: PreviewAsk | null,
  place: (e: unknown, ask: PreviewAsk) => R | string | null,
  typing: boolean,
): PreviewState<R> {
  const key = ask ? JSON.stringify(ask) : "";
  const [good, setGood] = useState<Rendered | null>(null);
  const [refused, setRefused] = useState<R | null>(null);
  // The last ask answered, by its key, with its failure's words when it failed and what a
  // save does to a seed relation when it did not.
  const [answered, setAnswered] = useState<{
    key: string;
    failed: string | null;
    effect?: LayerEffect | null;
  } | null>(null);
  const [gone, setGone] = useState(false);
  useEffect(() => {
    if (!ask) {
      setGood(null);
      setRefused(null);
      setAnswered(null);
      return;
    }
    if (gone || typing) return;
    const ctl = new AbortController();
    const wait = window.setTimeout(() => {
      previewOntologyEntry(scope, ask.entry, { signal: ctl.signal })
        .then(({ preview, budget_tokens, layer_effect }) => {
          if (ctl.signal.aborted) return;
          setGood({ preview, budget: budget_tokens });
          setRefused(null);
          setAnswered({ key, failed: null, effect: layer_effect ?? null });
        })
        .catch((e: unknown) => {
          if (ctl.signal.aborted) return;
          if (isOpAbsent(e)) return setGone(true);
          const placed = place(e, ask);
          if (placed !== null && typeof placed !== "string") {
            setRefused(placed);
            return setAnswered({ key, failed: null });
          }
          // Only the error's words take the preview's lead-in: the caller's are a refusal the
          // person can act on, not a line that failed to render.
          const failed =
            typeof placed === "string"
              ? placed
              : t("ui.structure.preview.failed", { error: errorLine(e, { read: true }) });
          setAnswered({ key, failed });
        });
    }, PREVIEW_WAIT_MS);
    return () => {
      window.clearTimeout(wait);
      ctl.abort();
    };
  }, [key, gone, typing]);
  const latest = answered?.key === key ? answered : null;
  return {
    idle: !ask,
    gone,
    good,
    updating: ask !== null && !typing && latest === null,
    refused,
    failed: latest?.failed ?? null,
    layerEffect: latest?.effect ?? null,
  };
}

/**
 * The term dialog's "The line an agent reads": the line a prompt that names the term delivers,
 * with its tokens against the prompt's budget, the line an agent opening one of its files
 * gets, the common-word sentence when only code names it, and why agents would not be told
 * it. It changes as the person types, so no live region announces it. `fix` names the field
 * a refusal is on, as a sentence names it ("code ref 2"); before any line, it takes the place
 * of "Rendering…", and of "Write a name…" for a name the dialog refuses itself.
 */
export function LinePreview({
  state,
  name,
  kind,
  fix,
}: {
  state: PreviewState<unknown>;
  name: string;
  kind: OntologyKind;
  fix: string | null;
}) {
  const id = useId();
  if (state.gone) return null;
  const note = "m-0 text-xs text-text-muted";
  const shown = state.good;
  const fixNote = fix !== null && <p className={note}>{t("ui.structure.preview.fix", { field: fix })}</p>;
  let body: ReactNode;
  if (state.idle) body = fixNote || <p className={note}>{t("ui.structure.preview.no_name")}</p>;
  else if (state.failed) body = <p className="m-0 text-xs text-danger">{state.failed}</p>;
  else if (!shown) body = fixNote || <p className={note}>{t("ui.structure.preview.rendering")}</p>;
  else {
    const { preview: p, budget } = shown;
    const tokens = fmtInt(p.tokens);
    const fileGets = p.code !== "none" && p.file_tokens <= FILE_LINE_TOKENS_MAX;
    body = (
      <>
        {state.updating && <p className={note}>{t("ui.structure.preview.updating")}</p>}
        {fixNote}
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
            {!fileGets && (
              <p className={`${note} mt-1`}>
                {t("ui.structure.preview.file_long", { max: fmtInt(FILE_LINE_TOKENS_MAX) })}
              </p>
            )}
          </figure>
        )}
        {p.code_only && <p className="m-0 text-xs">{codeOnlyWords(name, kind, p.code_refs.length > 0)}</p>}
        {!p.delivered && <p className="m-0 text-xs">{notDeliveredWords(p, fileGets)}</p>}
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
