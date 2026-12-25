import { useEffect, useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Popover } from "@clickhouse/click-ui/Popover";
import { getNamespace, type NamespaceInfo } from "../../api";
import { AnswerSetChecklist } from "../../components/AnswerSetChecklist";
import { CHIP_OUTLINE_CLASS } from "../../components/ui/Chip";
import { PopoverTrigger } from "../../components/ui/Menu";
import { Tip } from "../../components/ui/Tooltip";
import { chipLabel, chosenFor, pickerGroups, preselected } from "../../lib/answerSet";
import {
  ANSWER_SET_HOME_ONLY,
  ANSWER_SET_LABEL,
  ANSWER_SET_LOADING,
  ANSWER_SET_READ_FAILED,
  ANSWER_SET_USE_DEFAULT,
} from "../../lib/answerSetWords";
import { collectionTitleOf } from "../../lib/collectionPlaces";
import { sharedMine } from "../../lib/sharedReads";
import { useStore } from "../../lib/state";
import { setChosen, useChat } from "./chatStore";
import { forgetChosen, readChosen, saveChosen } from "./conversations";
import { useScopedRead } from "./useScopedRead";

/**
 * Ask AI's "Reads:" chip, first in the composer's chip row, and its popover: the namespaces
 * an answer reads besides `home`. It lists only what the asker reads (the store's
 * `namespace.list_mine` rows) and starts from the home's default set within that
 * (`namespace.get`, which serves a reader only the members it reads), bounded by the
 * server's limit. A change is remembered per person and home in this browser, and "Use
 * default" forgets it. Until both reads answer, or after one failed or found no home, nothing
 * is chosen: an ask then sends no set, and the server reads the home's default set. Against
 * a server a release behind, which reads the home alone, the popover offers the home alone.
 */
export function NamespacePicker({ home }: { home: string }) {
  const org = useStore((s) => s.identity?.org ?? "");
  const mine = useStore((s) => s.myNamespaces);
  const settled = useStore((s) => s.membershipSettled);
  const owner = useChat((s) => s.owner);
  const homeOnlyServer = useChat((s) => s.homeOnly);
  const { data, error, busy, run } = useScopedRead<{ info: NamespaceInfo | null }>(JSON.stringify([org, home]));
  // list_mine read again here after the boot's read failed.
  const [listing, setListing] = useState(false);
  // The choice remembered for this owner and home: null for none, so the default applies.
  const key = JSON.stringify([owner, home]);
  const [memo, setMemo] = useState(() => ({ key, names: owner ? readChosen(owner, home) : null }));
  let remembered = memo.names;
  if (memo.key !== key) {
    remembered = owner ? readChosen(owner, home) : null;
    setMemo({ key, names: remembered });
  }

  // The home's settings once the list is in: the preselection needs both whole.
  const listed = mine !== null;
  useEffect(() => {
    if (listed) run(async (signal) => ({ info: await getNamespace({ org, namespace: home }, { signal }) }));
  }, [listed, run, org, home]);

  const info = data?.info ?? null;
  // A home namespace.get does not find has no default set to start from either.
  const unfound = data !== null && info === null;
  const failed = (mine === null && settled && !listing) || ((error !== null || unfound) && !busy);
  const loaded = !failed && mine !== null && info !== null;
  // A server a release behind returns no default set, and reads the home alone.
  const homeOnly = homeOnlyServer || (loaded && !("assistant_default_namespaces" in info));
  const groups = useMemo(() => pickerGroups(mine ?? [], home), [mine, home]);
  const limit = info?.assistant_max_namespaces ?? 0;
  let chosen: string[] | null = null;
  if (loaded && !homeOnly) {
    const names = new Set(groups.flatMap((g) => g.names));
    chosen = chosenFor(remembered, preselected(info?.assistant_default_namespaces ?? null, names), names, limit);
  }

  // What an ask on this home sends, whenever it changes.
  const sent = chosen && JSON.stringify(chosen);
  useEffect(() => setChosen(home, sent === null ? null : (JSON.parse(sent) as string[])), [home, sent]);

  const change = (name: string, on: boolean) => {
    if (!chosen) return;
    const next = on ? [...chosen, name] : chosen.filter((n) => n !== name);
    if (owner) saveChosen(owner, home, next);
    setMemo({ key, names: next });
  };
  const useDefault = () => {
    if (owner) forgetChosen(owner, home);
    setMemo({ key, names: null });
  };
  const retry = () => {
    if (mine !== null) {
      run(async (signal) => ({ info: await getNamespace({ org, namespace: home }, { signal }) }));
      return;
    }
    // Once the list is in, the effect above reads the home's settings.
    setListing(true);
    sharedMine(org)
      .then((rows) => useStore.getState().setMyNamespaces(rows))
      .catch(() => {
        // Still unread: the failure line stays, with Try again.
      })
      .finally(() => setListing(false));
  };

  const homeRow = <Checkbox label={`${collectionTitleOf(home, null, mine)} (this namespace)`} checked disabled />;
  return (
    <Popover>
      <Tip content={ANSWER_SET_LABEL}>
        <PopoverTrigger>
          <button type="button" className={CHIP_OUTLINE_CLASS}>
            <span className="truncate">{chipLabel(home, homeOnly ? [] : chosen, mine)}</span>
          </button>
        </PopoverTrigger>
      </Tip>
      <Popover.Content align="start" aria-label={ANSWER_SET_LABEL} className="w-[min(360px,90vw)] space-y-3">
        {homeOnly ? (
          <>
            {homeRow}
            <p className="m-0 text-xs text-text-muted">{ANSWER_SET_HOME_ONLY}</p>
          </>
        ) : failed ? (
          <>
            <p className="m-0 text-xs text-text-muted">{ANSWER_SET_READ_FAILED}</p>
            <Button type="secondary" htmlType="button" onClick={retry}>
              Try again
            </Button>
          </>
        ) : chosen === null ? (
          <p className="m-0 text-xs text-text-muted">{ANSWER_SET_LOADING}</p>
        ) : (
          <>
            <AnswerSetChecklist
              groups={groups}
              mine={mine}
              chosen={chosen}
              limit={limit}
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
