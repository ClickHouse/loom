import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Popover } from "@clickhouse/click-ui/Popover";
import { getNamespace, type MineRows, type NamespaceInfo } from "../../api";
import { AnswerSetChecklist } from "../../components/AnswerSetChecklist";
import { CHIP_OUTLINE_CLASS } from "../../components/ui/Chip";
import { PopoverTrigger } from "../../components/ui/Menu";
import { Tip } from "../../components/ui/Tooltip";
import { chipLabel, chosenFor, pickerGroups, preselected, readNames, titlesOf } from "../../lib/answerSet";
import {
  ANSWER_SET_HOME,
  ANSWER_SET_HOME_ONLY,
  ANSWER_SET_LABEL,
  ANSWER_SET_LOADING,
  ANSWER_SET_READ_FAILED,
  ANSWER_SET_TOO_MANY,
  ANSWER_SET_USE_DEFAULT,
  homeKind,
} from "../../lib/answerSetWords";
import { useDock } from "../../lib/assistantDock";
import { type EveryCollection, sharedEveryCollection } from "../../lib/collectionPlaces";
import { COLLECTIONS_LISTED } from "../../lib/collections";
import { onSettingsSaved } from "../../lib/settingsSaved";
import { recoverMemberships } from "../../lib/recoverMemberships";
import { useStore } from "../../lib/state";
import { sendsChosen, setChosen, useChat } from "./chatStore";
import { forgetChosen, readChosen, saveChosen } from "./conversations";
import { useScopedRead } from "./useScopedRead";

/** How long a read of the home's settings and the collections stands when the panel opens
 *  again: as long as the shared read of the collections. */
const FRESH_MS = 30_000;

/**
 * Ask AI's "Reads:" chip, first in the composer's chip row, and its popover: the namespaces
 * an answer reads besides `home`. It lists only what the asker reads (the store's
 * `namespace.list_mine` rows and the collections `collection.list` serves, which hold those
 * reached through a parent, a group or everyone) and starts from the home's default set
 * within that (`namespace.get`, which serves a reader only the members it reads; a home it
 * does not find has none), bounded by the server's limit; the collections and the home's
 * settings are read again as the panel opens, unless read in the last 30 s, and after a
 * save of the home's settings here. A change is remembered per person and home in this
 * browser, and "Use default" forgets it. Until every read answers, after a first read
 * failed, or for a person who reads more collections than the list holds, nothing is
 * chosen: an ask then sends no set, and the server reads the home's default set. A later
 * read that fails keeps the last one, and the choice made on it.
 * Against a server a release behind, which reads the home alone, the popover offers the home
 * alone.
 */
export function AnswerSetPicker({ home }: { home: string }) {
  const org = useStore((s) => s.identity?.org ?? "");
  const rows: MineRows | null = useStore((s) => s.myNamespaces);
  const mine = rows?.listUnread ? null : rows;
  const settled = useStore((s) => s.membershipSettled);
  const owner = useChat((s) => s.owner);
  const homeOnlyServer = useChat((s) => s.homeOnly);
  const sending = useChat((s) => s.chosen);
  const { data, error, busy, run } = useScopedRead<{ info: NamespaceInfo | null; collections: EveryCollection }>(
    JSON.stringify([org, home]),
  );
  // list_mine read again here after the boot's read failed.
  const [listing, setListing] = useState(false);
  // The choice remembered for this owner and home: null for none, so the default applies.
  const key = JSON.stringify([owner, home]);
  const [rememberedFor, setRememberedFor] = useState(() => ({ key, names: owner ? readChosen(owner, home) : null }));
  let remembered = rememberedFor.names;
  if (rememberedFor.key !== key) {
    remembered = owner ? readChosen(owner, home) : null;
    setRememberedFor({ key, names: remembered });
  }

  // The home's settings and the collections once the list is in, since the preselection
  // needs all of them whole; then again each time the panel opens (its body stays mounted
  // once it first opened) `FRESH_MS` or more after the last read, and each time this tab
  // saves the settings, so the next ask follows a default set, limit or share changed
  // meanwhile. The collections come from a shared read: when `namespace.get` fails, their
  // pages still land for the next asker.
  const readAt = useRef(0);
  const readSettings = useCallback(
    () =>
      run(async (signal) => {
        const [info, collections] = await Promise.all([
          getNamespace({ org, namespace: home }, { signal }),
          sharedEveryCollection(org),
        ]);
        readAt.current = Date.now();
        return { info, collections };
      }),
    [run, org, home],
  );
  const listIn = mine !== null;
  useEffect(() => {
    if (!listIn) return;
    readSettings();
    const offOpen = useDock.subscribe((s, prev) => {
      if (s.open && !prev.open && Date.now() - readAt.current >= FRESH_MS) readSettings();
    });
    const offSaved = onSettingsSaved((savedOrg, namespace) => {
      if (savedOrg === org && namespace === home) readSettings();
    });
    return () => {
      offOpen();
      offSaved();
    };
  }, [listIn, readSettings, org, home]);

  // A home namespace.get does not find (`info` null) has no settings, so no default set.
  const info = data?.info ?? null;
  // Only a read before any answered fails the picker: a later one keeps the last read.
  const failed = (mine === null && settled && !listing) || (error !== null && !busy && data === null);
  const loaded = !failed && mine !== null && data !== null;
  // More collections than the list holds: a set picked from part of them could leave out a
  // default member past the list.
  const tooMany = data?.collections.truncated === true;
  // A server a release behind returns no default set, and reads the home alone.
  const homeOnly = homeOnlyServer || (loaded && info !== null && !("assistant_default_namespaces" in info));
  const names = useMemo(() => readNames(mine ?? [], data?.collections.rows ?? []), [mine, data]);
  const titles = useMemo(() => titlesOf(names), [names]);
  const { groups, listed } = useMemo(() => pickerGroups(names, home), [names, home]);
  const limit = info?.assistant_max_namespaces ?? 0;
  const chosen = useMemo(() => {
    if (!loaded || homeOnly || tooMany) return null;
    return chosenFor(remembered, preselected(info?.assistant_default_namespaces ?? null, listed), listed, limit);
  }, [loaded, homeOnly, tooMany, listed, remembered, info, limit]);

  // What an ask on this home sends: set whenever it changes, and again when a reset of the
  // chat dropped it (another tab's Delete all, a new owner whose choice reads the same).
  useEffect(() => {
    if (!sendsChosen(sending, home, chosen)) setChosen(home, chosen);
  }, [sending, home, chosen]);

  const change = (name: string, on: boolean) => {
    if (!chosen) return;
    const next = on ? [...chosen, name] : chosen.filter((n) => n !== name);
    if (owner) saveChosen(owner, home, next);
    setRememberedFor({ key, names: next });
  };
  const useDefault = () => {
    if (owner) forgetChosen(owner, home);
    setRememberedFor({ key, names: null });
  };
  const retry = () => {
    if (listIn) {
      readSettings();
      return;
    }
    // Once the list is in, the effect above reads the home's settings.
    setListing(true);
    recoverMemberships(org)
      .catch(() => {
        // Still unread: the failure line stays, with Try again.
      })
      .finally(() => setListing(false));
  };

  const kind = homeKind(home);
  const homeRow = <Checkbox label={ANSWER_SET_HOME(titles.get(home) ?? home, kind)} checked disabled />;
  return (
    <Popover>
      <Tip content={ANSWER_SET_LABEL}>
        <PopoverTrigger>
          <button type="button" className={CHIP_OUTLINE_CLASS}>
            <span className="truncate">{chipLabel(home, homeOnly ? [] : chosen, titles)}</span>
          </button>
        </PopoverTrigger>
      </Tip>
      <Popover.Content align="start" aria-label={ANSWER_SET_LABEL} className="w-[min(360px,90vw)] space-y-3">
        {homeOnly ? (
          <>
            {homeRow}
            <p className="m-0 text-xs text-text-muted">{ANSWER_SET_HOME_ONLY(kind)}</p>
          </>
        ) : failed ? (
          <>
            <p className="m-0 text-xs text-text-muted">{ANSWER_SET_READ_FAILED}</p>
            <Button type="secondary" htmlType="button" onClick={retry}>
              Try again
            </Button>
          </>
        ) : tooMany ? (
          <p className="m-0 text-xs text-text-muted">{ANSWER_SET_TOO_MANY(COLLECTIONS_LISTED)}</p>
        ) : chosen === null ? (
          <p className="m-0 text-xs text-text-muted">{ANSWER_SET_LOADING}</p>
        ) : (
          <>
            <AnswerSetChecklist
              groups={groups}
              titles={titles}
              chosen={chosen}
              limit={limit}
              kind={kind}
              onChange={change}
              before={homeRow}
            />
            <Button type="secondary" htmlType="button" disabled={remembered === null} onClick={useDefault}>
              {ANSWER_SET_USE_DEFAULT}
            </Button>
          </>
        )}
      </Popover.Content>
    </Popover>
  );
}
