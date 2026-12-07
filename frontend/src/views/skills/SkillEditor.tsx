// The editor of a skill's SKILL.md. It works like an agent's save: it names the revision it
// opened, and when someone saved in between, their text is shown beside the person's to
// merge before saving again on top of it. A save stores a draft that waits for review:
// nothing is published.
import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  checkSkill,
  getLatestSkill,
  getSkill,
  revisionText,
  saveSkill,
  savedAt,
  type SkillCheckResponse,
  type SkillDetail,
  type SkillFile,
  type SkillNote,
} from "../../api";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast } from "../../components/Toast";
import { Alert, Loading, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { humanizeError } from "../../lib/errorWords";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { useIdentity, useStore } from "../../lib/state";
import { accepts, CheckLists, MAX_FILE_CHARS } from "./CheckFolder";
import { lowerFirst, reviewLine, revisionLine } from "./revision";
import { CheckedListing } from "./SessionListing";

/** How long after the last keystroke the text is checked. */
const CHECK_DEBOUNCE_MS = 400;
/** The package's main file, which the editor edits. */
const SKILL_FILE = "SKILL.md";

/** A new skill starts from the two frontmatter fields every skill needs. */
const STARTER = `---
name:
description:
---

`;

/** The revision the text is saved on top of: the skill it was read from (null for a new
 *  one, which no read answered), its number (0 for a skill the namespace does not hold),
 *  who saved it and when, its SKILL.md, and its other files, which a save carries as they
 *  are. */
interface Base {
  name: string | null;
  revision: number;
  author: string;
  savedAt: string | null;
  content: string;
  files: SkillFile[];
}

const NEW: Base = { name: null, revision: 0, author: "", savedAt: null, content: STARTER, files: [] };

function baseOf(detail: SkillDetail): Base {
  const { content, files } = revisionText(detail);
  const revision = detail.revision ?? 0;
  return {
    name: detail.name,
    revision,
    author: detail.author ?? "",
    savedAt: savedAt(detail, revision),
    content,
    files: files.map((f) => ({ path: f.path, text: f.text })),
  };
}

/** The server's check of the text now in the editor with the files of `base`, or why
 *  there is none. */
type Checked = { text: string; base: Base } & ({ report: SkillCheckResponse } | { error: unknown });

/**
 * The editor dialog. With a `name` it opens the latest revision of that skill; with none
 * it starts a new one. `onClose` gets whether the page is to read again: a draft was
 * saved, a conflict named a revision the page has not read, or the save answered a
 * revision the editor did not open.
 */
export function SkillEditor({
  namespace,
  name,
  onClose,
}: {
  namespace: string;
  name: string | null;
  onClose: (saved: boolean) => void;
}) {
  const { org } = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const [base, setBase] = useState<Base | null>(name === null ? NEW : null);
  const [text, setText] = useState(name === null ? STARTER : "");
  // The text the editor opened with: anything else is unsent work.
  const [opened, setOpened] = useState(name === null ? STARTER : "");
  const [loadError, setLoadError] = useState<unknown>(null);
  const [missing, setMissing] = useState(false);
  const [checked, setChecked] = useState<Checked | null>(null);
  // After a conflict: the skill the save named. `base` is then its latest revision, shown
  // beside the text, or revision 0 when the namespace holds no such skill.
  const [conflict, setConflict] = useState<string | null>(null);
  // A conflict named a revision the page has not read, whether or not it was read here.
  const stale = useRef(false);
  const [busy, setBusy] = useState(false);
  const [refusals, setRefusals] = useState<SkillNote[]>([]);
  const [saveError, setSaveError] = useState<string | null>(null);
  const mounted = useMounted();

  useAbortableEffect(
    async (signal, live) => {
      if (name === null) return;
      try {
        const latest = await getLatestSkill({ org, namespace }, name, { includeFiles: true, signal });
        if (!live()) return;
        if (!latest.found || !latest.revision) return setMissing(true);
        const read = baseOf(latest);
        setBase(read);
        setText(read.content);
        setOpened(read.content);
      } catch (e) {
        if (live()) setLoadError(e);
      }
    },
    [org, namespace, name],
  );

  // The check runs when the editor opens, and again a moment after the last keystroke. Its
  // answer is kept with the text and the revision it was asked for: a save reads it only
  // while both are still the editor's.
  const typed = useRef(false);
  useEffect(() => {
    if (base === null) return;
    const run = new AbortController();
    const files = filesOf(base, text);
    const timer = window.setTimeout(
      () => {
        checkSkill({ org, namespace }, files, { signal: run.signal })
          .then((report) => !run.signal.aborted && setChecked({ text, base, report }))
          .catch((error) => !run.signal.aborted && setChecked({ text, base, error }));
      },
      typed.current ? CHECK_DEBOUNCE_MS : 0,
    );
    typed.current = false;
    return () => {
      window.clearTimeout(timer);
      run.abort();
    };
  }, [org, namespace, base, text]);

  const dirty = base !== null && text !== opened;
  // Leaving the page with unsent text drops it: the browser asks first.
  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  const close = async () => {
    if (busy) return;
    if (dirty) {
      const discard = await confirmAction({
        title: "Discard changes?",
        message: "What you typed is not saved.",
        confirmLabel: "Discard",
        cancelLabel: "Keep editing",
        danger: true,
      });
      if (!discard) return;
    }
    onClose(stale.current);
  };

  // The answer for the text and the revision in the editor now; an older one says nothing.
  const current = checked !== null && checked.text === text && checked.base === base ? checked : null;
  const report = current && "report" in current ? current.report : null;
  const checkError = current && "error" in current ? current.error : null;
  const saveReason = whyNot(report, checkError, base?.name ?? null);

  const save = async () => {
    if (base === null || saveReason || busy) return;
    setBusy(true);
    setRefusals([]);
    setSaveError(null);
    try {
      const answer = await saveSkill({ org, namespace }, filesOf(base, text), base.revision);
      if (!mounted.current) return;
      if (answer.conflict) {
        stale.current = true;
        // The skill's latest revision is not the one this text was written on: a save or
        // a delete since it was read, or a new skill under a name the namespace holds.
        // The text stays, and the next save is on top of what the answer names.
        const latest = answer.current?.revision ?? 0;
        if (latest === 0) {
          // No revision is left: the next save starts the skill, with the files carried.
          setBase({ ...base, revision: 0, author: "", savedAt: null });
          setConflict(answer.name);
          return;
        }
        const newer = await getSkill(
          { org, namespace },
          { name: answer.name, kind: "team" },
          { revision: latest, history: true, includeFiles: true },
        );
        if (!mounted.current) return;
        if (newer.found) {
          setBase(baseOf(newer));
          setConflict(answer.name);
        } else {
          // What an earlier conflict showed is no longer the latest revision.
          setConflict(null);
          setSaveError(`The latest revision of ${answer.name} is revision ${latest}, and it could not be read.`);
        }
        return;
      }
      if ((answer.refusals ?? []).length > 0) return setRefusals(answer.refusals);
      toast(
        answer.written ? `Saved revision ${answer.revision} of ${answer.name} as a draft` : "No change to save",
        "ok",
      );
      // A conflict, or an answer at a revision the editor did not open, is a skill the page
      // has not read.
      onClose(answer.written || stale.current || answer.revision !== base.revision);
    } catch (e) {
      if (mounted.current) setSaveError(humanizeError(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(o) => {
        if (!o) void close();
      }}
      title={name === null ? "New skill" : `Edit ${name}`}
      className="w-full max-w-[860px]"
    >
      {loadError !== null && <Alert role="alert" state="danger" text={humanizeError(loadError, { read: true })} />}
      {missing && <Alert role="status" state="info" text="No skill with this name on this server." />}
      {base === null && loadError === null && !missing && <Loading label="Loading the skill" />}
      {base !== null && (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <div className="space-y-4">
            <p className="m-0 text-xs text-text-muted">
              {base.revision === 0
                ? `A new skill in ${namespace}. Its name is the name in the text.`
                : revisionLine(base.revision, base.author, base.savedAt)}
              {base.files.length > 0 &&
                ` ${base.files.length === 1 ? "1 other file is" : `${base.files.length} other files are`} saved with it, unchanged. To change one, import the folder.`}
            </p>
            {conflict !== null && base.revision === 0 && (
              <Alert
                role="alert"
                state="warning"
                text={`There is no skill named ${conflict} in ${namespace} now. Nothing was saved: save again to start it as a new skill.`}
              />
            )}
            {conflict !== null && base.revision > 0 && (
              <>
                <Alert
                  role="alert"
                  state="warning"
                  text={`The latest revision of ${conflict} is ${lowerFirst(revisionLine(base.revision, base.author, base.savedAt))}. Merge it into your text, then save again.`}
                />
                <section
                  aria-label={`Revision ${base.revision}`}
                  // biome-ignore lint/a11y/noNoninteractiveTabindex: the text scrolls in this box, and the keyboard scrolls it only once it has focus
                  tabIndex={0}
                  className="max-h-[30vh] overflow-auto rounded border border-border"
                >
                  <pre
                    data-testid="skill-newer"
                    className="m-0 whitespace-pre-wrap break-words p-3 font-mono text-xs text-text"
                  >
                    {base.content}
                  </pre>
                </section>
              </>
            )}
            <TextAreaField
              id="skill-editor-text"
              label={SKILL_FILE}
              value={text}
              onChange={(value) => {
                typed.current = true;
                setText(value);
              }}
              rows={16}
              maxLength={MAX_FILE_CHARS}
              className="font-mono"
            />
            {checkError !== null && (
              <Alert
                role="alert"
                state="danger"
                text={
                  <>
                    <strong>The text was not checked.</strong> {humanizeError(checkError, { read: true })}
                  </>
                }
              />
            )}
            {report !== null && <CheckedListing report={report} />}
            {report !== null && <CheckLists report={report} refused="Blocks saving" />}
            {current === null && <Loading label="Checking the text" layout="inline" />}
            {(refusals.length > 0 || saveError !== null) && (
              <Alert
                role="alert"
                state="danger"
                text={
                  <>
                    <strong>The draft was not saved.</strong> {saveError ?? refusals.map((r) => r.message).join(" ")}
                  </>
                }
              />
            )}
            <p className="m-0 text-xs text-text-muted wrap-anywhere">{reviewLine(whoami, namespace)}</p>
          </div>
          <ModalFooter>
            <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void close()}>
              Cancel
            </Button>
            <Unavailable reason={saveReason}>
              <BusyButton type="primary" htmlType="submit" busy={busy}>
                Send for review
              </BusyButton>
            </Unavailable>
          </ModalFooter>
        </form>
      )}
      {base === null && (
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={() => onClose(false)}>
            Close
          </Button>
        </ModalFooter>
      )}
    </Modal>
  );
}

/** The files a check and a save take: the text as `SKILL.md`, then the revision's other
 *  files as they were read. */
function filesOf(base: Base, text: string): SkillFile[] {
  return [{ path: SKILL_FILE, text }, ...base.files];
}

/** Why the text cannot be saved now, or null: a save is offered only on a check of this
 *  text that names no refusal. `name` is the skill the revision under the text was read
 *  from, null for a new one. */
function whyNot(report: SkillCheckResponse | null, checkError: unknown, name: string | null): string | null {
  if (checkError !== null) return "The text could not be checked, so it cannot be saved.";
  if (report === null) return "The text is still being checked.";
  if (!accepts(report)) return "The check refuses the text: see Blocks saving.";
  // A draft is saved under the name in its text: another name would save another skill,
  // on this one's revision and with this one's files.
  if (name !== null && report.name !== name) return `The name in the text must stay ${name}.`;
  return null;
}
