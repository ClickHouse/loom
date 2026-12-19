#!/usr/bin/env python3
"""Render the chart and check the workers StatefulSet: each workers pod keeps its cache
on a claim of its own, made from a template that never changes with the chart version
and deleted with the pod's ordinal or the StatefulSet; a publish rolls the pods one at a
time without a surge; the pods spread over zones and nodes, never strictly, and skip the
ownership walk on their claims. The web pods keep their cache as `cache` says, a leftover
`workers.cache` is refused, and the EKS overlay runs two Guaranteed workers pods with or
without Postgres. Under the Postgres authority a single workers pod forms no cell of entry
shards (`LOOM_CODE_SHARD_FORMING_S` 0) unless `env`, `extraEnv`, `secrets.extra` or
`settingsFile` sets it.

    python -m scripts.gates.helm_workers

Needs `helm` on PATH and PyYAML.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from scripts.gates.helm_metadata_egress import CHART, REQUIRED, sets

EKS = ("-f", str(CHART / "values-eks.yaml"))
CLOUD = (*EKS, "-f", str(CHART / "values-clickhouse-cloud.yaml"))
KIND = ("-f", str(CHART / "values-kind.yaml"))
WORKERS = sets("workers.enabled=true")
SELECTOR = {"app.kubernetes.io/name": "loom", "app.kubernetes.io/instance": "loom"}
POD_LABELS = {**SELECTOR, "app.kubernetes.io/component": "workers"}
PUBLISHED = "loom.clickhouse.com/published"
CLAIM_REFUSAL = "workers.cache is replaced by workers.claim (storageClassName, size)"
FORMING = "LOOM_CODE_SHARD_FORMING_S"


def template(*args: str, chart: Path = CHART) -> subprocess.CompletedProcess[str]:
    cmd = ["helm", "template", "loom", str(chart), *sets(*REQUIRED), *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def render(*args: str, chart: Path = CHART) -> list[dict[str, Any]]:
    done = template(*args, chart=chart)
    assert done.returncode == 0, f"helm template {' '.join(args)}: {done.stderr}"
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def objects(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in docs}


def workers(docs: list[dict[str, Any]], name: str = "loom-workers") -> dict[str, Any]:
    found = objects(docs)
    assert f"Deployment/{name}" not in found, "the workers still render as a Deployment"
    assert f"StatefulSet/{name}" in found, f"no StatefulSet/{name} in {sorted(found)}"
    return found[f"StatefulSet/{name}"]


def loom_container(pod: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in pod["spec"]["containers"] if c["name"] == "loom")


def refused(want: str, *args: str) -> None:
    done = template(*args)
    assert done.returncode != 0, f"the chart accepted {args}"
    assert want in done.stderr, f"unexpected refusal for {args}: {done.stderr}"


def check_statefulset(docs: list[dict[str, Any]]) -> None:
    sts = workers(docs)
    spec = sts["spec"]
    assert spec["selector"] == {"matchLabels": POD_LABELS}, spec["selector"]
    service = objects(docs)[f"Service/{spec['serviceName']}"]
    assert spec["serviceName"] == sts["metadata"]["name"], spec["serviceName"]
    assert service["spec"] == {"clusterIP": "None", "selector": POD_LABELS}, service["spec"]
    assert spec["podManagementPolicy"] == "Parallel", spec.get("podManagementPolicy")
    assert spec["updateStrategy"] == {"type": "RollingUpdate"}, spec.get("updateStrategy")
    assert spec["persistentVolumeClaimRetentionPolicy"] == {
        "whenScaled": "Delete",
        "whenDeleted": "Delete",
    }, spec.get("persistentVolumeClaimRetentionPolicy")
    for gone in ("strategy", "progressDeadlineSeconds"):
        assert gone not in spec, f"the StatefulSet carries {gone}"
    assert "maxSurge" not in yaml.safe_dump(spec)
    pod = spec["template"]
    constraints = pod["spec"]["topologySpreadConstraints"]
    assert not [c for c in constraints if "matchLabelKeys" in c], constraints
    by_key = {c["topologyKey"]: c for c in constraints}
    zone, node = by_key["topology.kubernetes.io/zone"], by_key["kubernetes.io/hostname"]
    assert (zone["maxSkew"], zone["whenUnsatisfiable"]) == (1, "ScheduleAnyway"), zone
    for constraint in (zone, node):
        assert constraint["labelSelector"] == {"matchLabels": POD_LABELS}, constraint
    for key, value in POD_LABELS.items():
        assert pod["metadata"]["labels"][key] == value, pod["metadata"]["labels"]
    check_claim(sts)


def check_spread_never_blocks() -> None:
    """The workers take the skews from values but always schedule anyway: a bound claim
    fixes its pod's zone, and a strict spread would leave the pod Pending."""
    strict = sets(
        "workers.enabled=true",
        "topologySpread.whenUnsatisfiable=DoNotSchedule",
        "topologySpread.zoneSkew=2",
        "topologySpread.nodeSkew=3",
    )
    docs = render(*strict)
    pod = workers(docs)["spec"]["template"]["spec"]
    by_key = {c["topologyKey"]: c for c in pod["topologySpreadConstraints"]}
    zone, node = by_key["topology.kubernetes.io/zone"], by_key["kubernetes.io/hostname"]
    assert (zone["maxSkew"], zone["whenUnsatisfiable"]) == (2, "ScheduleAnyway"), zone
    assert (node["maxSkew"], node["whenUnsatisfiable"]) == (3, "ScheduleAnyway"), node
    web = objects(docs)["Deployment/loom"]["spec"]["template"]["spec"]
    for constraint in web["topologySpreadConstraints"]:
        assert constraint["whenUnsatisfiable"] == "DoNotSchedule", constraint


def check_claim(
    sts: dict[str, Any],
    size: str = "100Gi",
    storage_class: str = "",
    labels: dict[str, str] = POD_LABELS,
) -> None:
    (claim,) = sts["spec"]["volumeClaimTemplates"]
    assert claim["metadata"] == {"name": "cache", "labels": labels}, claim["metadata"]
    spec = claim["spec"]
    assert spec["accessModes"] == ["ReadWriteOnce"], spec
    assert spec["resources"] == {"requests": {"storage": size}}, spec
    assert spec.get("storageClassName", "") == storage_class, spec
    assert "dataSource" not in spec and "dataSourceRef" not in spec, spec
    pod = sts["spec"]["template"]["spec"]
    assert "cache" not in {v["name"] for v in pod["volumes"]}, pod["volumes"]
    mounts = {m["name"]: m["mountPath"] for m in loom_container({"spec": pod})["volumeMounts"]}
    assert mounts["cache"] == "/app/var", mounts


def check_fs_group(docs: list[dict[str, Any]], what: str) -> None:
    context = workers(docs)["spec"]["template"]["spec"]["securityContext"]
    assert context["fsGroup"] == 999, (what, context)
    assert context["fsGroupChangePolicy"] == "OnRootMismatch", (what, context)


def check_claim_template_is_stable() -> None:
    """The claim template is immutable: no pod label, annotation or chart version in it."""
    labelled = sets("workers.enabled=true", "podLabels.team=search", "podAnnotations.owner=search")
    want = workers(render(*labelled))["spec"]["volumeClaimTemplates"]
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(tmp) / "loom"
        shutil.copytree(CHART, chart)
        meta = yaml.safe_load((chart / "Chart.yaml").read_text())
        meta.update(version="99.0.0", appVersion="99.0.0")
        (chart / "Chart.yaml").write_text(yaml.safe_dump(meta))
        bumped = workers(render(*labelled, chart=chart))["spec"]["volumeClaimTemplates"]
    assert bumped == want, (want, bumped)
    check_claim(workers(render(*labelled)))


def check_publish_adds_no_surge() -> None:
    # The token reaches the pods on an upgrade only.
    plain = workers(render("--is-upgrade", *WORKERS))
    published = workers(render("--is-upgrade", *WORKERS, *sets("mustMatchChange.publish=ci")))
    annotations = published["spec"]["template"]["metadata"]["annotations"]
    assert annotations.pop(PUBLISHED) == "ci", annotations
    assert published["spec"] == plain["spec"], "a publish changes the StatefulSet's spec"


def check_long_name() -> None:
    docs = render(*WORKERS, *sets("fullnameOverride=" + "x" * 63))
    (sts,) = [d for d in docs if d["kind"] == "StatefulSet"]
    name = sts["metadata"]["name"]
    assert len(name) <= 52 and name.endswith("-workers"), name
    assert f"Service/{name}" in objects(docs) and sts["spec"]["serviceName"] == name, name


def check_web_cache_unchanged() -> None:
    """With the workers off, the web pods' volumes and storage request are as `cache` says."""
    docs = render(*sets("workers.enabled=false", "workers.replicaCount=2"))
    found = objects(docs)
    for name in ("StatefulSet/loom-workers", "Service/loom-workers"):
        assert name not in found, name
    assert "PodDisruptionBudget/loom-workers" not in found
    web = found["Deployment/loom"]["spec"]["template"]
    volumes = {v["name"]: v for v in web["spec"]["volumes"]}
    assert volumes["tmp"] == {"name": "tmp", "emptyDir": {"sizeLimit": "4Gi"}}, volumes["tmp"]
    assert volumes["runtime"] == {
        "name": "runtime",
        "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"},
    }, volumes["runtime"]
    assert volumes["cache"] == {"name": "cache", "emptyDir": {"sizeLimit": "20Gi"}}
    requests = loom_container(web)["resources"]["requests"]
    assert requests["ephemeral-storage"] == "24Gi", requests

    source = '{"apiGroup":"snapshot.storage.k8s.io","kind":"VolumeSnapshot","name":"warm"}'
    docs = render(
        *sets("cache.volume=ephemeral", "cache.ephemeral.storageClassName=fast"),
        "--set-json",
        f"cache.ephemeral.dataSourceRef={source}",
    )
    web = objects(docs)["Deployment/loom"]["spec"]["template"]
    volumes = {v["name"]: v for v in web["spec"]["volumes"]}
    assert volumes["cache"] == {
        "name": "cache",
        "ephemeral": {
            "volumeClaimTemplate": {
                "metadata": {"labels": SELECTOR},
                "spec": {
                    "accessModes": ["ReadWriteOnce"],
                    "storageClassName": "fast",
                    "dataSourceRef": {
                        "apiGroup": "snapshot.storage.k8s.io",
                        "kind": "VolumeSnapshot",
                        "name": "warm",
                    },
                    "resources": {"requests": {"storage": "50Gi"}},
                },
            }
        },
    }, volumes["cache"]
    requests = loom_container(web)["resources"]["requests"]
    assert requests["ephemeral-storage"] == "4Gi", requests


def check_pdb() -> None:
    found = objects(render(*sets("workers.enabled=true", "workers.replicaCount=2")))
    pdb = found["PodDisruptionBudget/loom-workers"]["spec"]
    labels = found["StatefulSet/loom-workers"]["spec"]["template"]["metadata"]["labels"]
    match = pdb["selector"]["matchLabels"]
    assert all(labels.get(k) == v for k, v in match.items()), (match, labels)
    web = found["Deployment/loom"]["spec"]["template"]["metadata"]["labels"]
    assert not all(web.get(k) == v for k, v in match.items()), (match, web)


def check_hosted() -> None:
    """The EKS overlay, ClickHouse only or under the Postgres one, runs two Guaranteed pods."""
    for overlays in (EKS, CLOUD):
        sts = workers(render(*overlays))
        assert sts["spec"]["replicas"] == 2, (overlays, sts["spec"]["replicas"])
        resources = loom_container(sts["spec"]["template"])["resources"]
        guaranteed = {"cpu": "13", "memory": "64Gi"}
        assert resources["limits"] == guaranteed, (overlays, resources)
        assert resources["requests"] == {**guaranteed, "ephemeral-storage": "4Gi"}, resources
        check_claim(sts, size="1Ti", storage_class="gp3")
    check_claim(workers(render(*KIND, *WORKERS)), size="10Gi")


def check_single_pod_forms_no_cell() -> None:
    """Under the Postgres authority one workers pod gets the forming window 0, so it clones
    before it runs; two pods, a ClickHouse-only pod and a value in `env`, `extraEnv`,
    `secrets.extra` or `settingsFile` get no entry from the chart."""

    def forming(*args: str) -> list[str]:
        env = loom_container(workers(render(*args))["spec"]["template"])["env"]
        return [str(e["value"]) for e in env if e["name"] == FORMING]

    one = (*CLOUD, *sets("workers.replicaCount=1"))
    assert forming(*one) == ["0"], forming(*one)
    assert forming(*CLOUD) == [], "two workers pods form a cell"
    assert forming(*WORKERS) == [], "ClickHouse-only has no entry shards"
    assert forming(*one, *sets(f"env.{FORMING}=60")) == ["60"]
    assert forming(*one, *sets("settingsFile.code_shard_forming_s=60")) == []
    assert forming(*one, *sets(f"secrets.extra.{FORMING}=60")) == []
    extra = sets(f"extraEnv[0].name={FORMING}", "extraEnv[0].value=60")
    assert forming(*one, *extra) == ["60"]


def groups(*items: dict[str, Any]) -> tuple[str, ...]:
    return ("--set-json", f"workers.groups={json.dumps(list(items))}")


def check_groups() -> None:
    """Each entry of `workers.groups` is a StatefulSet of its own that serves its shard
    groups, with its own replicas, image, env and repository list; the workers StatefulSet
    keeps its selector and its pods, and renders as it does with no group."""
    heavy = {
        "name": "heavy",
        "groups": ["heavy", "vllm"],
        "replicaCount": 2,
        "image": {"tag": "heavy-1"},
        "env": {"LOOM_CODE_INGEST_INTERVAL_SECONDS": "900"},
        "repos": [{"org": "o", "namespace": "code-a", "repo": "o/a", "shard_group": "vllm"}],
    }
    found = objects(render(*CLOUD, *groups(heavy, {"name": "solo"})))
    base = objects(render(*CLOUD))
    assert found["StatefulSet/loom-workers"] == base["StatefulSet/loom-workers"]
    sts = found["StatefulSet/loom-workers-heavy"]
    assert sts["spec"]["replicas"] == 2
    labels = {**POD_LABELS, "loom.clickhouse.com/workers-group": "heavy"}
    assert sts["spec"]["selector"]["matchLabels"] == labels, sts["spec"]["selector"]
    assert sts["spec"]["template"]["metadata"]["labels"] == labels
    pod = loom_container(sts["spec"]["template"])
    env = {e["name"]: e.get("value") for e in pod["env"]}
    names = [e["name"] for e in pod["env"]]
    assert len(names) == len(set(names)), "an env name twice"
    assert env["LOOM_CODE_SHARD_GROUPS"] == "heavy,vllm"
    assert env["LOOM_CODE_INGEST_INTERVAL_SECONDS"] == "900"
    assert json.loads(env["LOOM_CODE_REPOS_JSON"]) == heavy["repos"]
    assert pod["image"].endswith(":heavy-1"), pod["image"]
    assert FORMING not in env, "two pods form a cell"
    check_claim(sts, size="1Ti", storage_class="gp3", labels=labels)
    solo = loom_container(found["StatefulSet/loom-workers-solo"]["spec"]["template"])
    solo_env = {e["name"]: e.get("value") for e in solo["env"]}
    assert solo_env["LOOM_CODE_SHARD_GROUPS"] == "solo" and solo_env[FORMING] == "0"
    assert "LOOM_CODE_REPOS_JSON" not in solo_env
    assert "PodDisruptionBudget/loom-workers-heavy" in found
    assert "PodDisruptionBudget/loom-workers-solo" not in found
    for bad, message in (
        ({"name": "Bad Name"}, "must be 1 to 20 lower-case letters"),
        ({"name": "a", "groups": ["A/b"]}, "is not a shard group name"),
        ({"name": "a", "replicaCount": 0}, "must be at least 1"),
        ({"name": "a", "env": {"LOOM_CODE_SHARD_GROUPS": "x"}}, "is set by the chart"),
        ({"name": "a", "env": {"LOOM_JWT_SECRET": "x"}}, "is set by the chart"),
        ({"name": "a", "env": {"LOOM_OTEL_SERVICE_NAME": "x"}}, "is set by the chart"),
        ({"name": "a", "env": {"LOOM_TLS_CERT_FILE": "/x"}}, "is set by the chart"),
    ):
        refused(message, *CLOUD, *groups(bad))
    # A group that names only a repository keeps the release's digest.
    digest = "sha256:" + "a" * 64
    pinned = objects(
        render(
            *CLOUD,
            *sets(f"image.digest={digest}"),
            *groups({"name": "o", "image": {"repository": "mirror.example/loom"}}),
        )
    )
    image = loom_container(pinned["StatefulSet/loom-workers-o"]["spec"]["template"])["image"]
    assert image == f"mirror.example/loom@{digest}", image
    refused("is used twice", *CLOUD, *groups({"name": "a"}, {"name": "a"}))
    refused("needs workers.enabled", *groups({"name": "a"}))
    refused("existingClaim", *CLOUD, *sets("workers.claim.existingClaim=c"), *groups({"name": "a"}))


def check_group_env_cannot_override_what_the_chart_counts_or_set() -> None:
    """A group's env cannot override a connection size the budget counts (beside
    postgres.host), cannot hold `LOOM_CODE_REPOS_JSON` beside `repos`, replaces rather than
    repeats the defaults of the same name, and the names the objects render under cannot
    collide with the workers' or another group's."""
    budget = sets("postgres.host=pg.example", "postgres.connectionBudget=195", "webWorkers=2")
    for name in ("LOOM_PG_POOL_MAX_SIZE", "LOOM_PG_DEDICATED_MAX_SESSIONS", "LOOM_PG_DSN"):
        refused(
            "through postgres.* and workers.pg*",
            *CLOUD,
            *budget,
            *groups({"name": "heavy", "env": {name: "64"}}),
        )
    entry = {"org": "o", "namespace": "code-a", "repo": "o/a"}
    refused(
        "sets repos and env.LOOM_CODE_REPOS_JSON",
        *CLOUD,
        *groups({"name": "heavy", "repos": [entry], "env": {"LOOM_CODE_REPOS_JSON": "[]"}}),
    )
    own = {"LOOM_CODE_SHARD_FORMING_S": "60", "LOOM_CODE_SCIP_CLANG_JOBS": "9"}
    found = objects(
        render(*CLOUD, *sets("postgres.host=pg.example"), *groups({"name": "a", "env": own}))
    )
    pod = loom_container(found["StatefulSet/loom-workers-a"]["spec"]["template"])
    seen = [(e["name"], e.get("value")) for e in pod["env"]]
    for name, value in own.items():
        assert [v for n, v in seen if n == name] == [value], (name, seen)
    refused(
        "renders the name",
        *CLOUD,
        *sets(f"fullnameOverride={'z' * 36}-workers"),
        *groups({"name": "workers", "replicaCount": 2}),
    )


def selects(selector: dict[str, Any], labels: dict[str, str]) -> bool:
    """Whether a label selector (matchLabels and matchExpressions) selects `labels`."""
    if any(labels.get(k) != v for k, v in selector.get("matchLabels", {}).items()):
        return False
    for e in selector.get("matchExpressions", []):
        present, op = e["key"] in labels, e["operator"]
        value = labels.get(e["key"])
        ok = {
            "Exists": present,
            "DoesNotExist": not present,
            "In": value in e.get("values", []),
            "NotIn": value not in e.get("values", []),
        }[op]
        if not ok:
            return False
    return True


def check_group_repos_are_stamped() -> None:
    """A group's `repos` entry that names no shard group takes the group's own at render, so
    one list on every pod and a per-group list place alike; an entry that names another is
    refused, and so is an unnamed entry of a group that serves several."""
    entry = {"org": "o", "namespace": "code-a", "repo": "o/a"}

    def listed(*items: dict[str, Any], served: list[str] | None = None) -> list[dict[str, Any]]:
        group = {"name": "heavy", "repos": list(items), **({"groups": served} if served else {})}
        sts = objects(render(*CLOUD, *groups(group)))["StatefulSet/loom-workers-heavy"]
        env = {e["name"]: e.get("value") for e in loom_container(sts["spec"]["template"])["env"]}
        return json.loads(env["LOOM_CODE_REPOS_JSON"])

    assert listed(entry) == [{**entry, "shard_group": "heavy"}]
    assert listed({**entry, "shard_group": "heavy"}) == [{**entry, "shard_group": "heavy"}]
    two = listed(
        {**entry, "shard_group": "default"}, {**entry, "namespace": "b"}, served=["default"]
    )
    assert [e["shard_group"] for e in two] == ["default", "default"]
    assert (
        listed({**entry, "shard_group": "vllm"}, served=["heavy", "vllm"])[0]["shard_group"]
        == "vllm"
    )
    refused(
        "which this group does not serve",
        *CLOUD,
        *groups({"name": "heavy", "repos": [{**entry, "shard_group": "vllm"}]}),
    )
    refused(
        "which this group does not serve",
        *CLOUD,
        *groups({"name": "heavy", "repos": [{**entry, "shard_group": ""}]}),
    )
    refused(
        "needs its own shard_group",
        *CLOUD,
        *groups({"name": "heavy", "groups": ["heavy", "vllm"], "repos": [entry]}),
    )
    refused("must be an object", *CLOUD, *groups({"name": "heavy", "repos": ["o/a"]}))
    # the release's own list is untouched: its unnamed entries are the default group's
    release = json.dumps([entry])
    found = objects(
        render(*CLOUD, *groups({"name": "heavy"}), "--set-json", f"workers.extraEnv={release}")
    )
    assert "StatefulSet/loom-workers-heavy" in found


def check_default_alias_is_exact() -> None:
    """`default` is the default group by exact equality, never as a substring: a group
    serving `defaulted` serves it whole, an entry naming `ed` is refused, and an entry
    naming `default` on a pod that serves `default` renders with `default` stamped."""
    entry = {"org": "o", "namespace": "code-a", "repo": "o/a"}

    def env_of(group: dict[str, Any]) -> dict[str, str | None]:
        sts = objects(render(*CLOUD, *groups(group)))[f"StatefulSet/loom-workers-{group['name']}"]
        return {e["name"]: e.get("value") for e in loom_container(sts["spec"]["template"])["env"]}

    served = env_of({"name": "defaulted", "repos": [{**entry, "shard_group": "defaulted"}]})
    assert served["LOOM_CODE_SHARD_GROUPS"] == "defaulted"
    assert [e["shard_group"] for e in json.loads(served["LOOM_CODE_REPOS_JSON"])] == ["defaulted"]
    refused(
        "which this group does not serve",
        *CLOUD,
        *groups({"name": "defaulted", "repos": [{**entry, "shard_group": "ed"}]}),
    )
    named = env_of(
        {"name": "solo", "groups": ["default"], "repos": [{**entry, "shard_group": "default"}]}
    )
    assert named["LOOM_CODE_SHARD_GROUPS"] == "default"
    assert [e["shard_group"] for e in json.loads(named["LOOM_CODE_REPOS_JSON"])] == ["default"]


def check_main_workers_budget_ignores_group_pods() -> None:
    """The workers PodDisruptionBudget selects the workers pods and none of a group's:
    draining a group's pod does not spend the workers' one unavailable pod. With no group
    the budget is as it always was."""
    two = sets("workers.replicaCount=2")
    plain = objects(render(*CLOUD, *two))["PodDisruptionBudget/loom-workers"]
    assert "matchExpressions" not in plain["spec"]["selector"], plain["spec"]["selector"]
    found = objects(render(*CLOUD, *two, *groups({"name": "heavy", "replicaCount": 2})))
    main = found["PodDisruptionBudget/loom-workers"]["spec"]["selector"]
    own = found["PodDisruptionBudget/loom-workers-heavy"]["spec"]["selector"]
    main_pod = found["StatefulSet/loom-workers"]["spec"]["template"]["metadata"]["labels"]
    group_pod = found["StatefulSet/loom-workers-heavy"]["spec"]["template"]["metadata"]["labels"]
    assert selects(main, main_pod) and not selects(main, group_pod), (main, group_pod)
    assert selects(own, group_pod) and not selects(own, main_pod)
    # the workers StatefulSet's selector is immutable and stays as it was: its pods are
    # the ones it owns, and a controller adopts no pod another controller owns
    assert (
        found["StatefulSet/loom-workers"]["spec"]["selector"]
        == objects(render(*CLOUD, *two))["StatefulSet/loom-workers"]["spec"]["selector"]
    )


def main() -> None:
    check_statefulset(render(*WORKERS))
    for what, args in (
        ("defaults", WORKERS),
        ("kind", (*KIND, *WORKERS)),
        ("eks", EKS),
        ("cloud", CLOUD),
    ):
        check_fs_group(render(*args), what)
    check_claim_template_is_stable()
    fast = render(*WORKERS, *sets("workers.claim.storageClassName=fast"))
    check_claim(workers(fast), storage_class="fast")
    check_publish_adds_no_surge()
    check_long_name()
    for leftover in ("workers.cache.ephemeral.size=200Gi", "workers.cache.volume=emptyDir"):
        refused(CLAIM_REFUSAL, *sets("workers.enabled=true", leftover))
        refused(CLAIM_REFUSAL, *sets("workers.enabled=false", leftover))
        # The upgrade note's way out for values the release keeps.
        render(*sets("workers.enabled=true", leftover, "workers.cache=null"))
    refused("--reset-then-reuse-values", *WORKERS, *sets("workers.claim.size="))
    check_spread_never_blocks()
    check_web_cache_unchanged()
    check_pdb()
    check_hosted()
    check_single_pod_forms_no_cell()
    check_groups()
    check_group_repos_are_stamped()
    check_group_env_cannot_override_what_the_chart_counts_or_set()
    check_default_alias_is_exact()
    check_main_workers_budget_ignores_group_pods()
    print("workers: a StatefulSet with a claim per pod; web cache unchanged; refusals hold")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        sys.exit(f"workers: {e}")
