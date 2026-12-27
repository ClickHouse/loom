import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  inspectKnowledgeSource,
  listKnowledgeSources,
  parseKnowledgeSourceLinks,
  updateKnowledgeSource,
  type KnowledgeSourceParsedLink,
  type KnowledgeSourceUpdateChanges,
  type KnowledgeSourceUpdateResult,
} from "../api/knowledgeSources";
import { docsText } from "../lib/docsText";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { ApiError } from "../lib/errors";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import {
  actorScope,
  authorTagsBody,
  authorTagsChoice,
  BACKFILL_PROBLEM,
  backfillDaysValid,
  cadenceRefusal,
  cadenceRefusalLine,
  CHANNEL_SHORT,
  commentsChoice,
  databaseNotDataSource,
  followItem,
  followPatternProblems,
  githubRepositories,
  channelLabel,
  channelName,
  detailsHidden,
  hasMiningSwitch,
  hoursMinutes,
  isNotionExclusion,
  isRolling,
  isTrackerItem,
  LINEAR_DATA_SETS,
  MAX_BACKFILL_DAYS,
  MINE_DECISIONS_HELP,
  MINE_DECISIONS_LABEL,
  miningPending,
  miningWaitLine,
  notionExclusionProblems,
  notionExclusions,
  okChannelNames,
  patternItemChanged,
  privateRepositoriesLabel,
  proposeItem,
  proposePatternProblems,
  pullsOffLine,
  pullsStatusLine,
  replaceDatabaseRow,
  repositoryProblems,
  rollingChoice,
  rollingDaysValid,
  ROLLING_DAYS_HELP,
  ROLLING_DAYS_LABEL,
  ROLLING_DAYS_MAX,
  ROLLING_DAYS_MIN,
  ROLLING_DAYS_PROBLEM,
  ROLLING_NOT_MINED,
  ROLLING_REDERIVE_HELP,
  ROLLING_REDERIVE_LABEL,
  slackChannelsOf,
  slackRefusalLines,
  SOURCE_FIELD_LABELS,
  sourceItemText,
  sourceLinkProblems,
  sourceLinks,
  storedFollowItem,
  storedPatternItem,
  toggleLinearInclude,
  trackerItemSets,
  trackerItemText,
  trackerOptions,
  orderedFields,
  sameFields,
  storedHistoryFields,
  trackerSetChanges,
  unattestedRepositories,
  UNSHARE_BOUND_HELP,
  UNSHARE_BOUND_LABEL,
  UNSHARE_BOUND_MAX_S,
  UNSHARE_BOUND_PROBLEM,
  unshareBoundOf,
  unshareFields,
  unshareSeconds,
  type KnowledgeSource,
  type KnowledgeSourceChannel,
  type KnowledgeSourceRepositoryState,
} from "../lib/knowledgeSources";
import { notApplied, notAppliedLine } from "../lib/notApplied";
import {
  boardRuleProblems,
  boardRulesOf,
  boardsMaxLine,
  itemBoards,
  repositoryOf,
  sameBoards,
  type KnowledgeSourceProposedBoard,
} from "../lib/sourceBoards";
import { RecordingSettingsEdit } from "./RecordingSettingsEdit";
import { NoticeChanged, SlackAttestation, SlackRefusal } from "./SlackNotice";
import { useClassification } from "./SlackPrivateChannels";
import { useStore } from "../lib/state";
import { Alert } from "../components/ui/Alert";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";
import { FollowPatterns } from "./FollowPatterns";
import { IssueHistoryFields } from "./IssueHistoryFields";
import { LinearArchived, LinearPrivateTeamsFixed } from "./LinearTeamOptions";
import {
  DatabaseRefusal,
  FOLLOW_CHANNELS_LABEL,
  FOLLOW_NOTHING_READ,
  NotionExclusionFields,
  PULLS_LABEL,
  ProposeSwitch,
} from "./SourceRegistrationFields";
import { SourceAuthorTags } from "./SourceAuthorTags";
import { SourceComments } from "./SourceComments";
import { SourceLinkPreview, validateSourceLinkPreview } from "./SourceLinkPreview";
import { BoardRulesField, BoardsField, ProposedBoards, type BoardsKnown } from "./SourceBoards";

interface Props {
  org: string;
  namespace: string;
  source: KnowledgeSource;
  canManage: boolean;
  onClose: () => void;
  onUpdated: () => void;
  onCloseAutoFocus?: (event: Event) => void;
  /** Closes the dialog and opens the source's waiting list at its channels waiting for the
   *  mining notice; absent where the page offers no details. */
  onShowWaiting?: () => void;
}

/** The hours field's top: the bound's, 7 days. */
const UNSHARE_BOUND_MAX_HOURS = UNSHARE_BOUND_MAX_S / 3600;

/** A definite refusal: the server answered that it wrote nothing. A lost answer, a timeout,
 *  a conflict or a server error leaves the outcome unknown. */
function refused(e: unknown): boolean {
  return e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 408 && e.status !== 409;
}

/** A slack update's check answered with the notice: the channels it adds are readable, or
 *  it widens the backfill window. */
function noticeAsked(e: unknown): e is ApiError {
  return e instanceof ApiError && e.code === "BAD_CONFIG" && e.detail.reason === "members_not_notified";
}

/** A link to a channel the source holds adds nothing, and the update's check would answer
 *  the notice for no channel: the person removes it before the check. */
function heldLinkProblems(parsed: KnowledgeSourceParsedLink[], channels: KnowledgeSourceChannel[]): string[] {
  const held = new Map(channels.map((c) => [c.id, c]));
  return parsed.flatMap((row) => {
    const c = held.get(String(row.item.id ?? ""));
    return c ? [`${row.link}: ${channelName(c)} is already a channel of this source; remove this link.`] : [];
  });
}

/** The line of a save an older server answered without `missed`. One that `stored` the
 *  rest says so, and offers a retry only for a field the form still holds: the members'
 *  statement left with the links it was given for, and no control gives it alone. */
function unappliedLine(missed: string[], stored: boolean): string {
  if (!stored) return notAppliedLine(missed, { labels: SOURCE_FIELD_LABELS });
  const then = missed.some((f) => f !== "members_notified") ? docsText("ui.not_applied.then") : "";
  return notAppliedLine(missed, { stored: "Saved", labels: SOURCE_FIELD_LABELS, then });
}

export function EditSourceItemsDialog(props: Props) {
  const scope = useStore(actorScope);
  const key = JSON.stringify([scope, props.org, props.namespace, props.source, props.canManage]);
  // A recording source holds no items: its settings are its config.
  if (props.source.kind === "recording") return <RecordingSettingsEdit key={key} {...props} />;
  return <EditSourceItems key={key} {...props} />;
}

function EditSourceItems({
  org,
  namespace,
  source,
  canManage,
  onClose,
  onUpdated,
  onCloseAutoFocus,
  onShowWaiting,
}: Props) {
  const mounted = useMounted();
  const whoami = useStore((s) => s.whoami);
  // An ended session keeps the dialog and its input; changes wait for sign-in.
  const expired = useStore((s) => s.sessionExpired);
  const actor = actorScope(useStore.getState());
  const current = () => mounted.current && actor === actorScope(useStore.getState());
  const permitted =
    canManage &&
    (source.credential_mode !== "connected" ||
      (whoami?.org === org && !!whoami?.subject && source.owned_by_caller === true && !detailsHidden(source)));
  const allowed = permitted && !expired;
  const running = useRef(false);
  const linksField = useRef<HTMLDivElement>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const [linksText, setLinksText] = useState("");
  const [items, setItems] = useState(source.items ?? []);
  // A slack source's rows are its channels, with their names and statuses.
  const slack = source.kind === "slack";
  // A github source adds repositories by name, never by a content link.
  const github = source.kind === "github";
  const [channels, setChannels] = useState(() => slackChannelsOf(source));
  const [removed, setRemoved] = useState<number[]>([]);
  // The switch as the server holds it, and as the form has it; null: the source has none.
  const [storedMining, setStoredMining] = useState(hasMiningSwitch(source) ? source.mine_decisions === true : null);
  const [mining, setMining] = useState(storedMining);
  const miningChanged = mining !== storedMining;
  // A slack source's follow item as the server holds it (null: none), and the switch and
  // its patterns as the form has them. A changed item replaces the stored one in
  // `add_items`; the switch turned off removes it.
  const [storedFollow, setStoredFollow] = useState(() => (slack ? storedFollowItem(source.items) : null));
  const [following, setFollowing] = useState(storedFollow !== null);
  const [includeText, setIncludeText] = useState((storedFollow?.include ?? []).join("\n"));
  const [excludeText, setExcludeText] = useState((storedFollow?.exclude ?? []).join("\n"));
  const followSent = following ? followItem(includeText, excludeText) : null;
  const followChanged = slack && patternItemChanged(followSent, storedFollow);
  // Its propose item likewise. A source of private channels proposes none, so it is shown
  // no switch.
  const proposable = slack && !source.kind_options?.private_channels;
  const [storedPropose, setStoredPropose] = useState(() => (slack ? storedPatternItem(source.items, "propose") : null));
  const [proposing, setProposing] = useState(storedPropose !== null);
  const [proposeIncludeText, setProposeIncludeText] = useState((storedPropose?.include ?? []).join("\n"));
  const [proposeExcludeText, setProposeExcludeText] = useState((storedPropose?.exclude ?? []).join("\n"));
  const proposeSent = proposing ? proposeItem(proposeIncludeText, proposeExcludeText) : null;
  const proposeChanged = slack && patternItemChanged(proposeSent, storedPropose);
  // The author tags likewise; null: the source takes no kind options.
  const [storedTags, setStoredTags] = useState(source.kind_options ? authorTagsChoice(source.kind_options) : null);
  const [tags, setTags] = useState(storedTags);
  const tagsChanged = tags !== storedTags;
  // A shared Drive source's comments likewise; null: the source has no checkbox.
  const [storedComments, setStoredComments] = useState(commentsChoice(source));
  const [comments, setComments] = useState(storedComments);
  const commentsChanged = comments !== storedComments;
  // A shared Drive source's window and re-derive switch likewise; null: the source has
  // neither (a connected or crawl source keeps the defaults).
  const [storedRolling, setStoredRolling] = useState(() => rollingChoice(source));
  const [rollingText, setRollingText] = useState(storedRolling === null ? "" : String(storedRolling.days));
  const [rederive, setRederive] = useState(storedRolling?.rederive ?? null);
  const rollingValid = storedRolling === null || rollingDaysValid(rollingText);
  const rollingDays = storedRolling !== null && rollingValid ? Number(rollingText.trim()) : null;
  const rollingDaysChanged = storedRolling !== null && rollingDays !== null && rollingDays !== storedRolling.days;
  const rederiveChanged = storedRolling !== null && rederive !== null && rederive !== storedRolling.rederive;
  // A shared page store source's unshare bound likewise, in hours and minutes; null: the
  // source holds none (another source, or a server that does not answer it).
  const [storedUnshare, setStoredUnshare] = useState(() => unshareBoundOf(source));
  const [unshareHours, setUnshareHours] = useState(() => unshareFields(storedUnshare).hours);
  const [unshareMinutes, setUnshareMinutes] = useState(() => unshareFields(storedUnshare).minutes);
  const unshare = storedUnshare === null ? null : unshareSeconds(unshareHours, unshareMinutes);
  const unshareValid = storedUnshare === null || unshare !== null;
  // The bound Save sends: the fields' once they change it.
  const unshareSent = unshare !== null && unshare !== storedUnshare ? unshare : null;
  // A tracker source's team and workspace rows each have their data sets; `sets` holds the
  // rows edited here, by index, and Save sends each changed one again with its `include`.
  // Customer requests are offered, as on the add form, on a restricted place alone.
  const tracker = source.kind === "linear" && items.some(isTrackerItem);
  const [sets, setSets] = useState<Record<number, string[]>>({});
  const classification = useClassification(org, namespace, tracker);
  const restricted = classification === "restricted";
  const setChanges = tracker ? trackerSetChanges(items, sets, removed, classification === "standard") : [];
  const setsChanged = setChanges.length > 0;
  // Such a source's archived issues as the server holds them, and as the form has them, and
  // who reads its private teams, which no update changes; null: the source takes neither.
  const lifecycle = trackerOptions(source);
  const [storedArchived, setStoredArchived] = useState(lifecycle?.archived ?? null);
  const [archived, setArchived] = useState(storedArchived);
  const archivedChanged = archived !== storedArchived;
  // Its history fields as the entry answers them, and as the form has them; null: the
  // source reads no issue history, or the server does not answer them.
  const [storedHistory, setStoredHistory] = useState(() => storedHistoryFields(source));
  const [history, setHistory] = useState(storedHistory?.fields ?? null);
  const historyChanged = storedHistory !== null && history !== null && !sameFields(history, storedHistory.fields);
  // A page store source that reads its workspace takes exclusions to add; the held ones are
  // rows, removed as any item is.
  const workspace = source.kind === "notion" && items.some((item) => item.type === "workspace");
  const [excludedSourcesText, setExcludedSourcesText] = useState("");
  const [excludedCreatorsText, setExcludedCreatorsText] = useState("");
  const addedExclusions = workspace ? notionExclusions(excludedSourcesText, excludedCreatorsText) : [];
  const heldExclusions = items.filter((item, index) => isNotionExclusion(item) && !removed.includes(index)).length;
  // A database's id pasted as an excluded data source: its data sources, to put in its place.
  const [database, setDatabase] = useState<{ database: string; dataSources: string[] } | null>(null);
  // A github repository's pull request switch and its boards, by row index: Save sends each
  // changed row again whole, its other fields kept, since an added item replaces the held
  // one.
  const [pulls, setPulls] = useState<Record<number, boolean>>({});
  const [boards, setBoards] = useState<Record<number, number[]>>({});
  const repositoryStates = new Map((source.sync?.repositories ?? []).map((r) => [r.repository, r]));
  const repositoryChanges = github
    ? items.flatMap((item, index) => {
        if (removed.includes(index)) return [];
        const on = pulls[index] ?? item.pulls === true;
        const chosen = boards[index] ?? itemBoards(item);
        const pullsMoved = on !== (item.pulls === true);
        const boardsMoved = !sameBoards(chosen, itemBoards(item));
        if (!pullsMoved && !boardsMoved) return [];
        const { pulls: _, boards: __, ...rest } = item;
        const sent: Record<string, unknown> = {
          ...rest,
          ...(on ? { pulls: true } : {}),
          ...(chosen.length ? { boards: [...chosen].sort((a, b) => a - b) } : {}),
        };
        return [{ item: sent, pullsMoved, boardsMoved }];
      })
    : [];
  const repositoriesChanged = repositoryChanges.length > 0;
  // What turning a repository's pull requests off removes, for each one that holds some.
  const pullsOffLines = repositoryChanges.flatMap(({ item, pullsMoved }) => {
    const id = String(item.id ?? "");
    const n = repositoryStates.get(id)?.pull_documents ?? 0;
    return pullsMoved && item.pulls !== true && n > 0 ? [pullsOffLine(id, n)] : [];
  });
  // Its board rules as the server holds them, and as the form has them; null: the source
  // takes no kind options.
  const [storedRules, setStoredRules] = useState(() =>
    github && source.kind_options ? (source.kind_options.board_rules ?? []) : null,
  );
  // A github source's boards as inspect answers them; null until read, when the read
  // failed, which leaves each item's board numbers without titles, and while the source
  // selects no board and has no board rules, for which inspect answers none.
  const [known, setKnown] = useState<BoardsKnown | null>(null);
  const [boardsRead, setBoardsRead] = useState(0);
  const holdsBoards = items.some((item) => itemBoards(item).length > 0) || Boolean(storedRules?.length);
  useAbortableEffect(
    async (signal, live) => {
      if (!github || !permitted) return;
      if (!holdsBoards) {
        setKnown(null);
        return;
      }
      const d = await inspectKnowledgeSource({ org, namespace }, source.name, { signal });
      if (live())
        setKnown({ boards: d?.boards ?? [], proposed: d?.proposed_boards ?? [], capped: d?.proposals_capped ?? 0 });
    },
    [github, permitted, holdsBoards, org, namespace, source.name, boardsRead],
  );
  const [rulesText, setRulesText] = useState((storedRules ?? []).join("\n"));
  const rules = storedRules === null ? [] : boardRulesOf(rulesText);
  const rulesChanged =
    storedRules !== null && (rules.length !== storedRules.length || rules.some((r, i) => r !== storedRules[i]));
  // The board an Approve added, said under the proposed boards.
  const [approved, setApproved] = useState<string | null>(null);
  // A slack source's backfill window as the server holds it, and as the form has it; null:
  // the source answered none.
  const [storedDays, setStoredDays] = useState(slack ? (source.backfill_days ?? null) : null);
  const [daysText, setDaysText] = useState(storedDays === null ? "" : String(storedDays));
  const daysValid = backfillDaysValid(daysText);
  const days = daysValid ? Number(daysText.trim()) : null;
  const daysChanged = storedDays !== null && days !== null && days !== storedDays;
  // A wider window reads further back in every channel: its notice changes.
  const widens = daysChanged && days > storedDays;
  // The options travel in one `kind_options`, each only when changed.
  const options = {
    ...(tagsChanged && tags !== null ? authorTagsBody(tags).kind_options : {}),
    ...(commentsChanged && comments !== null ? { include_comments: comments } : {}),
    ...(rollingDaysChanged ? { rolling_days: rollingDays } : {}),
    ...(rederiveChanged ? { rolling_rederive: rederive } : {}),
    ...(unshareSent !== null ? { unshare_bound_s: unshareSent } : {}),
    ...(archivedChanged && archived !== null ? { archived } : {}),
    ...(rulesChanged ? { board_rules: rules } : {}),
    ...(historyChanged && storedHistory ? { issue_event_fields: orderedFields(storedHistory.kind, history) } : {}),
  };
  const switched = {
    ...(miningChanged && mining !== null ? { mine_decisions: mining } : {}),
    ...(Object.keys(options).length ? { kind_options: options } : {}),
    ...(daysChanged ? { backfill_days: days } : {}),
  };
  const switchedWords = [
    followChanged && (following ? "channels followed by name" : "channels no longer followed by name"),
    proposeChanged && (proposing ? "channels proposed by name" : "channels no longer proposed by name"),
    miningChanged && `decision mining turned ${mining ? "on" : "off"}`,
    daysChanged && `threads read back ${fmtInt(days)} ${days === 1 ? "day" : "days"}`,
    tagsChanged && `author tags turned ${tags}`,
    commentsChanged && `comments turned ${comments ? "on" : "off"}`,
    rollingDaysChanged && `rolling window set to ${fmtInt(rollingDays)} days`,
    rederiveChanged && `re-derivation turned ${rederive ? "on" : "off"}`,
    unshareSent !== null && `unshare bound set to ${hoursMinutes(unshareSent)}`,
    setsChanged && `data sets changed for ${setChanges.length} ${setChanges.length === 1 ? "item" : "items"}`,
    archivedChanged && `archived issues ${archived === "retire" ? "retired" : "kept"}`,
    rulesChanged && (rules.length ? "board rules changed" : "board rules cleared"),
    historyChanged && (history.length ? `history fields set to ${history.join(", ")}` : "issue history turned off"),
    ...repositoryChanges.flatMap(({ item, pullsMoved, boardsMoved }) => {
      const id = String(item.id ?? "");
      const chosen = itemBoards(item);
      return [
        pullsMoved && `pull requests turned ${item.pulls === true ? "on" : "off"} for ${id}`,
        boardsMoved && (chosen.length ? `boards ${chosen.join(", ")} read for ${id}` : `no boards read for ${id}`),
      ];
    }),
  ];
  const [review, setReview] = useState<{ stamp: string; links: KnowledgeSourceParsedLink[]; valid: boolean } | null>(
    null,
  );
  const [error, setError] = useState<string | null>(null);
  // A save an older server answered without a field it sent (that field stays as edited),
  // or a check the server saved.
  const [saveNote, setSaveNote] = useState<string | null>(null);
  // A refused slack check or save, one line per channel or reason.
  const [refusal, setRefusal] = useState<string[] | null>(null);
  // A github save refused for private repositories no attestation covers: the ones it
  // named, for the changes it was refused for, and the changes the person attested.
  const [unattested, setUnattested] = useState<{ stamp: string; names: string[] } | null>(null);
  const [attestedFor, setAttestedFor] = useState<string | null>(null);
  // A slack update's check that answered the notice for the channels it adds, and the
  // changes it was answered for; the statement holds for those changes only.
  const [asked, setAsked] = useState<{ stamp: string; notice: string; names: string[] } | null>(null);
  const [ticked, setTicked] = useState<string | null>(null);
  const [busy, setBusy] = useState<"preview" | "save" | "reload" | "approve" | null>(null);
  const [needsReload, setNeedsReload] = useState(false);
  // A slack source's notice the mining switch rewrote, to post again; Done closes.
  const [changedNotice, setChangedNotice] = useState("");
  // A save that turned mining on while read channels wait for the notice that names it:
  // the answer's step left and how many wait.
  const [miningWait, setMiningWait] = useState<{ hint: string; n: number } | null>(null);
  const links = github ? [] : sourceLinks(linksText);
  const added = github ? githubRepositories(linksText) : [];
  const stamp = JSON.stringify([
    links,
    added,
    removed,
    mining,
    tags,
    comments,
    days,
    followSent,
    proposeSent,
    rollingDays,
    rederive,
    unshare,
    sets,
    archived,
    excludedSourcesText,
    excludedCreatorsText,
    pulls,
    boards,
    rules,
    history,
  ]);
  const rows = slack ? channels.length : items.length;
  const selected = items.filter((_, index) => !slack && removed.includes(index));
  const selectedChannels = channels.filter((_, index) => slack && removed.includes(index));
  const removals = slack ? selectedChannels.length : selected.length;
  const changed =
    links.length > 0 ||
    added.length > 0 ||
    removals > 0 ||
    miningChanged ||
    tagsChanged ||
    commentsChanged ||
    daysChanged ||
    followChanged ||
    proposeChanged ||
    rollingDaysChanged ||
    rederiveChanged ||
    unshareSent !== null ||
    setsChanged ||
    archivedChanged ||
    addedExclusions.length > 0 ||
    repositoriesChanged ||
    rulesChanged ||
    historyChanged;
  // A slack source's added channels and a wider window need the check's notice and the
  // person's statement; a removal, a narrower window or a switch alone needs neither.
  const needsNotice = slack && (links.length > 0 || widens);
  const noticed = needsNotice && asked?.stamp === stamp;
  const attested = noticed && ticked === stamp;
  const reviewed = slack
    ? !needsReload && changed && (!needsNotice || (review?.stamp === stamp && review.valid && attested))
    : !needsReload && review?.stamp === stamp && review.valid;
  // The server decides the source's total, counting a link to an item it holds once; its
  // refusal of a total over the cap keeps the review.
  const problems = github ? repositoryProblems(added) : sourceLinkProblems(source.kind, links);
  // A repository the source holds, named again, would be sent as a new item without its
  // ignore lists, which would replace the stored ones.
  const held = added.filter((name) => items.some((item) => String(item.id ?? "") === name.toLowerCase()));
  if (held.length) problems.push(`Already a repository of this source: ${held.join(", ")}.`);
  const privateAsked = unattested?.stamp === stamp;
  const privateOk = !privateAsked || attestedFor === stamp;
  // The server refuses removing every item: a source with none is retired instead. A slack
  // source's follow and propose items are no rows, and each stays unless its switch is
  // turned off.
  const singles = storedFollow !== null || storedPropose !== null;
  if ((rows > 0 || singles) && removals === rows && links.length === 0 && !added.length && !following && !proposing)
    problems.push("A source keeps at least one item: retire the source to remove them all.");
  if (following) problems.push(...followPatternProblems(includeText, excludeText));
  if (proposing) problems.push(...proposePatternProblems(proposeIncludeText, proposeExcludeText));
  if (storedDays !== null && !daysValid) problems.push(BACKFILL_PROBLEM);
  if (!rollingValid) problems.push(ROLLING_DAYS_PROBLEM);
  if (!unshareValid) problems.push(UNSHARE_BOUND_PROBLEM);
  if (setChanges.some((item) => !(item.include as string[]).length))
    problems.push("Each team or workspace reads at least one data set.");
  if (workspace) problems.push(...notionExclusionProblems(excludedSourcesText, excludedCreatorsText, heldExclusions));
  problems.push(...boardRuleProblems(rules));

  const run = async (save: boolean) => {
    if (
      !current() ||
      !allowed ||
      needsReload ||
      running.current ||
      !changed ||
      problems.length ||
      (save && (!reviewed || !privateOk))
    )
      return;
    running.current = true;
    setBusy(save ? "save" : "preview");
    setError(null);
    setSaveNote(null);
    setRefusal(null);
    setDatabase(null);
    setApproved(null);
    try {
      if (!save) {
        const controller = new AbortController();
        request.current = controller;
        const parsed = links.length
          ? (await parseKnowledgeSourceLinks({ org, namespace }, links, { signal: controller.signal })).links
          : [];
        if (!current()) return;
        const { matches, problems: failures } = validateSourceLinkPreview(parsed, source.kind, links);
        if (slack && matches) failures.push(...heldLinkProblems(parsed, channels));
        setReview(matches ? { stamp, links: parsed, valid: failures.length === 0 } : null);
        if (failures.length) {
          setError(failures.join(" "));
        } else if (matches && needsNotice && (links.length > 0 || !(await windowMoved(controller.signal)))) {
          await checkChannels(controller.signal);
        }
      } else {
        // A channel is removed by its id alone: its `read_from` is the server's.
        const removeItems = [
          ...selected,
          ...selectedChannels.map((c) => ({ type: "channel", id: c.id })),
          ...(followChanged && !following ? [{ type: "follow" }] : []),
          ...(proposeChanged && !proposing ? [{ type: "propose" }] : []),
        ];
        // A changed follow or propose item replaces the stored one.
        const addItems = [
          ...(followChanged && followSent ? [followSent] : []),
          ...(proposeChanged && proposeSent ? [proposeSent] : []),
          ...setChanges,
          ...addedExclusions,
          ...repositoryChanges.map(({ item }) => item),
          ...added.map((full) => {
            const [owner, name] = full.split("/");
            return { type: "repository", owner, name };
          }),
        ];
        const body: KnowledgeSourceUpdateChanges = {
          ...(links.length ? { add_links: links } : {}),
          ...(addItems.length ? { add_items: addItems } : {}),
          ...(removeItems.length ? { remove_items: removeItems } : {}),
          ...switched,
          // The person's statement, for the private repositories the refused save named.
          ...(privateAsked ? { kind_options: { ...options, private_repositories_attested: true } } : {}),
          ...(needsNotice ? { members_notified: true } : {}),
        };
        const sent = Object.keys(body);
        const out = await updateKnowledgeSource({ org, namespace }, source.name, body);
        if (!current()) return;
        const missed = notApplied(out, sent);
        if (missed.length) {
          // An older build served the call without these fields and stored the rest. No
          // success is said: the page reads the source again when the dialog closes.
          const stored = missed.length < sent.length;
          if (stored) takeStored(out, missed);
          setSaveNote(unappliedLine(missed, stored));
          return;
        }
        onUpdated();
        // The notice says whether a language model reads the channels: a switch alone
        // rewrote it after the members were told (added channels showed it before). Mining
        // turned on, links added or not, also answers the read channels left waiting for it.
        const notice = out.notice ?? "";
        const hint = slack ? (out.hint ?? "") : "";
        const waiting = hint ? (out.channels ?? []).filter(miningPending).length : 0;
        const rewrote = slack && !links.length && miningChanged && notice !== (source.notice ?? "");
        if (notice && (rewrote || waiting)) {
          setMiningWait(waiting ? { hint, n: waiting } : null);
          setChangedNotice(notice);
          return;
        }
        onClose();
      }
    } catch (e) {
      if (!current()) return;
      const lines = slack ? slackRefusalLines(e) : null;
      const pasted = workspace ? databaseNotDataSource(e) : null;
      const unattestedNames = github ? unattestedRepositories(e) : null;
      if (pasted) {
        // Nothing was written: the row is replaced by the database's data sources.
        setDatabase(pasted);
      } else if (save && refused(e) && unattestedNames) {
        // Nothing was stored: the person states the audience of the repositories it names.
        setUnattested({ stamp, names: unattestedNames });
        setAttestedFor(null);
      } else if (save && refused(e)) {
        // A refusal wrote nothing: the review stands and the error says what to change.
        const cadence = cadenceRefusal(e);
        if (lines) setRefusal(lines);
        else setError(boardsMaxLine(e) ?? (cadence === null ? humanizeError(e) : cadenceRefusalLine(cadence)));
      } else if (!save && lines) {
        setReview(null);
        setRefusal(lines);
      } else {
        setReview(null);
        if (save) setNeedsReload(true);
        setError(humanizeError(e));
      }
    } finally {
      running.current = false;
      if (mounted.current) setBusy(null);
    }
  };

  /** What an update stored, taken into the form: the items as the answer holds them, and
   *  the stored edits leave it. A field an older server `missed` stays as edited, so Save
   *  sends only those again, while the members' statement leaves with the links it was
   *  given for and the removals with the rows they picked. The channels in `unsent`, which
   *  the call did not name for removal, stay selected where the answer still holds them. */
  const takeStored = (out: KnowledgeSourceUpdateResult, missed: string[], unsent: string[] = []) => {
    const fresh = slackChannelsOf(out);
    setItems(out.items);
    setChannels(fresh);
    setRemoved(fresh.flatMap((c, index) => (unsent.includes(c.id) ? [index] : [])));
    if (!missed.includes(github ? "add_items" : "add_links")) setLinksText("");
    if (!missed.includes("mine_decisions")) setStoredMining(mining);
    if (!missed.includes("kind_options")) {
      setStoredTags(tags);
      setStoredComments(comments);
      if (storedRolling !== null)
        setStoredRolling({ days: rollingDays ?? storedRolling.days, rederive: rederive ?? storedRolling.rederive });
      if (unshareSent !== null) setStoredUnshare(unshareSent);
      setStoredArchived(archived);
      if (storedRules !== null) setStoredRules(rules);
      if (storedHistory !== null && history !== null) setStoredHistory({ ...storedHistory, fields: history });
    }
    if (!missed.includes("backfill_days")) setStoredDays(days ?? storedDays);
    if (!missed.includes("add_items") && !missed.includes("remove_items")) {
      setStoredFollow(storedFollowItem(out.items));
      setStoredPropose(storedPatternItem(out.items, "propose"));
    }
    if (!missed.includes("add_items")) {
      setSets({});
      setExcludedSourcesText("");
      setExcludedCreatorsText("");
      setPulls({});
      setBoards({});
    }
    setReview(null);
  };

  /** Whether the window the server holds moved since the form read it, read again before
   *  a check of a wider window alone: a check that no longer widens the stored window needs
   *  no notice, so the server would save it, undoing the other change. A moved window
   *  becomes the stored one and the form says so, for the person to review the change
   *  again; a source the list no longer holds is left to the check to refuse. */
  const windowMoved = async (signal: AbortSignal) => {
    const result = await listKnowledgeSources({ org, namespace }, { signal });
    if (!current()) return true;
    const held = result.sources.find((entry) => entry.name === source.name)?.backfill_days;
    if (held == null || held === storedDays) return false;
    setStoredDays(held);
    setReview(null);
    setSaveNote(
      `This source now reads back ${fmtInt(held)} ${held === 1 ? "day" : "days"}: another change set it since this dialog opened. Review your change again.`,
    );
    return true;
  };

  /** The update's check of the channels a slack source adds or of a wider window: an update
   *  naming channels to add or widening the window without the statement writes nothing,
   *  and answers the notice once every added channel is readable, with the channels to post
   *  it in. The switches and the window go with the links, so the notice says whether a
   *  language model reads the channels after the save and how far back; removals are left
   *  out, as the notice does not depend on them. A window another change moved between
   *  `windowMoved` and the check may no longer widen: the server saves that check, and the
   *  form says what it saved and keeps the removals, which it did not send. */
  const checkChannels = async (signal: AbortSignal) => {
    const body = { ...(links.length ? { add_links: links } : {}), ...switched };
    let out: KnowledgeSourceUpdateResult;
    try {
      out = await updateKnowledgeSource({ org, namespace }, source.name, body, { signal });
    } catch (e) {
      if (!current()) return;
      if (!noticeAsked(e)) throw e;
      const named = Array.isArray(e.detail.channels) ? e.detail.channels : [];
      setAsked({
        stamp,
        notice: typeof e.detail.notice === "string" ? e.detail.notice : "",
        names: named.map((c) => channelName((c ?? {}) as { id: string; name: string })),
      });
      return;
    }
    if (!current()) return;
    const sent = Object.keys(body);
    const missed = notApplied(out, sent);
    const stored = missed.length < sent.length;
    if (stored) {
      // The check sent no removal: the channels picked stay picked for Save.
      const unsent = selectedChannels.map((c) => c.id);
      takeStored(out, missed, unsent);
      onUpdated();
    }
    const unsaved = removals > 0 ? " The selected channels were not removed: Save removes them." : "";
    setSaveNote(
      (missed.length
        ? unappliedLine(missed, stored)
        : `Saved: ${switchedWords.filter(Boolean).join(" · ")}. The source changed since this dialog opened, so this needed no notice.`) +
        unsaved,
    );
  };

  const reloadItems = async () => {
    if (!current() || running.current) return;
    running.current = true;
    setBusy("reload");
    setError(null);
    const controller = new AbortController();
    request.current = controller;
    try {
      const result = await listKnowledgeSources({ org, namespace }, { signal: controller.signal });
      if (!current()) return;
      const fresh = result.sources.find((entry) => entry.name === source.name);
      if (
        !fresh ||
        fresh.kind !== source.kind ||
        fresh.credential_mode !== source.credential_mode ||
        (fresh.credential_mode === "connected" && (fresh.owned_by_caller !== true || detailsHidden(fresh)))
      ) {
        setError("This source is no longer available to edit. Close this dialog and refresh sources.");
        return;
      }
      setItems(fresh.items ?? []);
      setChannels(slackChannelsOf(fresh));
      setRemoved([]);
      setSets({});
      setPulls({});
      setBoards({});
      const freshRules = github && fresh.kind_options ? (fresh.kind_options.board_rules ?? []) : null;
      setStoredRules(freshRules);
      setRulesText((freshRules ?? []).join("\n"));
      setBoardsRead((n) => n + 1);
      const freshMining = hasMiningSwitch(fresh) ? fresh.mine_decisions === true : null;
      setStoredMining(freshMining);
      setMining(freshMining);
      const freshTags = fresh.kind_options ? authorTagsChoice(fresh.kind_options) : null;
      setStoredTags(freshTags);
      setTags(freshTags);
      const freshComments = commentsChoice(fresh);
      setStoredComments(freshComments);
      setComments(freshComments);
      const freshRolling = rollingChoice(fresh);
      setStoredRolling(freshRolling);
      setRollingText(freshRolling === null ? "" : String(freshRolling.days));
      setRederive(freshRolling?.rederive ?? null);
      const freshUnshare = unshareBoundOf(fresh);
      setStoredUnshare(freshUnshare);
      setUnshareHours(unshareFields(freshUnshare).hours);
      setUnshareMinutes(unshareFields(freshUnshare).minutes);
      const freshArchived = trackerOptions(fresh)?.archived ?? null;
      setStoredArchived(freshArchived);
      setArchived(freshArchived);
      const freshHistory = storedHistoryFields(fresh);
      setStoredHistory(freshHistory);
      setHistory(freshHistory?.fields ?? null);
      const freshDays = slack ? (fresh.backfill_days ?? null) : null;
      setStoredDays(freshDays);
      setDaysText(freshDays === null ? "" : String(freshDays));
      const freshFollow = slack ? storedFollowItem(fresh.items) : null;
      setStoredFollow(freshFollow);
      setFollowing(freshFollow !== null);
      setIncludeText((freshFollow?.include ?? []).join("\n"));
      setExcludeText((freshFollow?.exclude ?? []).join("\n"));
      const freshPropose = slack ? storedPatternItem(fresh.items, "propose") : null;
      setStoredPropose(freshPropose);
      setProposing(freshPropose !== null);
      setProposeIncludeText((freshPropose?.include ?? []).join("\n"));
      setProposeExcludeText((freshPropose?.exclude ?? []).join("\n"));
      setReview(null);
      setNeedsReload(false);
      // The reload button goes with its note; focus moves to the field that comes next.
      requestAnimationFrame(() => linksField.current?.querySelector("textarea")?.focus());
    } catch (e) {
      if (current()) setError(humanizeError(e, { read: true }));
    } finally {
      running.current = false;
      if (mounted.current) setBusy(null);
    }
  };

  /** Approves a proposed board: the first repository item of its owner, in item order, is
   *  sent again whole with the board added, since an added item replaces the held one. It
   *  waits for the form's other changes, which name items by their place in the list. */
  const approve = async (board: KnowledgeSourceProposedBoard) => {
    const index = repositoryOf(items, board.owner);
    if (index < 0 || !current() || !allowed || needsReload || running.current || changed) return;
    const held = items[index];
    running.current = true;
    setBusy("approve");
    setError(null);
    setSaveNote(null);
    setApproved(null);
    try {
      const body = { add_items: [{ ...held, boards: [...itemBoards(held), board.number] }] };
      const out = await updateKnowledgeSource({ org, namespace }, source.name, body);
      if (!current()) return;
      const missed = notApplied(out, Object.keys(body));
      if (missed.length) {
        setSaveNote(unappliedLine(missed, false));
        return;
      }
      setItems(out.items);
      setPulls({});
      setBoards({});
      setBoardsRead((n) => n + 1);
      const added = out.boards_added ?? [];
      setApproved(
        added.length
          ? `Approved ${added.join(", ")}: the next sync reads ${added.length === 1 ? "it" : "them"}.`
          : "That board was already selected.",
      );
      onUpdated();
    } catch (e) {
      if (!current()) return;
      if (!refused(e)) setNeedsReload(true);
      setError(boardsMaxLine(e) ?? humanizeError(e));
    } finally {
      running.current = false;
      if (mounted.current) setBusy(null);
    }
  };

  if (changedNotice)
    return (
      <DialogFrame
        open
        onCloseAutoFocus={onCloseAutoFocus}
        onOpenChange={(open) => {
          if (!open) onClose();
        }}
        title={`Edit items · ${source.name}`}
      >
        {miningWait && (
          <p className="text-sm" role="status">
            {miningWait.hint}{" "}
            {onShowWaiting ? (
              <Link component="button" type="button" size="sm" onClick={onShowWaiting}>
                {miningWaitLine(miningWait.n)}
              </Link>
            ) : (
              `${miningWaitLine(miningWait.n)}.`
            )}
          </p>
        )}
        <NoticeChanged notice={changedNotice} names={okChannelNames(source.channels)} onDone={onClose} />
      </DialogFrame>
    );
  return (
    <DialogFrame
      open
      onCloseAutoFocus={onCloseAutoFocus}
      onOpenChange={(open) => {
        if (!open && busy !== "save") onClose();
      }}
      title={`Edit items · ${source.name}`}
      description={
        slack
          ? mining === null
            ? "Add channel links, remove selected channels, follow or propose channels by name, or change how far back this source reads."
            : "Add channel links, remove selected channels, follow or propose channels by name, change how far back this source reads, or turn decision mining on or off."
          : github
            ? mining === null
              ? "Add repositories, remove selected ones, turn a repository's pull requests on or off, or choose the boards it reads."
              : "Add repositories, remove selected ones, turn a repository's pull requests on or off, choose the boards it reads, or turn decision mining on or off for this source."
            : mining === null
              ? "Add content links or remove selected items from this source."
              : "Add content links, remove selected items, or turn decision mining on or off for this source."
      }
      footer={
        <>
          <CancelButton disabled={busy === "save"} />
          <Button
            type="secondary"
            htmlType="button"
            loading={busy === "preview"}
            disabled={
              busy !== null || needsReload || !allowed || !changed || problems.length > 0 || (slack && !needsNotice)
            }
            onClick={() => void run(false)}
          >
            Review changes
          </Button>
          <Button
            type="primary"
            htmlType="button"
            loading={busy === "save"}
            disabled={busy !== null || !allowed || !reviewed || !privateOk || problems.length > 0}
            onClick={() => void run(true)}
          >
            Save changes
          </Button>
        </>
      }
    >
      <p className="text-xs text-text-muted">
        These changes apply to the source's current items without replacing its other selections, account or access
        mode. Removing an item stops future imports from it. Documents held by another item or source remain.
      </p>
      {expired ? (
        <ErrorNote>Your session ended: sign in again to review or save these changes. They stay here.</ErrorNote>
      ) : (
        !permitted && (
          <ErrorNote>You no longer have access to edit this source. Close it and refresh sources.</ErrorNote>
        )
      )}
      {needsReload && (
        <>
          <ErrorNote>
            Save could not be confirmed. Reload current items before trying again, then select removals and review any
            links you still want to add.
          </ErrorNote>
          <Button
            type="secondary"
            htmlType="button"
            loading={busy === "reload"}
            disabled={busy !== null || !allowed}
            onClick={() => void reloadItems()}
          >
            Reload current items
          </Button>
        </>
      )}
      <fieldset disabled={busy !== null || !allowed || needsReload} className="space-y-4" aria-label="Item changes">
        <fieldset className="space-y-2">
          <legend className="text-sm font-medium">
            {slack ? "Select channels to remove" : "Select items to remove"}
          </legend>
          {slack && channels.length ? (
            channels.map((c, index) => (
              <Checkbox
                key={c.id}
                label={`${channelLabel(c)}${c.status === "ok" ? "" : `: ${CHANNEL_SHORT[c.status] ?? c.status}`}`}
                checked={removed.includes(index)}
                onCheckedChange={() =>
                  setRemoved((values) =>
                    values.includes(index) ? values.filter((value) => value !== index) : [...values, index],
                  )
                }
              />
            ))
          ) : !slack && items.length ? (
            items.map((item, index) => (
              <div key={JSON.stringify(item)} className="space-y-1">
                <Checkbox
                  label={isTrackerItem(item) ? trackerItemText(item, source.teams) : sourceItemText(item)}
                  checked={removed.includes(index)}
                  onCheckedChange={() =>
                    setRemoved((values) =>
                      values.includes(index) ? values.filter((value) => value !== index) : [...values, index],
                    )
                  }
                />
                {github && !removed.includes(index) && (
                  <PullsSwitch
                    id={String(item.id ?? "")}
                    index={index}
                    on={pulls[index] ?? item.pulls === true}
                    stored={item.pulls === true}
                    state={repositoryStates.get(String(item.id ?? ""))}
                    onSwitch={(on) => setPulls((held) => ({ ...held, [index]: on }))}
                  />
                )}
                {github && item.type === "repository" && !removed.includes(index) && (
                  <BoardsField
                    repository={String(item.id ?? "")}
                    owner={String(item.owner ?? "")}
                    stored={itemBoards(item)}
                    chosen={boards[index] ?? itemBoards(item)}
                    known={known}
                    onChange={(chosen) => setBoards((held) => ({ ...held, [index]: chosen }))}
                  />
                )}
                {tracker && isTrackerItem(item) && !removed.includes(index) && (
                  <fieldset
                    aria-label={`Data sets of ${trackerItemText(item, source.teams)}`}
                    className="ml-6 flex flex-wrap gap-3"
                  >
                    {LINEAR_DATA_SETS.filter((o) => restricted || o.value !== "customer_requests").map((o) => (
                      <Checkbox
                        key={o.value}
                        label={o.label}
                        checked={(sets[index] ?? trackerItemSets(item)).includes(o.value)}
                        onCheckedChange={() =>
                          setSets((held) => ({
                            ...held,
                            [index]: toggleLinearInclude(held[index] ?? trackerItemSets(item), o.value),
                          }))
                        }
                      />
                    ))}
                  </fieldset>
                )}
              </div>
            ))
          ) : (
            <p className="text-xs text-text-muted">Current items are not available. You can still add links.</p>
          )}
        </fieldset>
        <div ref={linksField}>
          <TextAreaField
            id="source-added-links"
            label={
              slack
                ? "Channel links to add, one per line"
                : github
                  ? "Repositories to add (owner/name or repository links, one per line)"
                  : "Content links to add (one per line)"
            }
            rows={4}
            value={linksText}
            onChange={setLinksText}
            autoFocus
          />
        </div>
        {storedRules !== null && <BoardRulesField value={rulesText} onChange={setRulesText} />}
        {github && known && (storedRules?.length || known.proposed.length || known.capped) ? (
          <ProposedBoards
            proposed={known.proposed}
            capped={known.capped}
            items={items}
            blocked={changed ? "Save or undo the changes above before approving a board." : ""}
            onApprove={(board) => void approve(board)}
          />
        ) : null}
        {approved && (
          <p role="status" className="text-sm">
            {approved}
          </p>
        )}
        {workspace && (
          <NotionExclusionFields
            idPrefix="source"
            dataSources={excludedSourcesText}
            creators={excludedCreatorsText}
            onDataSources={setExcludedSourcesText}
            onCreators={setExcludedCreatorsText}
            held={heldExclusions}
          />
        )}
        {slack && (
          <div className="space-y-2">
            <div>
              <Switch
                label={FOLLOW_CHANNELS_LABEL}
                checked={following}
                onCheckedChange={(on) => setFollowing(on === true)}
                aria-describedby="source-follow-note"
              />
              <p id="source-follow-note" className="mt-1 text-xs text-text-muted">
                {FOLLOW_NOTHING_READ}
              </p>
            </div>
            {following && (
              <FollowPatterns
                idPrefix="source"
                include={includeText}
                exclude={excludeText}
                onInclude={setIncludeText}
                onExclude={setExcludeText}
              />
            )}
            {proposable && (
              <ProposeSwitch
                idPrefix="source"
                on={proposing}
                include={proposeIncludeText}
                exclude={proposeExcludeText}
                onSwitch={setProposing}
                onInclude={setProposeIncludeText}
                onExclude={setProposeExcludeText}
              />
            )}
          </div>
        )}
        {storedDays !== null && (
          <div>
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span>Read threads started up to</span>
              <div className="w-24">
                <NumberField
                  value={daysText}
                  onChange={(v: string) => setDaysText(v)}
                  min={0}
                  max={MAX_BACKFILL_DAYS}
                  aria-label="Days of earlier threads to read, 0 to 3,650"
                  aria-describedby="source-backfill-help"
                />
              </div>
              <span>days before each channel was added</span>
            </div>
            <p id="source-backfill-help" className="mt-1 text-xs text-text-muted">
              A wider window needs the notice posted again and is read over the next passes; a narrower one removes
              nothing already read.
            </p>
          </div>
        )}
        {mining !== null && (
          <div>
            <Switch
              label={MINE_DECISIONS_LABEL}
              checked={mining}
              onCheckedChange={(on) => setMining(on === true)}
              aria-describedby="source-mining-help"
            />
            <p id="source-mining-help" className="mt-1 text-xs text-text-muted">
              {MINE_DECISIONS_HELP}
            </p>
          </div>
        )}
        {tags !== null && storedTags !== null && (
          <SourceAuthorTags
            value={tags}
            onChange={setTags}
            stored={storedTags}
            id="source-author-tags"
            kind={source.kind}
          />
        )}
        {archived !== null && <LinearArchived value={archived} onChange={setArchived} />}
        {storedHistory && history !== null && (
          <IssueHistoryFields
            id="source-history-fields"
            kind={storedHistory.kind}
            value={history}
            onChange={setHistory}
          />
        )}
        {lifecycle && <LinearPrivateTeamsFixed access={lifecycle.privateTeams} />}
        {mining === null &&
          source.credential_mode === "shared" &&
          source.access === "namespace" &&
          isRolling(source) && (
            <div>
              <Switch label={MINE_DECISIONS_LABEL} checked={false} disabled aria-describedby="source-mining-help" />
              <p id="source-mining-help" className="mt-1 text-xs text-text-muted">
                {ROLLING_NOT_MINED}
              </p>
            </div>
          )}
        {comments !== null && <SourceComments checked={comments} onChange={setComments} id="source-comments" />}
        {storedRolling !== null && (
          <div>
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span>{ROLLING_DAYS_LABEL}</span>
              <div className="w-24">
                <NumberField
                  value={rollingText}
                  onChange={(v: string) => setRollingText(v)}
                  min={ROLLING_DAYS_MIN}
                  max={ROLLING_DAYS_MAX}
                  aria-label={ROLLING_DAYS_LABEL}
                  aria-describedby="source-rolling-help"
                />
              </div>
            </div>
            <p id="source-rolling-help" className="mt-1 text-xs text-text-muted">
              {ROLLING_DAYS_HELP}
            </p>
          </div>
        )}
        {rederive !== null && (
          <div>
            <Switch
              label={ROLLING_REDERIVE_LABEL}
              checked={rederive}
              onCheckedChange={(on) => setRederive(on === true)}
              aria-describedby="source-rederive-help"
            />
            <p id="source-rederive-help" className="mt-1 text-xs text-text-muted">
              {ROLLING_REDERIVE_HELP}
            </p>
          </div>
        )}
        {storedUnshare !== null && (
          <div>
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span>{UNSHARE_BOUND_LABEL}</span>
              <div className="w-20">
                <NumberField
                  value={unshareHours}
                  onChange={(v: string) => setUnshareHours(v)}
                  min={0}
                  max={UNSHARE_BOUND_MAX_HOURS}
                  aria-label={`${UNSHARE_BOUND_LABEL} (hours)`}
                  aria-describedby="source-unshare-help"
                />
              </div>
              <span>h</span>
              <div className="w-20">
                <NumberField
                  value={unshareMinutes}
                  onChange={(v: string) => setUnshareMinutes(v)}
                  min={0}
                  max={59}
                  aria-label={`${UNSHARE_BOUND_LABEL} (minutes)`}
                  aria-describedby="source-unshare-help"
                />
              </div>
              <span>min</span>
            </div>
            <p id="source-unshare-help" className="mt-1 text-xs text-text-muted">
              {UNSHARE_BOUND_HELP}
            </p>
          </div>
        )}
      </fieldset>
      {problems.length > 0 && <ErrorNote>{problems.join(" ")}</ErrorNote>}
      {review?.stamp === stamp && (
        <>
          {review.links.length > 0 && <SourceLinkPreview links={review.links} expectedKind={source.kind} />}
          {reviewed && (
            <p role="status" className="text-sm">
              {[
                links.length > 0 && `${links.length} ${links.length === 1 ? "link" : "links"} to add`,
                addedExclusions.length > 0 &&
                  `${addedExclusions.length} ${addedExclusions.length === 1 ? "exclusion" : "exclusions"} to add`,
                added.length > 0 && `${added.length} ${added.length === 1 ? "repository" : "repositories"} to add`,
                removals > 0 &&
                  `${removals} ${slack ? (removals === 1 ? "channel" : "channels") : removals === 1 ? "item" : "items"} to remove`,
                ...switchedWords,
              ]
                .filter(Boolean)
                .join(" · ")}
              .{links.length > 0 && " Link format reviewed."}
              {pullsOffLines.map((line) => ` ${line}`).join("")} These changes have not been saved.
            </p>
          )}
        </>
      )}
      {noticed && asked && (
        <SlackAttestation
          notice={asked.notice}
          names={asked.names}
          days={days ?? storedDays ?? 0}
          checked={attested}
          onChange={(v) => setTicked(v ? stamp : null)}
          disabled={busy !== null}
        />
      )}
      {privateAsked && unattested && (
        <Checkbox
          label={privateRepositoriesLabel(unattested.names)}
          checked={attestedFor === stamp}
          disabled={busy !== null}
          onCheckedChange={(v) => setAttestedFor(v === true ? stamp : null)}
        />
      )}
      {refusal && <SlackRefusal lines={refusal} />}
      {database && (
        <DatabaseRefusal
          refusal={database}
          onReplace={() => {
            setExcludedSourcesText(replaceDatabaseRow(excludedSourcesText, database.database, database.dataSources));
            setDatabase(null);
          }}
        />
      )}
      {saveNote && <Alert role="status" state="warning" text={saveNote} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** A github repository's pull request switch: under it, what turning it off removes, or how
 *  the reading of the pull requests the server holds on stands. */
function PullsSwitch({
  id,
  index,
  on,
  stored,
  state,
  onSwitch,
}: {
  id: string;
  index: number;
  on: boolean;
  stored: boolean;
  state: KnowledgeSourceRepositoryState | undefined;
  onSwitch: (on: boolean) => void;
}) {
  const n = state?.pull_documents ?? 0;
  const note = stored && !on ? (n > 0 ? pullsOffLine(id, n) : "") : stored && on ? pullsStatusLine(state) : "";
  const noteId = `source-pulls-${index}`;
  return (
    <div className="ml-6">
      <Switch
        label={`${PULLS_LABEL} of ${id}`}
        checked={on}
        onCheckedChange={(v) => onSwitch(v === true)}
        aria-describedby={note ? noteId : undefined}
      />
      {note && (
        <p id={noteId} className="mt-1 text-xs text-text-muted">
          {note}
        </p>
      )}
    </div>
  );
}
