import { useEffect, useRef } from "react";
import { countNewAgents, type Identity, type WhoAmI } from "../api";
import { LABELLED_KIND, readReviewWork } from "../api/reviewWork";
import { readReviewCounts } from "../lib/reviewCounts";
import { useStore, type AdminBadges } from "../lib/state";
import { useAfterPaint, writeSession } from "../lib/afterPaint";
import { pollWhileVisible } from "../lib/hooks";
import { sharedBudgetStatus, sharedHealth, sharedUpstreamProbe } from "../lib/sharedReads";
import type { NamespaceRoleRead } from "../lib/namespaceRole";
import { canCall } from "../lib/canCall";
import { policiesChecked } from "./Sidebar";

// The new-clients count on Usage, the Review queue's count and the upstream edges probe,
// read every fifth minute tick
const AGENTS_EVERY_N_TICKS = 5;

interface Props {
  initialDecisions: number;
  identity: Identity | null;
  pollsBadges: boolean;
  roleHere: NamespaceRoleRead["role"];
  whoami: WhoAmI | null;
  badgeKey: string;
  wholeNamespace: boolean;
  memoryHere: boolean;
}

export function SidebarPoll({
  initialDecisions,
  identity,
  pollsBadges,
  roleHere,
  whoami,
  badgeKey,
  wholeNamespace,
  memoryHere,
}: Props) {
  const decisions = useStore((s) => s.reviewDecisions);
  const decisionsCounted = useRef(initialDecisions);
  // A new namespace starts on the tick that reads all counts.
  const agentsTick = useRef(0);
  useEffect(() => {
    agentsTick.current = 0;
  }, [badgeKey, wholeNamespace]);
  useAfterPaint(() => {
    if (!identity || !pollsBadges) return;
    let cancelled = false;
    const fetch_ = async () => {
      const tasks: Promise<unknown>[] = [];
      const next: AdminBadges = { overCap: false, newAgents: 0 };
      // What the badges show now, which a count not read on this tick keeps.
      const before = useStore.getState().adminBadges;
      const onFifth = agentsTick.current % AGENTS_EVERY_N_TICKS === 0;
      let counted = false;
      // The first read after a decision counts again, where a minute's poll takes what is held.
      const fresh = decisionsCounted.current !== decisions;
      // The Review queue's count: one worklist answer that counts every kind, kept in the
      // store, where the page's tabs read it too. It costs a read of each kind, so it is asked on the fifth
      // tick, and at once after a decision made in the Review queue. A role that settles no
      // kind (a viewer) counts none and asks nothing: a writer settles the fewest kinds, such
      // as its own session memories (`memory.proposal_decide`). A token narrowed below the
      // namespace is refused the worklist and shows no count.
      const settlesAny = canCall("memory.proposal_decide", roleHere);
      const fifth = fresh || onFifth;
      if (memoryHere && wholeNamespace && settlesAny && fifth) {
        tasks.push(
          readReviewCounts(identity).then(() => {
            counted = true;
          }),
        );
      }
      // The labelled outputs waiting for the caller's review, for a caller whose whoami says
      // it reviews some: one count of their kind, on the same ticks. A server a release
      // behind does not know the kind, and a failed read counts nothing: the badge leaves
      // them out.
      if (whoami?.declassifies) {
        if (wholeNamespace && fifth)
          tasks.push(
            readReviewWork(identity, {}, [LABELLED_KIND]).then((w) => {
              next.labelled = w.counts[LABELLED_KIND]?.n;
            }),
          );
        else next.labelled = before?.labelled;
      }
      // The open publication requests naming the caller: those Labelled outputs last listed,
      // else whoami's count, read at sign-in. Neither costs a request of its own.
      next.publicationRequests = useStore.getState().requestsListed ?? whoami?.publication_requests ?? 0;
      // The reads below are an admin's, as its drawer is, of the memory plane: a viewer's
      // token reaches them too, and a viewer has no entry that would show their answers.
      const drawer = roleHere === "admin" && memoryHere;
      if (drawer && canCall("cost.budget_status", roleHere)) {
        tasks.push(
          sharedBudgetStatus(identity).then((s) => {
            next.overCap = !!s.over_cap;
          }),
        );
      }
      // The deployment's policy mode, which lists Policies in the drawer, read apart from
      // the badges, which do not wait on it. The shared answer is kept a minute, which the
      // poll outlives, so it costs one /v1/health a minute per visible admin tab. It runs
      // only where this poll does, on a memory namespace: a code or tracker namespace keeps
      // the sign-in read until a reload. No answer keeps the mode as it was.
      if (drawer) {
        void sharedHealth()
          .then((h) => {
            if (h && !cancelled) useStore.setState({ policiesOn: policiesChecked(h) });
          })
          .catch(() => {
            /* keep */
          });
      }
      // The new-clients count is a number that changes a few times a day. It asks the server
      // for the count (one aggregate, no rows) and only every fifth tick — five minutes —
      // where every other badge keeps the minute. 16,528 row listings in seven days for
      // it.
      if (drawer && wholeNamespace && canCall("agents.connected", roleHere) && onFifth) {
        tasks.push(
          // namespace in the body: a scoped token is refused without one
          countNewAgents(identity).then((count) => {
            next.newAgents = count;
          }),
        );
      } else {
        next.newAgents = before?.newAgents ?? 0;
      }
      // Whether the namespace holds a watched edge (`knownUpstreamEdges`), which spares the
      // counts of what rests on a memory where it holds none, on the agents badge's ticks.
      if (memoryHere && wholeNamespace && canCall("memory.health", roleHere) && onFifth) {
        tasks.push(sharedUpstreamProbe(identity));
      }
      agentsTick.current += 1;
      // One answer once every read settles: a failed read hides its badge.
      await Promise.allSettled(tasks);
      if (cancelled) return;
      // Counted once a count is read: a read cut off by a re-run or refused leaves the next one fresh.
      if (counted) decisionsCounted.current = decisions;
      // The Review queue's part is the store's latest answer, drawn above.
      const held = useStore.getState().adminBadges;
      const shown = { ...next, review: held?.review, conflicts: held?.conflicts };
      useStore.setState({ adminBadges: shown });
      if (wholeNamespace) writeSession(badgeKey, shown);
    };
    void fetch_();
    const stop = pollWhileVisible(() => void fetch_(), 60_000);
    return () => {
      cancelled = true;
      stop();
    };
  }, [identity, pollsBadges, roleHere, whoami, badgeKey, decisions, wholeNamespace, memoryHere]);
  return null;
}
