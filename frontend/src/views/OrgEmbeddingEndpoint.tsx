import { useId, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  getOrgEmbeddingEndpoint,
  setOrgEmbeddingEndpoint,
  type EmbeddingRouteRole,
  type EmbeddingRouteState,
  type OrgEmbeddingEndpoint as Route,
} from "../api/embeddingEndpoint";
import { useIdentity } from "../lib/state";
import { useAbortableEffect } from "../lib/hooks";
import { ApiError } from "../lib/errors";
import { refusalLine } from "../lib/errorWords";
import { docsUrl } from "../lib/docsLinks";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { ListState } from "../components/ui/ListState";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { SkeletonText } from "../components/Skeleton";
import {
  Alert,
  ExternalLink,
  ListTime,
  LoadingSkeleton,
  MetaList,
  MetaRow,
  Panel,
  SectionHeading,
  Unavailable,
  described,
  fieldError,
} from "../components/ui";

const STATES: Record<EmbeddingRouteState, { label: string; badge: BadgeState; line: string }> = {
  none: { label: "Not set", badge: "neutral", line: "" },
  verified: { label: "Verified", badge: "success", line: "" },
  not_verified: {
    label: "Not verified",
    badge: "warning",
    line: "The endpoint has not passed a test for the deployment's current model.",
  },
  failing: {
    label: "Failing",
    badge: "danger",
    line: "A call or a recheck failed, and the endpoint has answered none since.",
  },
  held: {
    label: "Held",
    badge: "warning",
    line: "A platform admin holds the endpoint: it serves nothing until they release it.",
  },
  gateway_required: {
    label: "Unused",
    badge: "warning",
    line: "The deployment sends model calls only through its inference gateway, so the endpoint is not used.",
  },
};

/** The words that differ between the org's two routes. */
interface Words {
  heading: string;
  /** The route's name inside a sentence. */
  name: string;
  /** The deployment's model the endpoint serves. */
  model: string;
  /** Where a call goes without the route. */
  provider: string;
  /** What the route carries. */
  calls: string;
  /** What happens to the org's calls while the endpoint does not answer and the fallback
   *  is off. */
  held: string;
}

const WORDS: Record<EmbeddingRouteRole, Words> = {
  served: {
    heading: "Embedding endpoint",
    name: "embedding endpoint",
    model: "the deployment's embedding model",
    provider: "the deployment's embedding provider",
    calls: "embedding calls",
    // Writes embed before they store (docs/architecture/embedding-routes.md#failure-policy).
    held: "Writes are refused (503) until the endpoint answers, and background work waits",
  },
  content: {
    heading: "Content embedding endpoint",
    name: "content embedding endpoint",
    model: "the deployment's content embedding model, for the org's content namespaces",
    provider: "the deployment's content endpoint",
    calls: "content embedding calls",
    // Content chunks are queued for the embedding drain.
    held: "Queued documents wait until the endpoint answers",
  },
};

const fallbackOn = (w: Words) => `A call the endpoint does not serve goes to ${w.provider}.`;
const fallbackOff = (w: Words) =>
  `${w.held}, so the org's stored text never goes to ${w.provider}. A search's query goes there whenever the endpoint does not serve it.`;
const noRoute = (w: Words) => `This deployment's ${w.calls} cannot go to an org's own endpoint.`;
const changedSince = (w: Words) =>
  `The ${w.name} was changed since this page read it; the panel now shows what is stored.`;

/** Whether a save was refused because the route changed since the panel read it. */
const stale = (e: unknown) => e instanceof ApiError && e.status === 409 && e.code === "PRECONDITION_FAILED";

/** Whether another change replaced the route the panel shows. A stored call failure moves
 *  only the state, which a Test is there to clear. */
function replaced(seen: Route, fresh: Route): boolean {
  return (
    fresh.base_url !== seen.base_url ||
    fresh.has_key !== seen.has_key ||
    fresh.fallback_to_deployment !== seen.fallback_to_deployment ||
    fresh.concurrency !== seen.concurrency
  );
}

/**
 * One of the org's embedding endpoints, for an org admin on a token it uses itself: the
 * org's own OpenAI-compatible endpoint, such as a GPU host, serving the deployment's
 * embedding model, or for `routeRole` "content" its content embedding model. Every save is
 * tested against the deployment's own vectors before it is stored, and Test runs that check
 * again on the saved endpoint. The content endpoint shows only where the deployment can take
 * one, or one is stored.
 */
export function OrgEmbeddingEndpoint({ routeRole: role = "served" }: { routeRole?: EmbeddingRouteRole }) {
  const { org } = useIdentity();
  const words = WORDS[role];
  const [route, setRoute] = useState<Route | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [editing, setEditing] = useState(false);
  // The change in flight: a Test or a Clear.
  const [busy, setBusy] = useState<"" | "test" | "clear">("");
  // Why the last Test failed or did not run; the next action clears it.
  const [refusal, setRefusal] = useState("");

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      getOrgEmbeddingEndpoint(org, role, { signal })
        .then((r) => live() && setRoute(r))
        .catch((e) => live() && setError(e));
    },
    [reload],
  );

  // A save the server refused because the route changed since this page read it.
  const changed = () => {
    setRefusal(changedSince(words));
    setReload((n) => n + 1);
  };

  // A save of the stored values runs the save's check again: a pass clears the last error,
  // and a failure changes nothing. It re-reads the route first and saves only the one shown,
  // at the generation read, so a stale panel never undoes another admin's change or a
  // platform admin's clear, even one made while the check runs.
  const test = async (seen: Route) => {
    setBusy("test");
    setRefusal("");
    try {
      const fresh = await getOrgEmbeddingEndpoint(org, role);
      if (replaced(seen, fresh)) {
        setRoute(fresh);
        setRefusal(changedSince(words));
        return;
      }
      setRoute(
        await setOrgEmbeddingEndpoint(org, role, {
          base_url: fresh.base_url,
          fallback_to_deployment: fresh.fallback_to_deployment,
          concurrency: fresh.concurrency,
          expected_generation: fresh.generation,
        }),
      );
      toast(`The ${words.name} of ${org} passed the test`, "ok");
    } catch (e) {
      if (stale(e)) changed();
      else setRefusal(refusalLine(e));
    } finally {
      setBusy("");
    }
  };

  const clear = async (seen: Route) => {
    const ok = await confirmAction({
      title: `Clear the ${words.name} of ${org}?`,
      message: `Its URL and key are dropped, and the org's ${words.calls} go back to ${words.provider}.`,
      confirmLabel: "Clear",
      danger: true,
    });
    if (!ok) return;
    setBusy("clear");
    setRefusal("");
    try {
      setRoute(await setOrgEmbeddingEndpoint(org, role, { base_url: "", expected_generation: seen.generation }));
      toast(`The ${words.calls} of ${org} go to ${words.provider}`, "ok");
    } catch (e) {
      if (stale(e)) changed();
      else toastError("Clear failed", e);
    } finally {
      setBusy("");
    }
  };

  const set = !!route?.base_url;
  const shown = route && STATES[route.state];
  // Most deployments take no content endpoint: its panel stays hidden while the first read
  // runs and after an answer that names none, and shows a failed read and its retry.
  if (role === "content" && (route ? !(route.model || set) : !error && reload === 0)) return null;
  return (
    <Panel>
      <SectionHeading
        label={words.heading}
        level={2}
        caption={`${org}'s own OpenAI-compatible endpoint, such as a GPU host, serving ${words.model}.`}
      />
      {!!error && (
        <ListState kind="error" things={`the ${words.name}`} error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && route === null && (
        <LoadingSkeleton label={`Loading the ${words.name}`}>
          <SkeletonText lines={3} />
        </LoadingSkeleton>
      )}
      {route && shown && (
        <div className="mt-3 space-y-3">
          {route.note && <Alert state="info" size="medium" text={route.note} />}
          <MetaList>
            <MetaRow label="Model to serve" mono={!!route.model}>
              {route.model ? `${route.model} (${route.dims} dimensions)` : noRoute(words)}
            </MetaRow>
            <MetaRow label="Status">
              <span className="inline-flex flex-wrap items-center gap-2">
                <Badge text={shown.label} state={shown.badge} size="sm" />
                {shown.line}
              </span>
            </MetaRow>
            {set && (
              <>
                <MetaRow label="Endpoint" mono>
                  {route.base_url}
                </MetaRow>
                <MetaRow label="Key">{route.has_key ? "Stored" : "None"}</MetaRow>
                <MetaRow label="Calls at once">{route.concurrency} from each Loom process</MetaRow>
                <MetaRow label="Fallback">
                  {route.fallback_to_deployment ? `On. ${fallbackOn(words)}` : `Off. ${fallbackOff(words)}`}
                </MetaRow>
                <MetaRow label="Verified for">
                  {route.spaces.length === 0
                    ? "No model"
                    : route.spaces.map((s, i) => (
                        // Two spaces can store under one label, such as one model at two widths.
                        <span key={i} className="block">
                          <span className="font-mono">{s.model}</span> ({s.dims} dimensions)
                          {s.verified_at && (
                            <>
                              , <ListTime time={s.verified_at} quiet />
                            </>
                          )}
                        </span>
                      ))}
                </MetaRow>
              </>
            )}
            {route.last_error && (
              <MetaRow label="Last error" tone="danger">
                {route.last_error}
              </MetaRow>
            )}
            <MetaRow label="Admitted host">
              {route.admitted_host ? (
                <>
                  <span className="font-mono">{route.admitted_host}</span>
                  {route.admitted_private ? ", a private host inside the ranges a platform admin approved" : ""}
                </>
              ) : (
                "None. A private host, or one the deployment's outbound host list leaves out, needs a platform admin's admission."
              )}
            </MetaRow>
            {route.updated_by && (
              <MetaRow label="Last changed">
                {route.updated_by} {route.updated_at && <ListTime time={route.updated_at} quiet />}
              </MetaRow>
            )}
          </MetaList>
          {refusal && <Alert role="alert" state="danger" text={refusal} />}
          <div className="flex flex-wrap items-center justify-end gap-2">
            <ExternalLink href={docsUrl("operations/embedding-on-a-gpu-host.md")} size="sm">
              Run embedding on a GPU host
            </ExternalLink>
            {set && (
              <>
                <Button
                  type="secondary"
                  htmlType="button"
                  loading={busy === "clear"}
                  disabled={!!busy}
                  onClick={() => void clear(route)}
                >
                  Clear
                </Button>
                <Button
                  type="secondary"
                  htmlType="button"
                  loading={busy === "test"}
                  disabled={!!busy}
                  onClick={() => void test(route)}
                >
                  Test
                </Button>
              </>
            )}
            <Unavailable reason={route.model ? null : noRoute(words)}>
              <Button
                type="primary"
                htmlType="button"
                disabled={!!busy}
                onClick={() => {
                  setRefusal("");
                  setEditing(true);
                }}
              >
                {set ? "Change…" : "Set…"}
              </Button>
            </Unavailable>
          </div>
        </div>
      )}
      {editing && route && (
        <EndpointDialog
          org={org}
          role={role}
          route={route}
          onClose={() => setEditing(false)}
          onSaved={(r) => {
            setRoute(r);
            setEditing(false);
          }}
          onChanged={() => {
            setEditing(false);
            changed();
          }}
        />
      )}
    </Panel>
  );
}

/** A refusal's words beside the field they name, without the field's name in front. */
function besideField(message: string, field: string): string {
  const words = message.startsWith(`${field}: `) ? message.slice(field.length + 2) : message;
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** A concurrency as typed: a whole number from 1, or null. */
function callsAtOnce(text: string): number | null {
  const value = Number(text.trim());
  return Number.isInteger(value) && value >= 1 ? value : null;
}

/** The URL, key, concurrency and fallback of a save, prefilled from the saved route. The
 *  server tests the endpoint before it stores anything, so Test & save answers only once the
 *  test is over. A save of a route changed since the panel read it is refused (`onChanged`). */
function EndpointDialog({
  org,
  role,
  route,
  onClose,
  onSaved,
  onChanged,
}: {
  org: string;
  role: EmbeddingRouteRole;
  route: Route;
  onClose: () => void;
  onSaved: (r: Route) => void;
  onChanged: () => void;
}) {
  const words = WORDS[role];
  const id = useId();
  const [url, setUrl] = useState(route.base_url);
  const [key, setKey] = useState("");
  const [concurrency, setConcurrency] = useState(String(route.concurrency || 4));
  const [fallback, setFallback] = useState(route.fallback_to_deployment);
  const [busy, setBusy] = useState(false);
  // The server's refusal: under the field it names, else under the form.
  const [refused, setRefused] = useState<{ field: string; message: string } | null>(null);

  const calls = callsAtOnce(concurrency);
  const keeps = route.has_key && url.trim().replace(/\/+$/, "") === route.base_url;
  const save = async () => {
    if (calls === null) return;
    setBusy(true);
    setRefused(null);
    try {
      const saved = await setOrgEmbeddingEndpoint(org, role, {
        base_url: url.trim(),
        // Left out, the stored key is kept while the URL stays the same.
        ...(key ? { api_key: key } : {}),
        fallback_to_deployment: fallback,
        concurrency: calls,
        expected_generation: route.generation,
      });
      toast(`The ${words.name} of ${org} passed the test and is saved`, "ok");
      onSaved(saved);
    } catch (e) {
      if (stale(e)) {
        onChanged();
        return;
      }
      const field = e instanceof ApiError && typeof e.detail.field === "string" ? e.detail.field : "";
      setRefused({ field, message: field ? besideField(refusalLine(e), field) : refusalLine(e) });
    } finally {
      setBusy(false);
    }
  };

  const fieldRefusal = (name: string) => (refused?.field === name ? refused.message : null);
  return (
    <Modal
      open
      onOpenChange={(v) => {
        if (!v && !busy) onClose();
      }}
      title={`${route.base_url ? "Change" : "Set"} the ${words.name}`}
      description={`The endpoint must answer as ${route.model} with ${route.dims}-dimension vectors. Loom tests it against the deployment's own vectors before it saves.`}
      className="max-w-[560px] w-full"
    >
      <div className="space-y-4">
        <div>
          <TextField
            id={`${id}url`}
            label="Endpoint URL"
            value={url}
            onChange={(v) => {
              setUrl(v);
              setRefused(null);
            }}
            placeholder="https://embed.example.com/v1"
            {...described(`${id}url-hint`, fieldError(`${id}url-error`, fieldRefusal("base_url")))}
          />
          <p id={`${id}url-hint`} className="m-0 mt-1 text-xs text-text-muted">
            The API root, over https; Loom posts to its /embeddings.
          </p>
        </div>
        <div>
          <PasswordField
            id={`${id}key`}
            label="API key"
            // "new-password" keeps a browser from filling in a saved sign-in password.
            autoComplete="new-password"
            data-1p-ignore
            data-lpignore="true"
            spellCheck={false}
            placeholder={keeps ? "Stored, leave blank to keep" : "None"}
            value={key}
            onChange={setKey}
            aria-describedby={`${id}key-hint`}
          />
          <p id={`${id}key-hint`} className="m-0 mt-1 text-xs text-text-muted">
            Sent as a bearer token and never shown again. A blank field keeps the stored key while the URL stays the
            same.
          </p>
        </div>
        <div>
          <NumberField
            id={`${id}calls`}
            label="Calls at once"
            min={1}
            step={1}
            value={concurrency}
            onChange={(v) => {
              setConcurrency(String(v));
              setRefused(null);
            }}
            {...described(
              `${id}calls-hint`,
              fieldError(`${id}calls-error`, calls === null ? "A whole number from 1." : fieldRefusal("concurrency")),
            )}
          />
          <p id={`${id}calls-hint`} className="m-0 mt-1 text-xs text-text-muted">
            How many calls each Loom process sends the endpoint at once.
          </p>
        </div>
        <div>
          <Switch
            label={`Fall back to ${words.provider}`}
            checked={fallback}
            onCheckedChange={(v) => setFallback(v === true)}
            aria-describedby={`${id}fallback-hint`}
          />
          <p id={`${id}fallback-hint`} className="m-0 mt-1 text-xs text-text-muted">
            {fallback ? fallbackOn(words) : fallbackOff(words)}
          </p>
        </div>
        {refused && !["base_url", "concurrency"].includes(refused.field) && (
          <Alert role="alert" state="danger" text={refused.message} />
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
          Cancel
        </Button>
        <Button
          type="primary"
          htmlType="button"
          loading={busy}
          disabled={busy || !url.trim() || calls === null}
          onClick={() => void save()}
        >
          Test &amp; save
        </Button>
      </ModalFooter>
    </Modal>
  );
}
