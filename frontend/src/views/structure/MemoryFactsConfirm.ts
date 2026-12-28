import { isOrgScope, type OntologyEntry, scopeWords, setInherited } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { toastError } from "../../components/Toast";
import { docsText } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { isOpAbsent } from "../../lib/opAbsent";
import { confirmReach } from "./ReachConfirm";

/**
 * Whether the person confirms Use for memory facts on the seed relation `e`, asked with
 * what a dry run says the change does (its consequence): the spellings it starts reading
 * as the relation, and in a namespace how many stored facts each holds. At the org scope
 * the lines that say where the change reaches follow it, as every org-scope write asks
 * (`confirmReach`). A dry run refuses as the change would, so a refusal, a term changed
 * since the list was read and a server without the op throw, for the caller to say as it
 * says the change's own failure; any other failure is said here, and nothing is changed.
 * At the org scope `checking` is told when the dry run starts and ends, for the opener to
 * say "Checking reach…" meanwhile.
 */
export async function memoryFactsConfirmed(
  scope: { org: string; namespace: string },
  e: OntologyEntry,
  checking: (on: boolean) => void = () => {},
): Promise<boolean> {
  const words = { name: e.name, namespace: scopeWords(scope) };
  const org = isOrgScope(scope);
  let check;
  if (org) checking(true);
  try {
    check = await setInherited(scope, e, "use_for_memory_facts", { dryRun: true });
  } catch (err) {
    if (isOpAbsent(err) || (err instanceof ApiError && (err.status === 409 || err.status === 422))) throw err;
    toastError(docsText("ui.structure.memory_facts_check_failed", words), err);
    return false;
  } finally {
    if (org) checking(false);
  }
  // The consequence names each spelling the change starts reading, and from which end.
  if (org) return confirmReach(e.name, check, "use_for_memory_facts", words.namespace);
  return confirmAction({
    title: docsText("ui.structure.memory_facts_title", words),
    message: check.consequence,
    confirmLabel: docsText("ui.structure.inherited.use_for_memory_facts"),
  });
}
