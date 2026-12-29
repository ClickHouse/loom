import { lazy, Suspense, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { inspectKnowledgeSource, listKnowledgeSources, updateKnowledgeSource } from "../api/knowledgeSources";
import type { LegalHold } from "../api/legalHolds";
import {
  EXCLUDE,
  excludeConfirm,
  excludeLabel,
  exclusionRefusal,
  hasExclusionList,
  isRolling,
  LET_BACK_IN,
  letInConfirm,
  letInLabel,
  SIGN_IN_TO_EXCLUDE,
  takesUnfurl,
  waitingChannels,
  type ExtractorListing,
  type KnowledgeSourceChannel,
  type KnowledgeSource,
  type KnowledgeSourceDetail,
  type PlaceNoun,
  type SourceCaller,
  type WorkerKind,
} from "../lib/knowledgeSources";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { sendExclusion, type ExclusionAction } from "../lib/sourceExclusion";
import { useStore } from "../lib/state";
import { confirmAction } from "../components/ConfirmDialog";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert, Loading, SectionHeading, Unavailable } from "../components/ui";
import { Access } from "./sourceDetail/Access";
import { Content } from "./sourceDetail/Content";
import { Contract } from "./sourceDetail/Contract";
import { Coverage } from "./sourceDetail/Coverage";
import { Jobs } from "./sourceDetail/Jobs";
import { Overview } from "./sourceDetail/Overview";
import { SECTION_ORDER, SECTION_TITLE, sectionShown, type SourceSection } from "./sourceDetail/sections";
import { detailView, type RowAction } from "./sourceDetail/view";
import { MINING_GROUP_ID } from "./sourceDetail/WaitingChannels";

const ReadAgainDialog = lazy(() => import("./ReadAgainDialog").then((m) => ({ default: m.ReadAgainDialog })));
const SourcePrivacyDialog = lazy(() =>
  import("./SourcePrivacyDialog").then((m) => ({ default: m.SourcePrivacyDialog })),
);
const SourceCardDialog = lazy(() => import("./SourceCardDialog").then((m) => ({ default: m.SourceCardDialog })));
const UnfurlLinksDialog = lazy(() => import("./UnfurlLinksDialog").then((m) => ({ default: m.UnfurlLinksDialog })));
const EditSourceItemsDialog = lazy(() =>
  import("./EditSourceItemsDialog").then((m) => ({ default: m.EditSourceItemsDialog })),
);
const SyncNowDialog = lazy(() => import("./KnowledgeSourceDialog").then((m) => ({ default: m.SyncNowDialog })));

/** Edit items as the row menu opens it: the source as the list answered it, which the
 *  edit diffs against, and whether the caller manages it. */
type EditTarget = { source: KnowledgeSource; canManage: boolean };

/** What the source's row menu offers this caller, which the details offer too, over
 *  themselves: Edit items and Sync now. A caller the menu offers neither is given neither. */
export interface SourceRowActions {
  edit: (RowAction & EditTarget) | null;
  sync: (RowAction & { worker: WorkerKind | null }) | null;
  /** An edit closed: the list reads its rows again before Edit items opens once more. */
  onEditClosed: () => void;
  /** An edit was saved. */
  onUpdated: () => void;
  /** A sync was requested: the list reads the source's row again. */
  onSynced: () => void;
}

/** A button's key among the dialog's exclusion buttons: what it does and to which address. */
function buttonKey(action: ExclusionAction, uri: string): string {
  return `${action}:${uri}`;
}

/** One of the details' fixed sections, under its heading `id`, which a control of the
 *  section hands the focus to when the part that held it leaves. */
function DetailSection({ id, section, children }: { id: string; section: SourceSection; children: ReactNode }) {
  return (
    <section aria-labelledby={id} className="space-y-2">
      <SectionHeading label={SECTION_TITLE[section]} level={3} id={id} focusable />
      {children}
    </section>
  );
}

/** One document source as knowledge.source.inspect answers it, in fixed sections by role.
 *  Every reader of its place sees Overview (its settings, last sync and the documents it
 *  wrote) and Coverage (how much of it Loom has read); the place's administrator also sees
 *  Contract, Access (who reads its copies, its retention, and what it excludes), Content
 *  (its decision mining, and the files a required regression suite holds, with the cases
 *  of their text) and Jobs (the backfill a profile change started, which it cancels and
 *  resumes, and a chat source's history imports, which it stops and undoes).
 *  Access also shows to a caller who may change an assigned source's exclusion list (the
 *  subject that assigned it, a platform administrator). A section a caller does not see is
 *  not drawn. A source assigned to a worker subject shows who syncs it, what it reads and
 *  where its copies are stored. Where the source keeps an exclusion list, the
 *  administrator excludes a listed document, and whoever may change the list lets an
 *  excluded one back in: each change is confirmed, sent once, and moves the row in place
 *  without a second read. A read of the details in flight when the server takes a change
 *  shown in place (an exclusion, a channel removed or read again, the recheck age, the
 *  disclosure choice, a backfill cancelled or resumed) answers what was stored before it:
 *  its answer is dropped and the details are read again. A change of the channels reads
 *  the list for them, and an answer to a read that a later such change overtook is
 *  dropped too. */
export function SourceDetailsDialog({
  org,
  namespace,
  name,
  noun,
  caller,
  holdFacts,
  onChanged,
  onShowDocuments,
  onClose,
  focusChannels = false,
  siblings = [],
  listed,
  actions,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The page's list answer for the source's reference extractors; absent where the page
   *  holds none, and Content reads it. */
  listed?: ExtractorListing;
  /** The names of the place's other sources, offered as the source's replacements. */
  siblings?: readonly string[];
  /** Opened from a row's "Read a channel again…": the Channels heading takes the focus. */
  focusChannels?: boolean;
  /** What the copy calls the place the source lives on. */
  noun: PlaceNoun;
  /** Who looks at the source: decides which sections show and which exclusion buttons
   *  carry a reason. */
  caller: SourceCaller;
  /** The list's read of the namespace's holds, for the badge's tooltip. */
  holdFacts?: ReadonlyMap<string, LegalHold>;
  /** The server took a change of the source: its exclusion list, its channels, its
   *  retention, its recording links, its card, a data set's mode, its deletion action, a
   *  qualification report, an approved revision, its link profile or its backfill. */
  onChanged: () => void;
  /** Lists an assigned source's documents where the dialog was opened; absent where no
   *  list of them is on the page. */
  onShowDocuments?: (source: string) => void;
  /** The row menu's Edit items and Sync now; absent where the page offers no row menu. */
  actions?: SourceRowActions;
  onClose: () => void;
}) {
  const [detail, setDetail] = useState<KnowledgeSourceDetail | null>(null);
  // How many changes the server took are shown in place: a read of the details that
  // started under an earlier count answers what was stored before the last of them.
  const inPlaceChanges = useRef(0);
  // How many reads of the details have answered: Access gives a disclosure choice saved
  // there up to a later one.
  const [reads, setReads] = useState(0);
  // A change's failure, shown until the dialog closes.
  const [error, setError] = useState<unknown>(null);
  // The last read of the details failed: the next read that succeeds clears it, so a poll
  // that failed once leaves no alert behind.
  const [readError, setReadError] = useState<unknown>(null);
  // Bumped when a section or a dialog of the details changed the source, a history import
  // is followed, or a read's answer was dropped: the details, and the Overview's card with
  // its tier, are read again.
  const [nonce, setNonce] = useState(0);
  const [privacyOpen, setPrivacyOpen] = useState(false);
  const [cardOpen, setCardOpen] = useState(false);
  const [unfurlOpen, setUnfurlOpen] = useState(false);
  // Edit items and Sync now hold what the row menu offered when pressed, so a list read
  // while their dialog is open neither remounts it nor closes it.
  const [editing, setEditing] = useState<EditTarget | null>(null);
  const [syncing, setSyncing] = useState<{ worker: WorkerKind | null } | null>(null);
  const edit = actions?.edit;
  const sync = actions?.sync;
  // Open the rule: Privacy and retention… opens at that rule's Remove…; Open the setting
  // at a Slack source's opt-out reaction.
  const [privacyAt, setPrivacyAt] = useState<{ rule: string } | { setting: "optout_reaction" } | undefined>(undefined);
  useAbortableEffect(
    (signal, live) => {
      const before = inPlaceChanges.current;
      inspectKnowledgeSource({ org, namespace }, name, { signal })
        .then((d) => {
          if (!live()) return;
          if (inPlaceChanges.current !== before) {
            // Its answer would undo a change shown in place: the details are read again.
            setNonce((n) => n + 1);
            return;
          }
          setDetail(d);
          setReads((n) => n + 1);
          setReadError(null);
        })
        .catch((e) => live() && setReadError(e));
    },
    [org, namespace, name, nonce],
  );
  /** Shows a change the server took in place, with no read of the details. */
  const showInPlace = (change: (d: KnowledgeSourceDetail) => KnowledgeSourceDetail) => {
    inPlaceChanges.current += 1;
    setDetail((d) => (d ? change(d) : d));
  };
  const expired = useStore((s) => s.sessionExpired);
  // The exclusion button whose call is in flight; every other one waits for it.
  const [pending, setPending] = useState<string | null>(null);
  // Whether the server took a change of the list since the details opened.
  const [written, setWritten] = useState(false);
  // Where the focus goes once the lists are drawn again after a change: an exclusion
  // button by its key, or the Excluded heading for null.
  const [focusTo, setFocusTo] = useState<{ key: string | null } | null>(null);
  const buttons = useRef(new Map<string, HTMLButtonElement>());
  const excludedId = useId();
  useEffect(() => {
    if (!focusTo) return;
    const button = focusTo.key ? buttons.current.get(focusTo.key) : undefined;
    (button ?? document.getElementById(excludedId))?.focus();
  }, [focusTo, excludedId]);
  // Each section's heading is `${sectionsId}-${section}`.
  const sectionsId = useId();
  // A Slack source's channels: the one Read again opened for, the one whose removal is
  // in flight, and where the focus goes once the reloaded list renders (a channel's row,
  // else the Channels heading).
  const [readAgain, setReadAgain] = useState<KnowledgeSourceChannel | null>(null);
  const [removing, setRemoving] = useState<string | null>(null);
  const [channelFocus, setChannelFocus] = useState<{ row: string | null } | null>(focusChannels ? { row: null } : null);
  // The mining switch's answer named the channels waiting for the mining notice: each ask
  // starts the waiting list on their page again, and their group takes the focus.
  const [waitingAtMining, setWaitingAtMining] = useState(0);
  const showWaiting = () => {
    setWaitingAtMining((n) => n + 1);
    setChannelFocus({ row: MINING_GROUP_ID });
  };
  const channelsId = useId();
  const channelRows = useRef(new Map<string, HTMLLIElement>());
  const channelRow = (id: string, el: HTMLLIElement | null) => {
    if (el) channelRows.current.set(id, el);
    else channelRows.current.delete(id);
  };
  useEffect(() => {
    if (!channelFocus || !detail) return;
    const row = channelFocus.row ? channelRows.current.get(channelFocus.row) : undefined;
    const group = channelFocus.row === MINING_GROUP_ID ? document.getElementById(MINING_GROUP_ID) : null;
    const target = row ?? group ?? document.getElementById(channelsId);
    if (!target) return;
    target.focus();
    setChannelFocus(null);
  }, [channelFocus, channelsId, detail]);
  // How many list reads a change of the channels started: the last one answers every
  // change before it.
  const channelReads = useRef(0);
  // The channels as the list answers them now: one list call, in place. The list leaves out
  // the channels waiting for their notice, which neither change touches: the details keep
  // theirs. It holds the read ones waiting for the mining notice.
  const reloadChannels = async (focus: string | null) => {
    channelReads.current += 1;
    const read = channelReads.current;
    // The server took the change: the page hears of it whatever this read answers.
    onChanged();
    try {
      const listed = await listKnowledgeSources({ org, namespace });
      // It started before a later change of the channels, whose own read shows both: its
      // answer would undo that change.
      if (read !== channelReads.current) return;
      const fresh = listed.sources.find((src) => src.name === name);
      if (fresh) {
        const answered = fresh.channels ?? [];
        const ids = new Set(answered.map((c) => c.id));
        showInPlace((d) => ({
          ...d,
          channels: [...answered, ...waitingChannels(d).filter((c) => !ids.has(c.id))],
          items: fresh.items ?? d.items,
        }));
      }
    } catch (e) {
      // The later read draws the channels: this one's failure says nothing of them.
      if (read !== channelReads.current) return;
      setError(e);
      return;
    }
    setChannelFocus({ row: focus });
  };
  const removeChannel = async (c: KnowledgeSourceChannel) => {
    if (removing) return;
    setRemoving(c.id);
    try {
      await updateKnowledgeSource({ org, namespace }, name, { remove_items: [{ type: "channel", id: c.id }] });
    } catch (e) {
      setRemoving(null);
      setError(e);
      return;
    }
    await reloadChannels(null);
    setRemoving(null);
  };
  // "Show its documents" closed the dialog: the page that lists them takes the focus.
  const toLibrary = useRef(false);
  // Who reads the source and what the server shows this caller of it.
  const view = detail ? detailView(detail, noun) : null;
  // A mirrored source and a source worker's registration keep no exclusion list, and an
  // older server answers none: no exclusion control is drawn for any of them.
  const exclusions = detail && hasExclusionList(detail) ? detail.exclusions : undefined;
  // Whether this caller may change the exclusion list, and why its buttons send nothing;
  // null when they do. The subject that assigned a source and a platform admin change an
  // assigned source's list without administering the place.
  const refusal = detail ? exclusionRefusal(detail, caller, noun) : null;
  const changesExclusions = !!exclusions && refusal === null;
  const reason = detail ? (refusal ?? (expired ? SIGN_IN_TO_EXCLUDE : null)) : null;
  const openPrivacy = (at: typeof privacyAt) => {
    setPrivacyAt(at);
    setPrivacyOpen(true);
  };

  const change = async (action: ExclusionAction, uri: string, title: string) => {
    if (!detail || pending) return;
    const asked = action === "exclude" ? excludeConfirm(name, title) : letInConfirm(name, title);
    if (!(await confirmAction(asked))) return;
    setPending(buttonKey(action, uri));
    const done = await sendExclusion({ org, namespace }, name, { source_uri: uri, title }, action);
    setPending(null);
    if (!done) return;
    setWritten(true);
    // The lists are changed in place, as the server changed them: the dialog reads
    // nothing again. The focus goes to the row that followed, else to the heading.
    const rows = action === "exclude" ? detail.documents : (detail.exclusions ?? []);
    const next = rows[rows.findIndex((row) => row.source_uri === uri) + 1];
    showInPlace((d) => {
      const listed = d.exclusions ?? [];
      if (action === "let-in") return { ...d, exclusions: listed.filter((e) => e.source_uri !== uri) };
      const doc = d.documents.find((x) => x.source_uri === uri);
      // The server keeps an entry it already holds for the address.
      const entry = { source_uri: uri, document_id: doc?.document_id || uri, title: doc?.title ?? "" };
      return {
        ...d,
        documents: d.documents.filter((x) => x.source_uri !== uri),
        exclusions: listed.some((e) => e.source_uri === uri) ? listed : [...listed, entry],
      };
    });
    setFocusTo({ key: next ? buttonKey(action, next.source_uri) : null });
    onChanged();
  };
  const changeButton = (action: ExclusionAction, uri: string, title: string) => {
    const key = buttonKey(action, uri);
    return (
      <Unavailable reason={reason}>
        <BusyButton
          ref={(el) => {
            if (el) buttons.current.set(key, el);
            else buttons.current.delete(key);
          }}
          type="secondary"
          htmlType="button"
          className="shrink-0"
          aria-label={action === "exclude" ? excludeLabel(title) : letInLabel(title)}
          busy={pending === key}
          disabled={pending !== null && pending !== key}
          onClick={() => void change(action, uri, title)}
        >
          {action === "exclude" ? EXCLUDE : LET_BACK_IN}
        </BusyButton>
      </Unavailable>
    );
  };

  const failure = error || readError;
  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={name}
      className="w-full max-w-[640px]"
      onCloseAutoFocus={(event) => {
        if (!toLibrary.current) return;
        event.preventDefault();
        onShowDocuments?.(name);
      }}
    >
      {!!failure && <Alert role="alert" state="danger" text={humanizeError(failure, { read: true })} />}
      {!failure && detail === null && <Loading label="Loading the source" />}
      {detail && view && (
        <div className="space-y-6">
          {SECTION_ORDER.filter((section) => sectionShown(section, caller, changesExclusions)).map((section) => (
            <DetailSection key={section} id={`${sectionsId}-${section}`} section={section}>
              {section === "overview" && (
                <Overview
                  org={org}
                  namespace={namespace}
                  detail={detail}
                  view={view}
                  version={nonce}
                  excludeButton={
                    exclusions && caller.admin ? (uri, title) => changeButton("exclude", uri, title) : undefined
                  }
                  onEditCard={caller.admin ? () => setCardOpen(true) : undefined}
                  syncNow={sync ? { ...sync, onPress: () => setSyncing({ worker: sync.worker }) } : undefined}
                  onEditUnfurl={caller.admin && takesUnfurl(detail) ? () => setUnfurlOpen(true) : undefined}
                  onShowDocuments={
                    onShowDocuments
                      ? () => {
                          toLibrary.current = true;
                          onClose();
                        }
                      : undefined
                  }
                />
              )}
              {section === "coverage" && (
                <Coverage
                  org={org}
                  namespace={namespace}
                  detail={detail}
                  caller={caller}
                  hidden={view.hidden}
                  waitingAtMining={waitingAtMining}
                  onWaitingChanged={() => {
                    setNonce((n) => n + 1);
                    onChanged();
                  }}
                  channels={{
                    busy: removing,
                    expired,
                    headingId: channelsId,
                    rowRef: channelRow,
                    onReadAgain: setReadAgain,
                    onRemove: (c) => void removeChannel(c),
                  }}
                />
              )}
              {section === "contract" && (
                <Contract
                  org={org}
                  namespace={namespace}
                  name={name}
                  detail={detail}
                  rolling={isRolling(detail)}
                  headingId={`${sectionsId}-contract`}
                  onChanged={() => {
                    setNonce((n) => n + 1);
                    onChanged();
                  }}
                  onReread={() => setNonce((n) => n + 1)}
                />
              )}
              {section === "access" && (
                <Access
                  org={org}
                  namespace={namespace}
                  caller={caller}
                  detail={detail}
                  readNumber={reads}
                  exclusions={exclusions}
                  rule={view.rule}
                  holdFacts={holdFacts}
                  written={written}
                  excludedId={excludedId}
                  letInButton={(uri, title) => changeButton("let-in", uri, title)}
                  onEditPrivacy={() => openPrivacy(undefined)}
                  onOpenRule={(rule) => openPrivacy({ rule })}
                  onOpenOptout={() => openPrivacy({ setting: "optout_reaction" })}
                  onRecheckSaved={(recheck_after_s) => {
                    showInPlace((d) =>
                      d.access_rule ? { ...d, access_rule: { ...d.access_rule, recheck_after_s } } : d,
                    );
                    onChanged();
                  }}
                  onTierSaved={() => {
                    // Read again: the check and a held source's sync state follow the tier.
                    setNonce((n) => n + 1);
                    onChanged();
                  }}
                  // Shown in place too: a read that started before the save answers the
                  // choice stored before it, whichever of the two answers first.
                  onDisclosureSaved={(disclosure) => showInPlace((d) => ({ ...d, disclosure }))}
                  onRenewed={() => {
                    // Read again: the rule names the renewed count and time.
                    setNonce((n) => n + 1);
                    onChanged();
                  }}
                  onAudienceSaved={() => {
                    // Read again: the stored enrolments replace the draft.
                    setNonce((n) => n + 1);
                    onChanged();
                  }}
                />
              )}
              {section === "content" && (
                <Content
                  org={org}
                  namespace={namespace}
                  detail={detail}
                  listed={listed}
                  onChanged={onChanged}
                  onMiningChanged={() => {
                    setNonce((n) => n + 1);
                    onChanged();
                  }}
                  onShowWaiting={showWaiting}
                  editItems={
                    edit
                      ? { ...edit, onPress: () => setEditing({ source: edit.source, canManage: edit.canManage }) }
                      : undefined
                  }
                />
              )}
              {section === "jobs" && (
                <Jobs
                  place={{ org, namespace }}
                  detail={detail}
                  reload={() => setNonce((n) => n + 1)}
                  onChanged={onChanged}
                  onDerivation={(derivation) => {
                    showInPlace((d) => ({ ...d, derivation }));
                    onChanged();
                  }}
                />
              )}
            </DetailSection>
          ))}
        </div>
      )}
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Close
        </Button>
      </ModalFooter>
      {privacyOpen && detail && (
        <Suspense fallback={null}>
          <SourcePrivacyDialog
            org={org}
            namespace={namespace}
            source={detail}
            layer="confirm"
            openAt={privacyAt}
            onChanged={() => {
              setNonce((n) => n + 1);
              onChanged();
            }}
            onClose={() => setPrivacyOpen(false)}
          />
        </Suspense>
      )}
      {cardOpen && (
        <Suspense fallback={null}>
          <SourceCardDialog
            org={org}
            namespace={namespace}
            name={name}
            siblings={siblings}
            layer="confirm"
            onSaved={() => {
              setNonce((n) => n + 1);
              onChanged();
            }}
            onClose={() => setCardOpen(false)}
          />
        </Suspense>
      )}
      {unfurlOpen && detail && (
        <Suspense fallback={null}>
          <UnfurlLinksDialog
            org={org}
            namespace={namespace}
            name={name}
            stored={detail.unfurl?.stored ?? null}
            limits={detail.unfurl?.limits ?? null}
            layer="confirm"
            onSaved={() => {
              setNonce((n) => n + 1);
              onChanged();
            }}
            onClose={() => setUnfurlOpen(false)}
          />
        </Suspense>
      )}
      {editing && (
        <Suspense fallback={null}>
          <EditSourceItemsDialog
            org={org}
            namespace={namespace}
            source={editing.source}
            canManage={editing.canManage}
            layer="confirm"
            onUpdated={() => actions?.onUpdated()}
            onClose={() => {
              setEditing(null);
              setNonce((n) => n + 1);
              actions?.onEditClosed();
            }}
          />
        </Suspense>
      )}
      {syncing && (
        <Suspense fallback={null}>
          <SyncNowDialog
            open
            org={org}
            namespace={namespace}
            name={name}
            worker={syncing.worker}
            layer="confirm"
            onOpenChange={(v) => !v && setSyncing(null)}
            onRequested={() => {
              setNonce((n) => n + 1);
              actions?.onSynced();
            }}
          />
        </Suspense>
      )}
      {readAgain && detail && (
        <Suspense fallback={null}>
          <ReadAgainDialog
            org={org}
            namespace={namespace}
            source={name}
            channel={readAgain}
            backfillDays={detail.backfill_days ?? 0}
            onDone={() => void reloadChannels(readAgain.id)}
            onClose={() => setReadAgain(null)}
          />
        </Suspense>
      )}
    </Modal>
  );
}
