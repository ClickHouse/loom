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
  failing: { label: "Failing", badge: "danger", line: "A call or a recheck failed since the last save." },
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

const FALLBACK_ON = "A call the endpoint does not serve goes to the deployment's embedding provider.";
const FALLBACK_OFF =
  "A call the endpoint does not serve waits and is retried, so the org's stored text never goes to the deployment's embedding provider. A search's query goes there whenever the endpoint does not serve it.";
const NO_ROUTE = "This deployment's embedding calls cannot go to an org's own endpoint.";

/**
 * The org's embedding endpoint, for an org admin on a token it uses itself: the org's own
 * OpenAI-compatible endpoint, such as a GPU host, serving the deployment's embedding model.
 * Every save is tested against the deployment's own vectors before it is stored, and Test
 * runs that check again on the saved endpoint.
 */
export function OrgEmbeddingEndpoint() {
  const { org } = useIdentity();
  const [route, setRoute] = useState<Route | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [editing, setEditing] = useState(false);
  // The change in flight: a Test or a Clear.
  const [busy, setBusy] = useState<"" | "test" | "clear">("");
  // Why the last Test failed, in the server's words; the next action clears it.
  const [refusal, setRefusal] = useState("");

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      getOrgEmbeddingEndpoint(org, { signal })
        .then((r) => live() && setRoute(r))
        .catch((e) => live() && setError(e));
    },
    [reload],
  );

  // A save of the stored values runs the save's check again: a pass clears the last error
  // and keeps the org's cached vectors, and a failure changes nothing.
  const test = async (saved: Route) => {
    setBusy("test");
    setRefusal("");
    try {
      setRoute(
        await setOrgEmbeddingEndpoint(org, {
          base_url: saved.base_url,
          fallback_to_deployment: saved.fallback_to_deployment,
          concurrency: saved.concurrency,
        }),
      );
      toast(`The embedding endpoint of ${org} passed the test`, "ok");
    } catch (e) {
      setRefusal(refusalLine(e));
    } finally {
      setBusy("");
    }
  };

  const clear = async () => {
    const ok = await confirmAction({
      title: `Clear the embedding endpoint of ${org}?`,
      message: "Its URL and key are dropped, and the org's embedding calls go back to the deployment's provider.",
      confirmLabel: "Clear",
      danger: true,
    });
    if (!ok) return;
    setBusy("clear");
    setRefusal("");
    try {
      setRoute(await setOrgEmbeddingEndpoint(org, { base_url: "" }));
      toast(`${org} embeds with the deployment's provider`, "ok");
    } catch (e) {
      toastError("Clear failed", e);
    } finally {
      setBusy("");
    }
  };

  const set = !!route?.base_url;
  const shown = route && STATES[route.state];
  return (
    <Panel>
      <SectionHeading
        label="Embedding endpoint"
        level={2}
        caption={`${org}'s own OpenAI-compatible endpoint, such as a GPU host, serving the deployment's embedding model.`}
      />
      {!!error && (
        <ListState kind="error" things="the embedding endpoint" error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && route === null && (
        <LoadingSkeleton label="Loading the embedding endpoint">
          <SkeletonText lines={3} />
        </LoadingSkeleton>
      )}
      {route && shown && (
        <div className="mt-3 space-y-3">
          {route.note && <Alert state="info" size="medium" text={route.note} />}
          <MetaList>
            <MetaRow label="Model to serve" mono={!!route.model}>
              {route.model ? `${route.model} (${route.dims} dimensions)` : NO_ROUTE}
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
                <MetaRow label="Calls at once">{route.concurrency} across the deployment</MetaRow>
                <MetaRow label="Fallback">
                  {route.fallback_to_deployment ? `On. ${FALLBACK_ON}` : `Off. ${FALLBACK_OFF}`}
                </MetaRow>
                <MetaRow label="Verified for">
                  {route.spaces.length === 0
                    ? "No model"
                    : route.spaces.map((s) => (
                        <span key={s.model} className="block">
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
                  onClick={() => void clear()}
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
            <Unavailable reason={route.model ? null : NO_ROUTE}>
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
          route={route}
          onClose={() => setEditing(false)}
          onSaved={(r) => {
            setRoute(r);
            setEditing(false);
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
 *  test is over. */
function EndpointDialog({
  org,
  route,
  onClose,
  onSaved,
}: {
  org: string;
  route: Route;
  onClose: () => void;
  onSaved: (r: Route) => void;
}) {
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
      const saved = await setOrgEmbeddingEndpoint(org, {
        base_url: url.trim(),
        // Left out, the stored key is kept while the URL stays the same.
        ...(key ? { api_key: key } : {}),
        fallback_to_deployment: fallback,
        concurrency: calls,
      });
      toast(`The embedding endpoint of ${org} passed the test and is saved`, "ok");
      onSaved(saved);
    } catch (e) {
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
      title={route.base_url ? "Change the embedding endpoint" : "Set the embedding endpoint"}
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
            How many calls the endpoint takes at once from the whole deployment.
          </p>
        </div>
        <div>
          <Switch
            label="Fall back to the deployment's provider"
            checked={fallback}
            onCheckedChange={(v) => setFallback(v === true)}
            aria-describedby={`${id}fallback-hint`}
          />
          <p id={`${id}fallback-hint`} className="m-0 mt-1 text-xs text-text-muted">
            {fallback ? FALLBACK_ON : FALLBACK_OFF}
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
