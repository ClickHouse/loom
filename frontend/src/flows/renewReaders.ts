// A grant that adds readers to a source read by every reader of its collection, past the
// reader count its acknowledgement names, is refused 409 `acknowledgement_stale`: the new
// count exists only with the grant, so a person renews the acknowledgement in the grant's
// own confirm. `renewReaders` runs the call, and on that refusal its dry run, shows the
// sources with their stored and new counts, and on the person's confirm runs it again with
// the dry run's hash.
import type { RenewalAnswer, RenewOpts, GrantRenewalPreview } from "../api/grants";
import { confirmAction } from "../components/ConfirmDialog";
import { ApiError } from "../lib/errors";

/** The confirm button: a person's add, another principal's grant, or a request's approval. */
export type RenewVerb = "Renew and add" | "Renew and grant" | "Renew and approve";

/** The sources the confirm's message lists, at most; the rest are counted. */
export const RENEWALS_SHOWN = 10;

/** Whether `e` is a refusal with `reason`, as the server's 409 names it. */
export function refusedFor(e: unknown, reason: "acknowledgement_stale" | "preview_changed"): boolean {
  return e instanceof ApiError && e.status === 409 && e.detail.reason === reason;
}

/** The confirm's title, by how many sources the renewal names; `truncated` when the
 *  server listed only the first `n` of more. */
export function renewTitle(n: number, truncated = false): string {
  if (truncated) return `Renew the acknowledgement of ${n} or more sources?`;
  return `Renew the acknowledgement of ${n} ${n === 1 ? "source" : "sources"}?`;
}

/** The confirm's message: why, then at most `RENEWALS_SHOWN` sources with both counts. */
export function renewalMessage(r: GrantRenewalPreview): string {
  const shown = r.renewals
    .slice(0, RENEWALS_SHOWN)
    .map((s) => `${s.namespace}/${s.name}: ${s.reader_count} → ${s.reader_count_after} readers`)
    .join("; ");
  const rest = r.renewals.length - RENEWALS_SHOWN;
  const more = r.renewals_truncated ? " and more" : rest > 0 ? ` and ${rest} more` : "";
  return (
    "This grant adds readers to sources that copy per-item content to the whole collection. " +
    `Renewing records you as acknowledging the new reader counts: ${shown}${more}`
  );
}

/**
 * Runs `call`; on a 409 `acknowledgement_stale`, runs its dry run and asks the person to
 * renew, then runs it with the dry run's hash. A confirm refused `preview_changed` runs the
 * dry run once more and asks again with the new counts; a second refusal is thrown. Null
 * when the person cancels.
 */
export async function renewReaders<T extends RenewalAnswer>(
  call: (opts: RenewOpts) => Promise<T>,
  verb: RenewVerb,
): Promise<T | null> {
  try {
    return await call({});
  } catch (e) {
    if (!refusedFor(e, "acknowledgement_stale")) throw e;
  }
  for (let attempt = 0; ; attempt++) {
    const preview = await call({ dryRun: true });
    const renewal = preview.renewal;
    // Another renewal landed since the refusal: the grant needs none now.
    if (!renewal?.renewals.length) return await call({});
    const ok = await confirmAction({
      title: renewTitle(renewal.renewals.length, renewal.renewals_truncated),
      message: renewalMessage(renewal),
      confirmLabel: verb,
    });
    if (!ok) return null;
    try {
      return await call({ previewSha256: renewal.preview_sha256 });
    } catch (e) {
      if (attempt > 0 || !refusedFor(e, "preview_changed")) throw e;
    }
  }
}
