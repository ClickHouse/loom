import { isOrgScope, type OntologyEntry, scopeWords, setInherited } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { docsText } from "../../lib/docsText";
import { refusedAsTheChange } from "../../lib/ontologyRefusals";
import { reachConfirmed, toastDryRunFailed } from "./ReachConfirm";

/**
 * Whether the person confirms Use for memory facts on the seed relation `e`, asked with
 * what a dry run says the change does (its consequence): the spellings it starts reading
 * as the relation, and in a namespace how many stored facts each holds. At the org scope
 * the lines that say where the change reaches follow it, as every org-scope write asks
 * (`reachConfirmed`, which says "Checking reach…" through `checking` and throws a dry run
 * that failed short of a refusal as `ReachUnread`). A dry run refuses as the change would,
 * so a refusal, a term changed since the list was read, an upgrade not yet on every server
 * and a server without the op throw, for the caller to say as it says the change's own
 * failure; in a namespace any other failure is said here, as a read, and nothing is changed.
 */
export async function memoryFactsConfirmed(
  scope: { org: string; namespace: string },
  e: OntologyEntry,
  checking: (on: boolean) => void = () => {},
): Promise<boolean> {
  const dryRun = () => setInherited(scope, e, "use_for_memory_facts", { dryRun: true });
  if (isOrgScope(scope)) return reachConfirmed(scope, e.name, "use_for_memory_facts", dryRun, checking);
  const words = { name: e.name, namespace: scopeWords(scope) };
  let check;
  try {
    check = await dryRun();
  } catch (err) {
    if (refusedAsTheChange(err)) throw err;
    toastDryRunFailed(docsText("ui.structure.memory_facts_check_failed", words), err);
    return false;
  }
  return confirmAction({
    title: docsText("ui.structure.memory_facts_title", words),
    // The consequence names each spelling the change starts reading, and from which end.
    message: check.consequence,
    confirmLabel: docsText("ui.structure.inherited.use_for_memory_facts"),
  });
}
