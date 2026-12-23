// The parts of a composite read the Catalogue tab and its approve dialog show alike: the
// parameter table, the parts, the lint findings and the changes from the serving version.
import type { CompositeEntry, CompositeLint } from "../api/composites";
import { isPartDetail } from "../lib/composites";
import { findingLine } from "../lib/liveSources";

const cell = (v: unknown) => (v === null || v === undefined ? "—" : typeof v === "string" ? v : JSON.stringify(v));

/** Name, type, required, default and description of each parameter; nothing without one. */
export function ParamTable({ entry }: { entry: Pick<CompositeEntry, "name" | "params"> }) {
  if (!entry.params.length) return null;
  return (
    <table className="native-table text-sm" aria-label={`Parameters of ${entry.name}`}>
      <thead>
        <tr>
          <th scope="col">Parameter</th>
          <th scope="col">Type</th>
          <th scope="col">Required</th>
          <th scope="col">Default</th>
          <th scope="col">Description</th>
        </tr>
      </thead>
      <tbody>
        {entry.params.map((p) => (
          <tr key={p.name}>
            <td className="font-mono">{p.name}</td>
            <td>{p.type}</td>
            <td>{p.required ? "yes" : "no"}</td>
            <td className="font-mono">{cell(p.default)}</td>
            <td>{p.description}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** Each part as `id · kind`; with `detail`, also its op and namespace, and its request and
 *  bindings in a mono block, collapsed unless `open`. */
export function PartList({ entry, detail, open }: { entry: CompositeEntry; detail: boolean; open?: boolean }) {
  return (
    <ul aria-label={`Parts of ${entry.name}`} className="m-0 space-y-1 pl-0 text-sm">
      {entry.parts.map((p) => (
        <li key={p.id} className="list-none">
          {detail && isPartDetail(p) ? (
            <details open={open}>
              <summary className="cursor-pointer">{`${p.id} · ${p.kind} · ${p.op} · ${p.namespace}`}</summary>
              <pre className="m-0 mt-1 overflow-x-auto whitespace-pre-wrap break-words font-mono text-xs">
                {JSON.stringify({ request: p.request, bindings: p.bindings }, null, 2)}
              </pre>
            </details>
          ) : (
            <span className="font-mono">{`${p.id} · ${p.kind}`}</span>
          )}
        </li>
      ))}
    </ul>
  );
}

/** The lint findings on the texts the card shows, refusing ones first. */
export function LintList({ lint }: { lint: readonly CompositeLint[] }) {
  if (!lint.length) return null;
  const ordered = [...lint].sort((a, b) => Number(b.action === "refuse") - Number(a.action === "refuse"));
  return (
    <ul aria-label="Lint findings" className="m-0 list-disc pl-5 text-xs">
      {ordered.map((f, i) => (
        <li key={i} className={f.action === "refuse" ? "text-danger" : "text-text-muted"}>
          {`${f.action === "refuse" ? "Refused" : "Advice"}: ${findingLine(f)}`}
        </li>
      ))}
    </ul>
  );
}

/** "Changes from the serving version": a line each; "No change" for none. */
export function ChangeList({ lines }: { lines: readonly string[] }) {
  return (
    <div className="space-y-1 text-sm">
      <p className="m-0 font-medium">Changes from the serving version</p>
      {lines.length ? (
        <ul aria-label="Changes from the serving version" className="m-0 list-disc pl-5">
          {lines.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      ) : (
        <p className="m-0 text-text-muted">No change</p>
      )}
    </div>
  );
}
