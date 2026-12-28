/**
 * The Private channels section of a slack add with a shared credential. It is shown only
 * where the deployment lets a slack source read private channels (`knowledge.source.list`'s
 * `slack_private_channels`) and `namespace.get` answers the place restricted. Where it
 * answers standard, one line says how a person restricts the place; while that read is out
 * or failed, nothing is shown, and the server refuses a private source there either way.
 * Access for each channel's members is offered only where the list answers
 * `slack_private_channel_members`; elsewhere every reader of the place is the one choice.
 */
import { useState } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { getNamespace } from "../api";
import { CopyButton } from "../components/CopyButton";
import { ExternalLink } from "../components/ui";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { docsUrl } from "../lib/docsLinks";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import {
  SLACK_PRIVATE_WORDS as WORDS,
  type PlaceNoun,
  type PrivateAccess,
  type SetField,
  type SourceForm,
} from "../lib/knowledgeSources";
import { useStore } from "../lib/state";

export type Classification = "standard" | "restricted";

/** The place's classification as `namespace.get` answers it, read once `enabled` holds. */
export interface ClassificationRead {
  /** null while the read is out, after it failed, and while not enabled. */
  classification: Classification | null;
  /** Why the read failed; null while it is out or answered. */
  error: string | null;
  /** Reads the place again after a failed read. */
  retry: () => void;
}

/** The place's classification read. A read that finds no such place says so with `noun`,
 *  what the form calls the place. */
export function useClassification(
  org: string,
  namespace: string,
  enabled: boolean,
  noun: PlaceNoun = "namespace",
): ClassificationRead {
  const [read, setRead] = useState<{ key: string; classification: Classification | null; error: string | null } | null>(
    null,
  );
  // Each read is made once per place; Retry drops a failed one and asks for another.
  const [attempt, setAttempt] = useState(0);
  const key = JSON.stringify([org, namespace]);
  useAbortableEffect(
    async (signal, live) => {
      if (!enabled || read?.key === key) return;
      let classification: Classification | null = null;
      let error: string | null = null;
      try {
        const info = await getNamespace({ org, namespace }, { signal });
        if (info) classification = info.classification === "restricted" ? "restricted" : "standard";
        else error = `The ${noun} was not found.`;
      } catch (e) {
        // The server's checks still refuse what a failed read leaves unknown.
        error = humanizeError(e, { read: true });
      }
      if (live()) setRead({ key, classification, error });
    },
    [enabled, key, attempt],
  );
  const held = enabled && read?.key === key ? read : null;
  return {
    classification: held?.classification ?? null,
    error: held?.error ?? null,
    retry: () => {
      setRead(null);
      setAttempt((n) => n + 1);
    },
  };
}

export function SlackPrivateChannels({
  form,
  set,
  namespace,
  title,
  classification,
  members,
}: {
  form: SourceForm;
  set: SetField;
  namespace: string;
  /** What the form calls the place. */
  title: string;
  classification: Classification | null;
  /** The deployment offers access for each channel's members (`slack_private_channel_members`). */
  members: boolean;
}) {
  const signInOff = useStore((s) => s.whoami?.authenticated === false);
  if (classification === null) return null;
  if (classification === "standard") {
    const command = WORDS.command(namespace);
    return (
      <div className="space-y-1.5 text-xs text-text-muted">
        <p>{WORDS.restrict}</p>
        <div className="flex flex-wrap items-center gap-2">
          <code className="font-mono break-all">{command}</code>
          <CopyButton text={command} label="Copy command" />
        </div>
        <ExternalLink href={docsUrl("guides/tokens-and-grants.md", "restrict-a-namespace")} size="sm">
          {WORDS.guide}
        </ExternalLink>
      </div>
    );
  }
  const on = form.privateChannels !== "";
  const first: PrivateAccess = members ? "members" : "namespace";
  // The list answers no member access when sign-in is off or mirrored sources are off or not
  // ready: name the one that holds it back.
  const membersOff = signInOff ? WORDS.membersSignInOff : WORDS.membersOff;
  return (
    <fieldset className="space-y-2">
      <legend className="mb-1.5 block text-xs font-medium text-text-muted">{WORDS.legend}</legend>
      <div>
        <Checkbox
          label={WORDS.read}
          checked={on}
          onCheckedChange={(v) => set("privateChannels", v === true ? first : "")}
          aria-describedby="ksrc-private-help"
        />
        <p id="ksrc-private-help" className="mt-1 text-xs text-text-muted">
          {WORDS.readHelp}
        </p>
      </div>
      {on && (
        <ChoiceGroup<PrivateAccess>
          label={WORDS.access}
          value={form.privateChannels || first}
          onChange={(v) => set("privateChannels", v)}
          options={[
            ...(members ? [{ value: "members" as const, label: WORDS.members, hint: WORDS.membersHint }] : []),
            { value: "namespace" as const, label: WORDS.namespace(title), hint: WORDS.namespaceHint },
          ]}
          description={members ? undefined : membersOff}
        />
      )}
      {form.privateChannels === "namespace" && (
        <Checkbox
          label={WORDS.attest(title)}
          checked={form.audienceAttested}
          onCheckedChange={(v) => set("audienceAttested", v === true)}
        />
      )}
    </fieldset>
  );
}
