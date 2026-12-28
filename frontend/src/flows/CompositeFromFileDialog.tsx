/**
 * Add a composite read from a JSON file to the tab's namespace. The file's declaration is
 * checked here first (`parseCompositeFile`): a problem keeps Check and Save disabled. Check
 * sends a dry run, which stores nothing, and lists each part's validation, the digest and
 * the advisory lint; Save sends the set, which stores a pending version that a person then
 * approves, and closes with what it stored.
 */
import { useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { setComposite, type CompositePartCheck, type CompositeSetOutput } from "../api/composites";
import { Alert } from "../components/ui/Alert";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { digestShort, parseCompositeFile, partLine, type ParsedComposite } from "../lib/composites";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { useMounted } from "../lib/hooks";
import { LintList } from "../views/CompositeParts";

/** The line a Save closes with, from the set's answer. */
export function savedLine(a: Pick<CompositeSetOutput, "stored" | "state" | "digest">): string {
  const version = digestShort(a.digest);
  if (a.stored) return `Saved as pending approval, version ${version}`;
  if (a.state === "approved") return `Already approved: version ${version} is serving; nothing changed.`;
  return `Already pending approval: version ${version}.`;
}

/** The parts a refused set names (`detail.parts`), as lines. */
function refusedParts(e: unknown): string[] {
  if (!(e instanceof ApiError) || !Array.isArray(e.detail.parts)) return [];
  return (e.detail.parts as CompositePartCheck[]).map(partLine);
}

export function CompositeFromFileDialog({
  id,
  onClose,
  onSaved,
}: {
  id: { org: string; namespace: string };
  onClose: () => void;
  /** A Save stored a version or found it stored: the line to show. */
  onSaved: (line: string) => void;
}) {
  const mounted = useMounted();
  const file = useRef<HTMLInputElement>(null);
  const [fileName, setFileName] = useState("");
  const [parsed, setParsed] = useState<ParsedComposite | null>(null);
  const [checked, setChecked] = useState<CompositeSetOutput | null>(null);
  const [busy, setBusy] = useState<"check" | "save" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [lines, setLines] = useState<string[]>([]);
  const declaration = parsed?.declaration ?? null;

  const take = async (picked: File | undefined) => {
    if (!picked) return;
    const text = await picked.text();
    if (!mounted.current) return;
    setFileName(picked.name);
    setParsed(parseCompositeFile(text, id.namespace));
    setChecked(null);
    setError(null);
    setLines([]);
  };

  const send = async (dryRun: boolean) => {
    if (busy || !declaration) return;
    setBusy(dryRun ? "check" : "save");
    setError(null);
    setLines([]);
    try {
      const answer = await setComposite(id, declaration, dryRun);
      if (!mounted.current) return;
      if (dryRun) setChecked(answer);
      else onSaved(savedLine(answer));
    } catch (e) {
      if (!mounted.current) return;
      setError(errorLine(e));
      setLines(refusedParts(e));
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title="Add a composite read from a file"
      className="w-full max-w-[720px]"
    >
      <div className="space-y-4 text-sm">
        <div className="flex flex-wrap items-center gap-3">
          <Button type="secondary" htmlType="button" iconLeft="upload" onClick={() => file.current?.click()}>
            Choose a file
          </Button>
          <input
            ref={file}
            type="file"
            accept="application/json,.json"
            className="sr-only"
            aria-label="Choose a file"
            tabIndex={-1}
            onChange={(e) => {
              void take(e.target.files?.[0]);
              // Emptied, so the same file chosen again after an edit is read again.
              e.target.value = "";
            }}
          />
          {fileName && <span className="font-mono text-xs">{fileName}</span>}
        </div>
        {parsed && parsed.problems.length > 0 && (
          <ul aria-label="Problems" className="m-0 list-disc pl-5 text-danger">
            {parsed.problems.map((p) => (
              <li key={p}>{p}</li>
            ))}
          </ul>
        )}
        {declaration && (
          <p className="m-0">
            {`${declaration.name} in ${id.namespace}: ${declaration.parts.length} `}
            {declaration.parts.length === 1 ? "part" : "parts"}
          </p>
        )}
        {checked && (
          <div className="space-y-2">
            <ul aria-label="Checked parts" className="m-0 list-disc pl-5 font-mono text-xs">
              {checked.parts.map((c) => (
                <li key={c.id} className={c.valid ? "" : "text-danger"}>
                  {partLine(c)}
                </li>
              ))}
            </ul>
            <p className="m-0">
              {"Version "}
              <span className="font-mono break-all">{checked.digest}</span>
            </p>
            <LintList lint={checked.lint} />
          </div>
        )}
        {error && <Alert role="alert" state="danger" text={error} />}
        {lines.length > 0 && (
          <ul aria-label="Refused parts" className="m-0 list-disc pl-5 font-mono text-xs">
            {lines.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={!!busy} onClick={onClose}>
          Cancel
        </Button>
        <BusyButton
          type="secondary"
          htmlType="button"
          busy={busy === "check"}
          disabled={!declaration || !!busy}
          onClick={() => void send(true)}
        >
          Check
        </BusyButton>
        <BusyButton
          type="primary"
          htmlType="button"
          busy={busy === "save"}
          disabled={!declaration || !!busy}
          onClick={() => void send(false)}
        >
          Save
        </BusyButton>
      </ModalFooter>
    </Modal>
  );
}
