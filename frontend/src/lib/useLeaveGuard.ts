import { useEffect, useRef } from "react";
import { setSavedNamespace } from "../api";
import { useStore } from "./state";

/** While `dirty`, a page that holds unsent work is asked about before it is left: `ask`
 *  answers true to leave and lose the work, false to stay. It covers the four ways out:
 *
 *  - a reload or a closed tab: the browser's own prompt (`beforeunload`);
 *  - a navigation (the sidebar, a link, the header search) and a namespace switch: the
 *    store's `navigate` and `setIdentity` wait for the answer. They are wrapped here, for
 *    as long as the page is dirty, so the shell every page boots with carries no guard;
 *  - Back and Forward: the address has moved by the time a page hears of it, so the move
 *    is kept from every other listener until the answer. Leaving hands it on; staying
 *    puts the page's address back as a new entry. */
export function useLeaveGuard(dirty: boolean, ask: () => Promise<boolean>): void {
  const asking = useRef(ask);
  asking.current = ask;
  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);

    const { navigate, setIdentity } = useStore.getState();
    useStore.setState({
      navigate: (view, opts) => void asking.current().then((leave) => leave && navigate(view, opts)),
      setIdentity: (next) => {
        const now = useStore.getState().identity;
        if (!now || !next || (now.org === next.org && now.namespace === next.namespace)) return setIdentity(next);
        void asking.current().then((leave) => {
          if (leave) setIdentity(next);
          // The picker has saved its pick as the namespace to open next: staying saves
          // this one again.
          else setSavedNamespace(now.namespace);
        });
      },
    });

    const here = { address: window.location.pathname + window.location.search, state: window.history.state };
    let handingOn = false;
    const onMove = (e: PopStateEvent) => {
      // An entry over this page (the assistant's phone sheet) closing is not a way out.
      if (handingOn || window.location.pathname + window.location.search === here.address) return;
      e.stopImmediatePropagation();
      const state: unknown = e.state;
      void asking.current().then((leave) => {
        if (!leave) return window.history.pushState(here.state, "", here.address);
        handingOn = true;
        window.dispatchEvent(new PopStateEvent("popstate", { state }));
        handingOn = false;
      });
    };
    // Capturing: before the shell's listener and the page's own, which were added first.
    window.addEventListener("popstate", onMove, true);

    return () => {
      window.removeEventListener("beforeunload", warn);
      window.removeEventListener("popstate", onMove, true);
      useStore.setState({ navigate, setIdentity });
    };
  }, [dirty]);
}
