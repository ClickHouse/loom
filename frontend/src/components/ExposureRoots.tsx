import { fmtInt } from "../lib/format";
import type { SourceExposure } from "../lib/knowledgeSources";

// The roots an acknowledgement names; the rest are counted.
const ROOTS_SHOWN = 10;

/** The roots an acknowledgement names, the largest first as the server orders them, and
 *  how many more top-level ones it counts: those past ROOTS_SHOWN and those the server
 *  left out. */
export function shownRoots(exposure: SourceExposure | null): { shown: SourceExposure["roots"]; more: number } {
  const roots = exposure?.roots ?? [];
  const shown = roots.slice(0, ROOTS_SHOWN);
  return { shown, more: (exposure?.more_roots ?? 0) + roots.length - shown.length };
}

/** Said of a page store, which reports no space that fewer people open than its
 *  integration, so the acknowledgement never names one. */
export const NARROWER_NOT_REPORTED =
  "This page store does not report which spaces are narrower than the integration's reach, so none is flagged.";

const pages = (n: number) => `${fmtInt(n)} ${n === 1 ? "page" : "pages"}`;

/** What a shared page store source exposes, as its acknowledgement shows it: each
 *  top-level page or data source with the pages under it, the largest first as the server
 *  orders them, the pages the check placed under none, and that the store flags no
 *  narrower space. */
export function ExposureRoots({ exposure }: { exposure: SourceExposure }) {
  const { shown, more } = shownRoots(exposure);
  return (
    <div className="space-y-2">
      {shown.length > 0 && (
        <div className="rounded-lg border border-border overflow-x-auto">
          <table className="native-table text-sm">
            <caption className="sr-only">What the integration exposes</caption>
            <thead>
              <tr>
                <th scope="col">Top-level page or data source</th>
                <th scope="col">Pages</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((r) => (
                <tr key={r.id}>
                  <td className="break-words">{r.title || r.id}</td>
                  <td>{typeof r.items === "number" ? fmtInt(r.items) : "Not counted"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {more > 0 && <p className="m-0 text-xs text-text-muted">and {fmtInt(more)} more at the top level</p>}
      {exposure.other > 0 && (
        <p className="m-0 text-xs text-text-muted">{pages(exposure.other)} under no top-level page the check reached</p>
      )}
      {exposure.narrower === "not_reported" && <p>{NARROWER_NOT_REPORTED}</p>}
    </div>
  );
}

const threads = (n: number) => `${fmtInt(n)} ${n === 1 ? "thread" : "threads"}`;

/** What a mail source exposes, as its acknowledgement shows it: each mailbox with the
 *  people its worker last listed as reading it and the threads the source holds from it,
 *  the largest first as the server orders them, and the threads that name none of them. */
export function MailboxRoots({ exposure }: { exposure: SourceExposure }) {
  const { shown, more } = shownRoots(exposure);
  return (
    <div className="space-y-2">
      <div className="rounded-lg border border-border overflow-x-auto">
        <table className="native-table text-sm">
          <caption className="sr-only">The mailboxes this source reads</caption>
          <thead>
            <tr>
              <th scope="col">Mailbox</th>
              <th scope="col">Members</th>
              <th scope="col">Threads</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((r) => (
              <tr key={r.id}>
                <td className="break-words">{r.title || r.id}</td>
                <td>{typeof r.members === "number" ? fmtInt(r.members) : "Not listed yet"}</td>
                <td>{typeof r.items === "number" ? fmtInt(r.items) : "Not counted"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {more > 0 && <p className="m-0 text-xs text-text-muted">and {fmtInt(more)} more mailboxes</p>}
      {exposure.other > 0 && (
        <p className="m-0 text-xs text-text-muted">{threads(exposure.other)} that name none of these mailboxes</p>
      )}
    </div>
  );
}
