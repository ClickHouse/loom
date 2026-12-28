// Before a memory save: where the write would be stored when it draws on restricted items
// a reader of its target may not open. Asked with the write's own dry run once the form first
// holds the body its write would send, then once per change of where it is written or of its
// key, `DRY_RUN_WAIT_MS` after the last one; never on a text edit or a submit, since the answer
// depends on what the person read, the target and the row the write revises, never on the
// text. A dry run serves and records no read, so it cannot attribute the save it precedes.
import { useEffect, useRef, useState } from "react";
import {
  cannotDisclose,
  previewOutcome,
  previewWriteDisclosure,
  type DisclosurePreview,
  type OutcomeAnswer,
} from "../api/labels";

/** The wait after the last change of the target or the key before the dry run is sent. */
export const DRY_RUN_WAIT_MS = 400;

/** What the form knows of its write before it is sent. */
export interface KeptSave {
  /** The dry run's answer for the current target and key; null until one answers. */
  outcome: OutcomeAnswer | null;
  /** For an answer that keeps the write in the person's own scope: whether they could publish
   *  it to its target's readers (the disclosure's preview answered) or not (it was refused
   *  `disclosure_not_allowed`); null while unknown. */
  canPublish: boolean | null;
  /** The disclosure's preview that answered `canPublish`, which Publish opens on. Its hash
   *  covers the items, the target and its readers, never the text, and a confirm refuses it
   *  once stale. */
  preview: DisclosurePreview | null;
}

type Answered<T> = { key: string; value: T };

/** `body`: builds the memory.set body the save would send, called only when a dry run is sent;
 *  null while the form holds none its write accepts. `key`: where the write goes and the key
 *  it writes, null while the form is not on screen, which forgets every answer. */
export function useOutcomeDryRun(body: (() => Record<string, unknown>) | null, key: string | null): KeptSave {
  const [outcome, setOutcome] = useState<Answered<OutcomeAnswer> | null>(null);
  const [publish, setPublish] = useState<Answered<DisclosurePreview | null> | null>(null);
  const latest = useRef(body);
  latest.current = body;
  const sent = useRef<{ key: string; stop: AbortController } | null>(null);
  const ready = body !== null;

  useEffect(() => {
    if (key !== null) return;
    sent.current?.stop.abort();
    sent.current = null;
    setOutcome(null);
    setPublish(null);
  }, [key]);

  useEffect(() => {
    if (!ready || key === null || sent.current?.key === key) return;
    const wait = setTimeout(() => {
      const build = latest.current;
      if (build === null) return;
      sent.current?.stop.abort();
      const stop = new AbortController();
      sent.current = { key, stop };
      void ask(build(), key, stop.signal);
    }, DRY_RUN_WAIT_MS);
    return () => clearTimeout(wait);
  }, [ready, key]);

  useEffect(() => () => sent.current?.stop.abort(), []);

  async function ask(now: Record<string, unknown>, at: string, signal: AbortSignal) {
    let out: OutcomeAnswer;
    try {
      out = await previewOutcome(now, signal);
    } catch {
      return; // nothing to say before submit: the write's own answer says where it went
    }
    if (signal.aborted) return;
    setOutcome({ key: at, value: out });
    if (!out.withheld?.kept_in) return;
    try {
      const preview = await previewWriteDisclosure(now, signal);
      if (!signal.aborted) setPublish({ key: at, value: preview });
    } catch (e) {
      // Any other failure offers neither: the person still saves it kept, or for its readers.
      if (!signal.aborted && cannotDisclose(e)) setPublish({ key: at, value: null });
    }
  }

  const answered = publish?.key === key ? publish : null;
  return {
    outcome: outcome?.key === key ? outcome.value : null,
    canPublish: answered && answered.value !== null,
    preview: answered?.value ?? null,
  };
}
