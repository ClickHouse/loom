#!/usr/bin/env python3
"""Render the chart with the content embedder on and check: its image is pinned by digest;
the server logs no request (LOG_LEVEL=warn drops its per-request info line, spans off, no
trace export); nothing that selects Loom's pods selects its pods; its policy admits the
release's web and workers pods and no other pod of the release, and allows no egress, or
only the download peers on their port and DNS; its pods hold the release Secret's key alone
and run locked down; the web and workers pods get the content endpoint's settings and reach
it through Loom's policy; the previous model's server renders beside it, or alone with the
embedder off, under its own name with its own replica count, and the pods get its settings;
the Postgres authority set through env, extraEnv, secrets.extra or settingsFile runs both
servers as postgres.host does, each value over the ones the pods read before it; off,
nothing of it renders; and each value the chart refuses is refused with its message, a
release whose pods would not run the Postgres authority as the render reads them, a revision
that is not a commit id, a missing model context, a previous model that is the served one
and no replica of it among them.

    python -m scripts.gates.helm_content_embedder

Needs `helm` on PATH and PyYAML.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

CHART = Path(__file__).resolve().parents[2] / "deploy" / "helm" / "loom"
NAME = "loom-content-embedder"
PREVIOUS_NAME = "loom-content-embedder-previous"
KEY = "LOOM_CONTENT_EMBEDDING_API_KEY"
REVISION = "0123abcd" * 5
OLD_REVISION = "4567cdef" * 5
HUB = ("contentEmbedder.model=org/embed-1024", f"contentEmbedder.revision={REVISION}")
PREVIOUS = (
    "contentEmbedder.previous.model=org/embed-older",
    f"contentEmbedder.previous.revision={OLD_REVISION}",
)
CONTEXT = "contentEmbedder.maxInputTokens=512"
# Content embeds only under the Postgres authority.
PG = (
    "postgres.host=pg.example.com",
    "postgres.passwordSecret.name=pg",
    "postgres.caSecret.name=pg-ca",
)
EMBEDDER_KEY = "secrets.contentEmbedderKey=" + "k" * 24
KEYED = ("contentEmbedder.enabled=true", CONTEXT, EMBEDDER_KEY)
ON = (*KEYED, *PG, *HUB)
# The Postgres authority without the postgres block, through each value the render reads.
ENV_ROUTE = ("env.LOOM_STORAGE_AUTHORITY=postgres",)
SECRET_ROUTE = ("secrets.extra.LOOM_STORAGE_AUTHORITY=postgres",)
EXTRA_ENV_ROUTE = ("extraEnv[0].name=LOOM_STORAGE_AUTHORITY", "extraEnv[0].value=postgres")
FILE_ROUTE = ("settingsFile.storage_authority=postgres",)
AUTHORITY = (ENV_ROUTE, SECRET_ROUTE, EXTRA_ENV_ROUTE, FILE_ROUTE)
NEEDS_PG_PREFIX = (
    "contentEmbedder needs the Postgres authority, which content namespaces embed under: set"
    " postgres.host, or LOOM_STORAGE_AUTHORITY=postgres in "
)
NEEDS_PG = NEEDS_PG_PREFIX + "env, extraEnv, secrets.extra or settingsFile"
# With existingSecret no release Secret renders, so secrets.extra is no route.
NEEDS_PG_EXISTING_SECRET = NEEDS_PG_PREFIX + (
    "env, extraEnv or settingsFile (the render cannot read secrets.existingSecret, and"
    " secrets.extra reaches no pod beside it)"
)
PEERS = [{"ipBlock": {"cidr": "192.0.2.10/32"}}]
DOWNLOAD = ("--set-json", f"contentEmbedder.download.to={json.dumps(PEERS)}")
VOLUME = {"persistentVolumeClaim": {"claimName": "embedder-models", "readOnly": True}}
SETTINGS = {
    "LOOM_CONTENT_EMBEDDING_PROVIDER": "compatible",
    "LOOM_CONTENT_EMBEDDING_BASE_URL": f"http://{NAME}:8080/v1",
    "LOOM_CONTENT_EMBEDDING_MODEL": f"org/embed-1024@{REVISION}",
    "LOOM_CONTENT_EMBEDDING_MAX_INPUT_TOKENS": "512",
}
PREVIOUS_SETTINGS = {
    "LOOM_CONTENT_EMBEDDING_PREVIOUS_MODEL": f"org/embed-older@{OLD_REVISION}",
    "LOOM_CONTENT_EMBEDDING_PREVIOUS_BASE_URL": f"http://{PREVIOUS_NAME}:8080/v1",
}
CALLERS = (("Deployment", "loom"), ("StatefulSet", "loom-workers"))
DOWNLOAD_EGRESS = {"to": PEERS, "ports": [{"port": 443, "protocol": "TCP"}]}
DNS = {
    "to": [
        {"namespaceSelector": {}, "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}},
        {"ipBlock": {"cidr": "169.254.20.10/32"}},
    ],
    "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}],
}


def sets(*values: str) -> tuple[str, ...]:
    return tuple(arg for v in values for arg in ("--set", v))


def _helm(overlay: str, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    cmd = ["helm", "template", "loom", str(CHART), "-f", str(CHART / overlay)]
    # The EKS overlay's Secret is the operator's, and holds the sealing root.
    sealing = () if overlay == "values-eks.yaml" else ("secrets.sealingSecret=" + "s" * 40,)
    cmd += sets("secrets.jwtSecret=" + "j" * 40, "workers.enabled=true", *sealing)
    return subprocess.run([*cmd, *args], capture_output=True, text=True)


def render(*args: str, overlay: str = "values-kind.yaml") -> list[dict[str, Any]]:
    done = _helm(overlay, args)
    assert done.returncode == 0, f"helm template {' '.join(args)}: {done.stderr}"
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def refused(want: str, *args: str, overlay: str = "values-kind.yaml") -> None:
    done = _helm(overlay, args)
    assert done.returncode != 0, f"the chart accepted {args}"
    assert want in done.stderr, f"unexpected refusal for {args}: {done.stderr}"


def named(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name)


def _selects(selector: dict[str, Any], labels: dict[str, str]) -> bool:
    """A label selector: matchLabels and matchExpressions (In, NotIn)."""
    if not all(labels.get(k) == v for k, v in selector.get("matchLabels", {}).items()):
        return False
    return all(
        (labels.get(e["key"]) in e["values"]) == (e["operator"] == "In")
        for e in selector.get("matchExpressions", [])
    )


def _pod_labels(doc: dict[str, Any]) -> dict[str, str] | None:
    """The labels of the pods a rendered object runs, or None for an object that runs none."""
    spec = doc.get("spec", {})
    if doc["kind"] == "Pod":
        return doc["metadata"].get("labels") or {}
    if doc["kind"] == "CronJob":
        spec = spec["jobTemplate"]["spec"]
    elif doc["kind"] not in ("Deployment", "StatefulSet", "DaemonSet", "Job"):
        return None
    return spec["template"]["metadata"].get("labels") or {}


def _selector(doc: dict[str, Any]) -> dict[str, Any]:
    spec = doc.get("spec", {})
    if doc["kind"] == "Service":
        return {"matchLabels": spec.get("selector") or {}}
    if doc["kind"] == "NetworkPolicy":
        return spec.get("podSelector") or {}
    return spec.get("selector") or {}


def check_server(docs: list[dict[str, Any]], name: str = NAME) -> dict[str, Any]:
    """The server's pod: pinned, quiet, locked down, holding the key alone. Its container."""
    pod = named(docs, "Deployment", name)["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False and pod["securityContext"]["runAsNonRoot"]
    (container,) = pod["containers"]
    assert container["image"].startswith("ghcr.io/huggingface/text-embeddings-inference@sha256:")
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    env = {e["name"]: e for e in container["env"]}
    # The server logs each request at info: warn drops that line, and no span adds its fields.
    assert env["LOG_LEVEL"]["value"] == "warn", env
    assert "--disable-spans" in container["args"] and "OTLP_ENDPOINT" not in env
    assert env["API_KEY"]["valueFrom"]["secretKeyRef"]["key"] == KEY
    assert container["resources"]["limits"]["nvidia.com/gpu"] == 1
    return container


def check_isolated(docs: list[dict[str, Any]], name: str = NAME) -> list[dict[str, Any]]:
    """Its pods apart from Loom's, reached by the web and workers pods alone. Its egress."""
    labels = named(docs, "Deployment", name)["spec"]["template"]["metadata"]["labels"]
    selecting = [
        f"{d['kind']}/{d['metadata']['name']}"
        for d in docs
        if d["kind"] in ("Service", "NetworkPolicy", "PodDisruptionBudget", "Deployment")
        and d["metadata"]["name"] != name
        and _selector(d)
        and _selects(_selector(d), labels)
    ]
    assert not selecting, f"select the pods of {name}: {selecting}"
    policy = named(docs, "NetworkPolicy", name)["spec"]
    (rule,) = policy["ingress"]
    (peer,) = rule["from"]
    callers = [named(docs, kind, name) for kind, name in CALLERS]
    for caller in callers:
        name = caller["metadata"]["name"]
        assert _selects(peer["podSelector"], _pod_labels(caller) or {}), f"{name} cannot reach it"
    # Every other pod of the release, and a caller's labels under another component or none.
    admitted = [
        f"{d['kind']}/{d['metadata']['name']}"
        for d in docs
        if d not in callers
        and (pod := _pod_labels(d)) is not None
        and _selects(peer["podSelector"], pod)
    ]
    assert not admitted, f"reach the content embedder: {admitted}"
    web = _pod_labels(callers[0]) or {}
    bare = {k: v for k, v in web.items() if k != "app.kubernetes.io/component"}
    assert not _selects(peer["podSelector"], bare)
    for other in (
        "hooks",
        "analytics-export",
        "test",
        "content-embedder",
        "content-embedder-previous",
    ):
        component = {**bare, "app.kubernetes.io/component": other}
        assert not _selects(peer["podSelector"], component), other
    assert rule["ports"] == [{"port": "embedder"}]
    return policy["egress"]


def check_callers(
    docs: list[dict[str, Any]],
    *,
    policy_on: bool,
    settings: dict[str, str] = SETTINGS,
    servers: tuple[str, ...] = (NAME,),
) -> None:
    """The web and workers pods get `settings`, and no other content setting, and with the
    policy reach each of `servers`."""
    for kind, name in CALLERS:
        pod = named(docs, kind, name)["spec"]["template"]["spec"]
        (loom,) = [c for c in pod["containers"] if c["name"] == "loom"]
        env = {e["name"]: e.get("value") for e in loom["env"]}
        content = {k: v for k, v in env.items() if k.startswith("LOOM_CONTENT_EMBEDDING_")}
        assert content == settings, env
    if policy_on:
        egress = named(docs, "NetworkPolicy", "loom")["spec"]["egress"]
        for server in servers:
            labels = named(docs, "Deployment", server)["spec"]["template"]["metadata"]["labels"]
            assert any(
                r["ports"] == [{"port": 8080}]
                and any(_selects(p.get("podSelector", {}), labels) for p in r["to"])
                for r in egress
            ), (server, egress)


def check_on(overlay: str) -> None:
    docs = render(*sets(*ON, "networkPolicy.enabled=true"), *DOWNLOAD, overlay=overlay)
    check_server(docs)
    assert check_isolated(docs) == [DOWNLOAD_EGRESS, DNS]
    check_callers(docs, policy_on=True)
    quiet = sets(
        *ON, "contentEmbedder.download.allowDns=false", "contentEmbedder.download.port=3128"
    )
    egress = check_isolated(render(*quiet, *DOWNLOAD, overlay=overlay))
    assert egress == [{"to": PEERS, "ports": [{"port": 3128, "protocol": "TCP"}]}], egress
    # A directory of the operator's volume: no egress at all, the directory its name.
    local = sets(*KEYED, *PG, "contentEmbedder.model=/models/embed-1024")
    local += ("--set-json", f"contentEmbedder.models.volume={json.dumps(VOLUME)}")
    docs = render(*local, overlay=overlay)
    container = check_server(docs)
    assert "--served-model-name=/models/embed-1024" in container["args"]
    assert not any(a.startswith("--revision") for a in container["args"])
    assert {"name": "models", "mountPath": "/models", "readOnly": True} in container["volumeMounts"]
    assert check_isolated(docs) == []


def check_previous(overlay: str) -> None:
    """The previous model's server, beside the embedder and alone with it off: its own name,
    the old model, one replica unless previous.replicaCount names more, and as locked down
    as the embedder."""
    on = (*sets(*ON, *PREVIOUS, "networkPolicy.enabled=true"), *DOWNLOAD)
    for args, servers, settings in (
        (on, (NAME, PREVIOUS_NAME), SETTINGS | PREVIOUS_SETTINGS),
        (
            (*on, *sets("contentEmbedder.enabled=false")),
            (PREVIOUS_NAME,),
            PREVIOUS_SETTINGS,
        ),
    ):
        docs = render(*args, overlay=overlay)
        container = check_server(docs, PREVIOUS_NAME)
        assert "--model-id=org/embed-older" in container["args"]
        assert f"--revision={OLD_REVISION}" in container["args"]
        assert f"--served-model-name=org/embed-older@{OLD_REVISION}" in container["args"]
        assert named(docs, "Deployment", PREVIOUS_NAME)["spec"]["replicas"] == 1
        for server in servers:
            assert check_isolated(docs, server) == [DOWNLOAD_EGRESS, DNS]
        check_callers(docs, policy_on=True, settings=settings, servers=servers)
        rendered = {d["metadata"]["name"] for d in docs if d["kind"] == "Deployment"}
        assert (NAME in rendered) == (NAME in servers), rendered
        if overlay == "values-kind.yaml":  # the EKS overlay's Secret is the operator's
            assert KEY in named(docs, "Secret", "loom")["data"]
    docs = render(*on, *sets("contentEmbedder.previous.replicaCount=3"), overlay=overlay)
    assert named(docs, "Deployment", PREVIOUS_NAME)["spec"]["replicas"] == 3
    assert named(docs, "Deployment", NAME)["spec"]["replicas"] == 1


def check_authority_routes() -> None:
    """The Postgres authority set through env, secrets.extra, extraEnv or settingsFile, with
    no postgres block, runs the embedder and, alone, the previous model's server as
    postgres.host does, and each value wins over the ones the pods read before it."""
    for route in AUTHORITY:
        docs = render(*sets(*KEYED, *HUB, *route, "networkPolicy.enabled=true"), *DOWNLOAD)
        check_server(docs)
        assert check_isolated(docs) == [DOWNLOAD_EGRESS, DNS], route
        check_callers(docs, policy_on=True)
        alone = sets(*PREVIOUS, EMBEDDER_KEY, *route, "networkPolicy.enabled=true")
        docs = render(*alone, *DOWNLOAD)
        check_server(docs, PREVIOUS_NAME)
        assert check_isolated(docs, PREVIOUS_NAME) == [DOWNLOAD_EGRESS, DNS], route
        check_callers(docs, policy_on=True, settings=PREVIOUS_SETTINGS, servers=(PREVIOUS_NAME,))
    # Each value wins over the one the pods read before it, set to clickhouse: the pods read
    # the settings file, secrets.extra, env, then extraEnv.
    for values in (
        (*SECRET_ROUTE, "settingsFile.storage_authority=clickhouse"),
        (*ENV_ROUTE, "secrets.extra.LOOM_STORAGE_AUTHORITY=clickhouse"),
        (*EXTRA_ENV_ROUTE, "env.LOOM_STORAGE_AUTHORITY=clickhouse"),
    ):
        check_server(render(*sets(*KEYED, *HUB, *values), *DOWNLOAD))
    # The EKS overlay's Secret is the operator's, which env wins over.
    docs = render(*sets(*KEYED, *HUB, *ENV_ROUTE), *DOWNLOAD, overlay="values-eks.yaml")
    check_server(docs)
    check_callers(docs, policy_on=False)


def check_off() -> None:
    docs = render()
    assert not [d for d in docs if d["metadata"]["name"] == NAME]
    for kind, name in CALLERS:
        pod = named(docs, kind, name)["spec"]["template"]["spec"]
        names = {e["name"] for c in pod["containers"] for e in c.get("env", [])}
        assert not names & (SETTINGS.keys() | PREVIOUS_SETTINGS.keys()), names
    assert KEY not in named(docs, "Secret", "loom").get("data", {})


def check_refusals() -> None:
    on = (*sets(*ON), *DOWNLOAD)
    refused("contentEmbedder.image.digest is required", *on, *sets("contentEmbedder.image.digest="))
    refused("contentEmbedder.model is required", *on, *sets("contentEmbedder.model="))
    refused("contentEmbedder.revision is required", *on, *sets("contentEmbedder.revision="))
    for moving in ("main", "v1.0", REVISION[:12], REVISION.upper()):
        refused("40-character commit id", *on, *sets(f"contentEmbedder.revision={moving}"))
    embedder_on = (*sets(*KEYED, *HUB), *DOWNLOAD)
    unknown = (
        "extraEnv[0].name=LOOM_STORAGE_AUTHORITY",
        "extraEnv[0].valueFrom.secretKeyRef.name=loom-authority",
        "extraEnv[0].valueFrom.secretKeyRef.key=authority",
    )
    for values in (
        (),
        ("env.LOOM_STORAGE_AUTHORITY=clickhouse",),
        # The pods take an extraEnv entry, which comes after the chart's own, over env.
        (*ENV_ROUTE, "extraEnv[0].name=LOOM_STORAGE_AUTHORITY", "extraEnv[0].value=clickhouse"),
        # A value the render cannot read, alone or over env.
        unknown,
        (*ENV_ROUTE, *unknown),
        # env wins over secrets.extra and the settings file, secrets.extra over the file.
        (*SECRET_ROUTE, "env.LOOM_STORAGE_AUTHORITY=clickhouse"),
        (*FILE_ROUTE, "env.LOOM_STORAGE_AUTHORITY=clickhouse"),
        (*FILE_ROUTE, "secrets.extra.LOOM_STORAGE_AUTHORITY=clickhouse"),
        # The settings file holds settingsFileWithPostgres only beside postgres.host.
        ("settingsFileWithPostgres.storage_authority=postgres",),
    ):
        refused(NEEDS_PG, *embedder_on, *sets(*values))
    # With existingSecret the chart renders no Secret, so secrets.extra reaches no pod.
    refused(NEEDS_PG_EXISTING_SECRET, *embedder_on, *sets(*SECRET_ROUTE), overlay="values-eks.yaml")
    refused("maxInputTokens is required", *on, *sets("contentEmbedder.maxInputTokens=0"))
    refused("at most maxBatchTokens", *on, *sets("contentEmbedder.maxInputTokens=32768"))
    refused("set contentEmbedder.download.to", *sets(*ON))
    refused("models.volume mounts none", *on, *sets("contentEmbedder.model=/models/m"))
    refused("a directory under /models", *on, *sets("contentEmbedder.model=/data/m"))
    refused("needs secrets.contentEmbedderKey", *on, *sets("secrets.contentEmbedderKey="))
    refused("at least 16 characters", *on, *sets("secrets.contentEmbedderKey=short"))
    refused("must not admit 0.0.0.0/0", *sets(*ON), "--set-json",
            'contentEmbedder.download.to=[{"ipBlock":{"cidr":"0.0.0.0/0"}}]')  # fmt: skip
    refused("the chart sets it", *on, *sets("contentEmbedder.env.LOG_LEVEL=info"))
    for name in (*SETTINGS, KEY):
        refused(f"set {name} through", *on, *sets(f"env.{name}=x"))
        refused(f"set {name} through", *on, *sets(f"secrets.extra.{name}=x"))
        refused(f"set {name} through", *on, *sets(f"extraEnv[0].name={name}"))
    refused("not settingsFile", *on, *sets("settingsFile.content_embedding_model=x"))
    previous = (*on, *sets(*PREVIOUS))
    refused("names the model contentEmbedder serves", *on,
            *sets("contentEmbedder.previous.model=org/embed-1024",
                  f"contentEmbedder.previous.revision={REVISION}"))  # fmt: skip
    refused("previous.revision must be a 40-character", *previous,
            *sets("contentEmbedder.previous.revision=main"))  # fmt: skip
    refused("previous.revision is required", *previous,
            *sets("contentEmbedder.previous.revision="))  # fmt: skip
    refused("previous.model is a hub id", *sets(*ON, *PREVIOUS,
            "contentEmbedder.model=/models/m"), "--set-json",
            f"contentEmbedder.models.volume={json.dumps(VOLUME)}")  # fmt: skip
    refused("previous.replicaCount must be at least 1", *previous,
            *sets("contentEmbedder.previous.replicaCount=0"))  # fmt: skip
    refused(NEEDS_PG, *sets(*PREVIOUS, EMBEDDER_KEY))
    refused("needs secrets.contentEmbedderKey", *sets(*PG, *PREVIOUS), *DOWNLOAD)
    for name in PREVIOUS_SETTINGS:
        refused(f"set {name} through", *previous, *sets(f"env.{name}=x"))
        refused(f"set {name} through", *previous, *sets(f"extraEnv[0].name={name}"))


def main() -> None:
    for overlay in ("values-kind.yaml", "values-eks.yaml"):
        check_on(overlay)
        check_previous(overlay)
    check_authority_routes()
    check_off()
    check_refusals()


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        print(f"content embedder: {e}", file=sys.stderr)
        sys.exit(1)
    print("content embedder: pinned, quiet and reached only by the web and workers pods")
