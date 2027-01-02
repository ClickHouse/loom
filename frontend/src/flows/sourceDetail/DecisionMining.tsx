import { useEffect, useId, useRef, useState } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextField } from "@clickhouse/click-ui/TextField";
import { type KnowledgeSourceUpdateChanges, updateKnowledgeSource } from "../../api/knowledgeSources";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert, SectionHeading } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import {
  MINING_DISCOVERING,
  miningBudget,
  miningNoticeWait,
  miningProgress,
  miningQueued,
  miningQuiet,
  miningReason,
  miningSelection,
  type MiningOptionsChange,
  type MiningView,
  ROLLING_MINING_QUESTION,
  ROLLING_MINING_WARNING,
} from "../../lib/decisionMining";
import { humanizeError } from "../../lib/errorWords";
import {
  type KnowledgeSourceDetail,
  MINE_DECISIONS_HELP,
  MINE_DECISIONS_LABEL,
  minesPerItem,
  miningPending,
  miningWaitLine,
  okChannelNames,
  PER_ITEM_MINING_LINE,
  ROLLING_MINED_LINE,
  ROLLING_MINING_HELP,
  SOURCE_FIELD_LABELS,
  underWindow,
} from "../../lib/knowledgeSources";
import { useNamespaceRole } from "../../lib/namespaceRole";
import { requireApplied } from "../../lib/notApplied";
import { NoticeChanged } from "../SlackNotice";

export const MINING_HEADING = "Decision mining";
export const BUDGET_LABEL = "Daily budget (USD)";
export const QUIET_LABEL = "Quiet period (minutes)";
export const QUIET_SECONDS_LABEL = "Quiet period (seconds)";
export const USE_DEFAULT = "Use the deployment default";
export const RAISE_BUDGET = "Raise the budget";
export const SAVE_BUDGET = "Save budget";
export const SAVE_QUIET = "Save quiet period";
/** The most a budget and a quiet period may be, as the server bounds them (a server unit
 *  test holds them equal). */
export const BUDGET_MAX = 100_000;
export const QUIET_MAX_SECONDS = 604_800;

const UPDATE_OP = "knowledge.source.update";

/** A budget as typed: dollars and cents at most, or null for anything else. */
function typedBudget(text: string): number | null {
  const value = text.trim();
  if (!/^\d{1,6}(\.\d{1,2})?$/.test(value)) return null;
  const n = Number(value);
  return n <= BUDGET_MAX ? n : null;
}

/** A quiet period as typed in steps of `unit` seconds, in seconds, or null for anything
 *  else. */
function typedQuiet(text: string, unit: number): number | null {
  const value = text.trim();
  if (!/^\d{1,6}$/.test(value)) return null;
  const seconds = Number(value) * unit;
  return seconds <= QUIET_MAX_SECONDS ? seconds : null;
}

/** The budget field's text: the dollars as stored. */
const shownBudget = (usd: number) => String(usd);
/** The quiet period field's step: minutes, or seconds for a stored period of another
 *  length, so the field shows it as stored. */
const quietUnit = (seconds: number) => (seconds % 60 === 0 ? 60 : 1);
/** The quiet period field's text: the stored period in its field's step. */
const shownQuiet = (seconds: number) => String(seconds / quietUnit(seconds));

/** What a save changes, so the control pressed alone shows it is busy: a field set, or
 *  put back to the deployment's default (`-reset`). */
type Field = "switch" | "budget" | "budget-reset" | "quiet" | "quiet-reset";

/**
 * A source's decision mining in its details' Content section: the lines `loom knowledge
 * source inspect` prints for the same view (`lib/decisionMining`), whether it is mined and
 * why, how far its documents are, what it mines, its budget and its quiet period. To the
 * place's administrator the switch, the budget and the quiet period are inputs: a save
 * sends only the field it changes (the switch as `mine_decisions`, the others in
 * `mining`), and Use the deployment default names its field in `mining.reset`, so the
 * selection never changes with the budget. A source that cannot mine shows why and
 * nothing else. A server a release behind that names a field in `ignored_args` stored
 * nothing of it, which is shown as not applied. A source under a rolling window says that
 * mining purges its decisions, confirmed or not, with the window, and turning it on asks
 * first. A switch change that rewrote a chat source's notice shows the notice to post
 * again, with the channels left waiting for it; otherwise a chat source's channels waiting
 * for the notice that names mining are counted, for the place's administrator as a link to
 * the waiting list that confirms them.
 */
export function DecisionMining({
  org,
  namespace,
  detail,
  onChanged,
  onShowWaiting,
}: {
  org: string;
  namespace: string;
  detail: KnowledgeSourceDetail;
  /** The server stored a change: the details read the source again. */
  onChanged: () => void;
  /** Shows the source's channels waiting for the mining notice; absent where the details
   *  hold no waiting list. */
  onShowWaiting?: () => void;
}) {
  const view = detail.mining;
  if (!view) return null;
  if (view.not_mined) {
    return (
      <div>
        <SectionHeading label={MINING_HEADING} level={4} />
        <p className="text-sm">Not mined: {view.not_mined}</p>
      </div>
    );
  }
  return (
    <MiningBlock
      org={org}
      namespace={namespace}
      detail={detail}
      view={view}
      onChanged={onChanged}
      onShowWaiting={onShowWaiting}
    />
  );
}

function MiningBlock({
  org,
  namespace,
  detail,
  view,
  onChanged,
  onShowWaiting,
}: {
  org: string;
  namespace: string;
  detail: KnowledgeSourceDetail;
  view: MiningView;
  onChanged: () => void;
  onShowWaiting?: () => void;
}) {
  const id = useId();
  const admin = useNamespaceRole(namespace) === "admin";
  const budgetInput = useRef<HTMLInputElement>(null);
  const [budgetText, setBudgetText] = useState(() => shownBudget(view.daily_budget_usd));
  const [quietText, setQuietText] = useState(() => shownQuiet(view.quiet_period_s));
  const [busy, setBusy] = useState<Field | null>(null);
  const [error, setError] = useState<unknown>(null);
  // The switch as a save here stored it, until the next read: turned on, the starting
  // line shows until that read says otherwise.
  const [held, setHeld] = useState<boolean | null>(null);
  // A switch change that rewrote a chat source's notice, and its channels left waiting.
  const [notice, setNotice] = useState<{ text: string; hint: string; waiting: number } | null>(null);
  // A reloaded view replaces what the fields show and what this block said of a save: the
  // view counts the waiting channels from then on.
  useEffect(() => {
    setBudgetText(shownBudget(view.daily_budget_usd));
    setQuietText(shownQuiet(view.quiet_period_s));
    setHeld(null);
    setNotice((n) => (n?.waiting ? { ...n, waiting: 0 } : n));
  }, [view]);
  const budget = typedBudget(budgetText);
  // The budget field showing the stored value is unchanged, however many decimals the CLI
  // or the API stored: it is neither refused nor sent.
  const budgetStored = budgetText.trim() === shownBudget(view.daily_budget_usd);
  const budgetChanged = budget !== null && budget !== view.daily_budget_usd;
  const unit = quietUnit(view.quiet_period_s);
  const quiet = typedQuiet(quietText, unit);
  const quietChanged = quiet !== null && quiet !== view.quiet_period_s;

  const send = async (field: Field, changes: KnowledgeSourceUpdateChanges, sent: string[]) => {
    setBusy(field);
    setError(null);
    try {
      const answer = await updateKnowledgeSource({ org, namespace }, detail.name, changes);
      requireApplied(UPDATE_OP, answer, sent, { labels: SOURCE_FIELD_LABELS });
      if (field === "switch") {
        setHeld(changes.mine_decisions === true);
        // The notice says whether a language model reads the channels: turning mining on
        // or off rewrote it after the members were told, and turning it on answers the
        // read channels left waiting for it.
        const text = detail.kind === "slack" ? (answer.notice ?? "") : "";
        const hint = text ? (answer.hint ?? "") : "";
        const waiting = hint ? (answer.channels ?? []).filter(miningPending).length : 0;
        if (text && text !== (detail.notice ?? "")) setNotice({ text, hint, waiting });
      }
      onChanged();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  };
  const setOptions = (field: Field, mining: MiningOptionsChange) => send(field, { mining }, ["mining"]);
  const setSwitch = async (on: boolean) => {
    if (
      on &&
      view.rolling === true &&
      !(await confirmAction({
        title: ROLLING_MINING_QUESTION,
        message: ROLLING_MINING_WARNING,
        confirmLabel: "Turn on",
      }))
    ) {
      return;
    }
    await send("switch", { mine_decisions: on }, ["mine_decisions"]);
  };

  const on = held ?? view.mine_decisions === true;
  const reason = miningReason(view);
  // The server withheld the source's counts, or shows no caller a per-item source's: the
  // view's counts and spend read 0 and false.
  const perItem = minesPerItem(detail);
  const withheld = detail.counts_withheld === true || perItem;
  const progress = held === null ? miningProgress(view, withheld, perItem) : held ? MINING_DISCOVERING : "";
  // Counted from the view read after a save: until then the rewritten notice's own link
  // says how many channels wait.
  const waiting = held === null ? miningNoticeWait(view) : "";
  const queued = miningQueued(view, withheld);
  return (
    <section className="space-y-2" aria-labelledby={`${id}heading`}>
      <SectionHeading id={`${id}heading`} label={MINING_HEADING} level={4} />
      {admin ? (
        <div>
          <Switch
            label={MINE_DECISIONS_LABEL}
            checked={on}
            disabled={busy !== null}
            onCheckedChange={(checked) => void setSwitch(checked === true)}
            aria-describedby={`${id}switch-help`}
          />
          <p id={`${id}switch-help`} className="mt-1 text-xs text-text-muted">
            {underWindow(detail) ? ROLLING_MINING_HELP : MINE_DECISIONS_HELP}
          </p>
        </div>
      ) : (
        <p className="text-sm">{on ? (underWindow(detail) ? ROLLING_MINED_LINE : "On") : "Off"}</p>
      )}
      {perItem && <p className="text-sm">{PER_ITEM_MINING_LINE}</p>}
      {!!reason && <p className="text-sm">{reason}</p>}
      {!!progress && <p className="text-sm">{progress}</p>}
      {!!waiting && (
        <p className="text-sm">
          {admin && onShowWaiting ? (
            <Link component="button" type="button" size="sm" onClick={onShowWaiting}>
              {waiting}
            </Link>
          ) : (
            waiting
          )}
        </p>
      )}
      {notice && (
        <div className="space-y-2">
          {!!notice.hint && (
            <p className="text-sm" role="status">
              {notice.hint}{" "}
              {notice.waiting > 0 && onShowWaiting ? (
                <Link component="button" type="button" size="sm" onClick={onShowWaiting}>
                  {miningWaitLine(notice.waiting)}
                </Link>
              ) : (
                notice.waiting > 0 && `${miningWaitLine(notice.waiting)}.`
              )}
            </p>
          )}
          <NoticeChanged notice={notice.text} names={okChannelNames(detail.channels)} onDone={() => setNotice(null)} />
        </div>
      )}
      <p className="text-sm">{miningSelection(view)}</p>
      {miningBudget(view, withheld).map((line) => (
        <p key={line} className="text-sm">
          {line}
        </p>
      ))}
      {!!queued && (
        <p className="text-sm">
          {queued}
          {admin && (
            <>
              {" "}
              <Link component="button" type="button" size="sm" onClick={() => budgetInput.current?.focus()}>
                {RAISE_BUDGET}
              </Link>
            </>
          )}
        </p>
      )}
      <p className="text-sm">{miningQuiet(view)}</p>
      {admin && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-end gap-2">
            <div className="w-40">
              <TextField
                ref={budgetInput}
                id={`${id}budget`}
                label={BUDGET_LABEL}
                value={budgetText}
                inputMode="decimal"
                error={
                  budget === null && !budgetStored
                    ? `Type an amount from 0 to ${BUDGET_MAX}, cents at most.`
                    : undefined
                }
                onChange={setBudgetText}
              />
            </div>
            <BusyButton
              type="secondary"
              htmlType="button"
              busy={busy === "budget"}
              aria-disabled={!budgetChanged || (busy !== null && busy !== "budget") || undefined}
              onClick={() =>
                busy === null &&
                budgetChanged &&
                budget !== null &&
                void setOptions("budget", { daily_budget_usd: budget })
              }
            >
              {SAVE_BUDGET}
            </BusyButton>
            {!view.daily_budget_default && (
              <BusyButton
                type="empty"
                htmlType="button"
                busy={busy === "budget-reset"}
                aria-disabled={(busy !== null && busy !== "budget-reset") || undefined}
                aria-label={`${USE_DEFAULT} for the budget`}
                onClick={() => busy === null && void setOptions("budget-reset", { reset: ["daily_budget_usd"] })}
              >
                {USE_DEFAULT}
              </BusyButton>
            )}
          </div>
          <div className="flex flex-wrap items-end gap-2">
            <div className="w-40">
              <TextField
                id={`${id}quiet`}
                label={unit === 60 ? QUIET_LABEL : QUIET_SECONDS_LABEL}
                value={quietText}
                inputMode="numeric"
                error={
                  quiet === null
                    ? `Type whole ${unit === 60 ? "minutes" : "seconds"} from 0 to ${QUIET_MAX_SECONDS / unit}.`
                    : undefined
                }
                onChange={setQuietText}
              />
            </div>
            <BusyButton
              type="secondary"
              htmlType="button"
              busy={busy === "quiet"}
              aria-disabled={!quietChanged || (busy !== null && busy !== "quiet") || undefined}
              onClick={() =>
                busy === null && quietChanged && quiet !== null && void setOptions("quiet", { quiet_period_s: quiet })
              }
            >
              {SAVE_QUIET}
            </BusyButton>
            {!view.quiet_period_default && (
              <BusyButton
                type="empty"
                htmlType="button"
                busy={busy === "quiet-reset"}
                aria-disabled={(busy !== null && busy !== "quiet-reset") || undefined}
                aria-label={`${USE_DEFAULT} for the quiet period`}
                onClick={() => busy === null && void setOptions("quiet-reset", { reset: ["quiet_period_s"] })}
              >
                {USE_DEFAULT}
              </BusyButton>
            )}
          </div>
        </div>
      )}
      {!!error && <Alert role="alert" state="danger" text={humanizeError(error)} />}
    </section>
  );
}
