#!/usr/bin/env python3
"""Render the chart with the sealing root set and unset, and check where it goes: the
release Secret and every hook Secret carry `LOOM_SEALING_SECRET` and
`LOOM_SEALING_SECRET_PREVIOUS` exactly when `secrets.sealingSecret` and
`secrets.sealingSecretPrevious` are set; a render without the root fails unless a key
manager's wrapped root or `secrets.existingSecret` stands in for it; a short root, a root
set through another route or beside `secrets.existingSecret` fails the render; a changed
root rolls the pods; the post-upgrade reseal Job's command runs `loom secrets reseal` when
a sealing root is set, retries an exit 2, ends successfully on an exit 3 and fails on any
other failure; and the pre-upgrade sealing-check Job, on every upgrade and ahead of the
publish Job, refuses the upgrade whenever `loom secrets reseal --check-open` fails, naming
the release `install.sh` names when a stored value does not open and pointing at the check's
output when it could not run, and Argo CD, which would run it before a first sync too, skips
it; its deadline is `sealingCheck.activeDeadlineSeconds`, and every other hook Job keeps
600 seconds. The commands run under `sh` with a stub `loom` on PATH.

    python -m scripts.gates.helm_sealing

Needs `helm` and `sh` on PATH and PyYAML.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from scripts.gates.helm_metadata_egress import CHART, render, required, sets

ROOT = Path(__file__).resolve().parents[2]
ROOT_A = "a" * 32
ROOT_B = "b" * 40
KEYS = ("LOOM_SEALING_SECRET", "LOOM_SEALING_SECRET_PREVIOUS")
# The env names whose presence starts the reseal.
ROOT_NAMES = ("LOOM_SEALING_SECRET", "LOOM_SEALING_SECRET_PREVIOUS", "LOOM_SEALING_KMS_KEY")
ROLLED = ("Deployment/loom", "StatefulSet/loom-workers")
ARGO_HOOK = "argocd.argoproj.io/hook"
# A render whose sealing root is a key manager's wrapped one, so no Secret holds the root.
KMS = ("secrets.sealingSecret=", "secrets.extra.LOOM_SEALING_KMS_KEY=wrapped")
REQUIRED_ROOT = (
    "secrets.sealingSecret is required (or secrets.extra.LOOM_SEALING_KMS_KEY, or "
    "secrets.existingSecret): stored credentials open only under the sealing root"
)
# What the sealing check prints when a stored value does not open (exit 1), and when it
# could not run (any other exit).
REFUSAL = (
    "This release opens stored credentials only under the sealing root, and the values "
    "above do not open under it. Enter again each value named above, or: from a release "
    "older than Loom {release}, upgrade to Loom {release} first with secrets.sealingSecret "
    "set (or LOOM_SEALING_SECRET in secrets.existingSecret) and let its post-upgrade reseal "
    "finish (`loom secrets reseal` in one of its pods runs it again); from Loom {release} or "
    "later, set the root that sealed them as secrets.sealingSecretPrevious (or "
    "LOOM_SEALING_SECRET_PREVIOUS in secrets.existingSecret), which this release opens and "
    "its post-upgrade reseal moves them from, or run `loom secrets reseal` in a pod of the "
    "running release, which moves those it opens. Then upgrade again. Nothing was changed."
)
NOT_RUN = (
    "The sealing check could not run: see its output above. Fix what it names, then "
    "upgrade again. Nothing was changed."
)


def _refused(*args: str) -> str:
    done = subprocess.run(
        ["helm", "template", "loom", str(CHART), *required(*args), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode != 0, f"helm template {' '.join(args)} rendered"
    return done.stderr


def _secrets(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Every Secret's keys, by name: `data` and `stringData` alike."""
    return {
        d["metadata"]["name"]: {**(d.get("data") or {}), **(d.get("stringData") or {})}
        for d in docs
        if d["kind"] == "Secret"
    }


def _objects(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in docs}


def _checksum(docs: list[dict[str, Any]], name: str) -> str:
    annotations = _objects(docs)[name]["spec"]["template"]["metadata"]["annotations"]
    return str(annotations["checksum/secret"])


def _command(docs: list[dict[str, Any]], job: str) -> str:
    """A Job's shell command."""
    container = _objects(docs)[f"Job/{job}"]["spec"]["template"]["spec"]["containers"][0]
    shell, flag, command = container["command"]
    assert (shell, flag) == ("sh", "-c"), container["command"]
    return str(command)


def reseal_command(docs: list[dict[str, Any]]) -> str:
    """The post-upgrade reseal Job's shell command."""
    return _command(docs, "loom-reseal")


def check_the_secrets_carry_each_root_set() -> None:
    # The publish hook renders only with a new publish token.
    hooks = ("loom", "loom-publish", "loom-reseal", "loom-rollback-check", "loom-sealing-check")
    publish = sets("mustMatchChange.publish=t1")
    unset = _secrets(render(*publish, *sets(*KMS)))
    carriers = sorted(n for n, keys in unset.items() if set(KEYS) & set(keys))
    assert not carriers, f"no sealing root set, yet {carriers} carry one"
    previous = sets(*KMS, f"secrets.sealingSecretPrevious={ROOT_A}")
    for args, key in ((sets(f"secrets.sealingSecret={ROOT_A}"), KEYS[0]), (previous, KEYS[1])):
        found = _secrets(render(*publish, *args))
        for name in hooks:
            assert name in found, f"no Secret {name} in the render"
            assert key in found[name], f"{args} set, yet Secret {name} lacks {key}"
        other = KEYS[1 - KEYS.index(key)]
        assert not any(other in keys for keys in found.values()), f"{args} set {other}"
    print("sealing roots: the release and hook Secrets carry each root set")


def check_the_refusals() -> None:
    # A key manager's wrapped root set empty is no root either.
    no_root = "secrets.sealingSecret="
    for unset in ((no_root,), (no_root, "secrets.extra.LOOM_SEALING_KMS_KEY=")):
        missing = _refused(*sets(*unset))
        assert REQUIRED_ROOT in missing, missing
    render(*sets(*KMS))
    render(*sets("secrets.existingSecret=ci-secret"))
    short = _refused(*sets("secrets.sealingSecret=" + "a" * 31))
    assert "secrets.sealingSecret must be at least 32 characters" in short, short
    for route, name, through in (
        ("secrets.extra", "LOOM_SEALING_SECRET", "secrets.sealingSecret"),
        ("env", "LOOM_SEALING_SECRET_PREVIOUS", "secrets.sealingSecretPrevious"),
    ):
        text = _refused(*sets(f"{route}.{name}=x"))
        assert f"set {name} through {through}" in text, text
    for value, key in (("sealingSecret", KEYS[0]), ("sealingSecretPrevious", KEYS[1])):
        text = _refused(*sets("secrets.existingSecret=ci-secret", f"secrets.{value}={ROOT_A}"))
        expected = f"with secrets.existingSecret, put {key} in that Secret, not secrets.{value}"
        assert expected in text, text
    print("sealing roots: a missing or short root and every other route are refused")


def check_a_changed_root_rolls_the_pods() -> None:
    workers = sets("workers.enabled=true")
    before = render(*workers, *sets(f"secrets.sealingSecret={ROOT_A}"))
    after = render(*workers, *sets(f"secrets.sealingSecret={ROOT_B}"))
    unset = render(*workers, *sets(*KMS))
    for name in ROLLED:
        assert _checksum(before, name) != _checksum(after, name), f"{name} does not roll"
        assert _checksum(unset, name) != _checksum(before, name), f"{name}: set rolls nothing"
    previous = render(*workers, *sets(*KMS, f"secrets.sealingSecretPrevious={ROOT_A}"))
    assert _checksum(previous, ROLLED[0]) != _checksum(unset, ROLLED[0])
    print("sealing roots: a changed root rolls the Deployment and the workers")


def _run(command: str, env: dict[str, str], exits: list[int]) -> tuple[int, list[str]]:
    """`command` under sh with a stub `loom` that exits each of `exits` in turn and logs
    its arguments, and a `sleep` that returns at once."""
    rc, calls, _ = _run_err(command, env, exits)
    return rc, calls


def _run_err(command: str, env: dict[str, str], exits: list[int]) -> tuple[int, list[str], str]:
    """`_run`, with what the command wrote to stderr."""
    with tempfile.TemporaryDirectory(prefix="loom-helm-sealing-") as directory:
        bin_dir = Path(directory)
        log = bin_dir / "calls"
        (bin_dir / "exits").write_text("\n".join(map(str, exits)) + "\n")
        stub = bin_dir / "loom"
        stub.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{log}"\n'
            f'rc=$(head -n 1 "{bin_dir}/exits")\n'
            f'tail -n +2 "{bin_dir}/exits" > "{bin_dir}/rest" && mv "{bin_dir}/rest" '
            f'"{bin_dir}/exits"\n'
            'exit "${rc:-0}"\n'
        )
        sleep = bin_dir / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        for path in (stub, sleep):
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        clean = {k: v for k, v in os.environ.items() if k not in ROOT_NAMES}
        run_env = {**clean, **env, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
        done = subprocess.run(
            ["sh", "-c", command],
            env=run_env,
            timeout=30,
            check=False,
            stderr=subprocess.PIPE,
            text=True,
        )
        calls = log.read_text().splitlines() if log.exists() else []
        return done.returncode, calls, done.stderr


def check_the_reseal_command() -> None:
    command = reseal_command(render())
    rc, calls = _run(command, {}, [0])
    assert (rc, calls) == (0, []), (rc, calls)
    for name in ("LOOM_SEALING_SECRET_PREVIOUS", "LOOM_SEALING_SECRET"):
        rc, calls = _run(command, {name: ROOT_A}, [0])
        assert (rc, calls) == (0, ["secrets reseal"]), (name, rc, calls)
    env = {"LOOM_SEALING_SECRET": ROOT_A}
    assert _run(command, env, [2, 2, 0]) == (0, ["secrets reseal"] * 3)
    assert _run(command, env, [3]) == (0, ["secrets reseal"])
    assert _run(command, env, [1]) == (1, ["secrets reseal"])
    print("sealing roots: the reseal Job retries exit 2, ends on exit 3, fails otherwise")


def sealing_release() -> str:
    """The release the chart's refusal names; fails unless install.sh names the same."""
    helpers = (CHART / "templates" / "_helpers.tpl").read_text()
    chart = re.search(r'define "loom\.sealingRelease" -}}([^{]+){{', helpers)
    installer = re.search(r"^\s*SEALING_RELEASE=(\S+)$", (ROOT / "install.sh").read_text(), re.M)
    assert chart and installer, "no sealing release in the chart or in install.sh"
    assert chart.group(1) == installer.group(1), (chart.group(1), installer.group(1))
    return chart.group(1)


def _deadlines(docs: list[dict[str, Any]]) -> dict[str, int]:
    """Each hook Job's activeDeadlineSeconds, by name."""
    return {
        d["metadata"]["name"]: int(d["spec"]["activeDeadlineSeconds"])
        for d in docs
        if d["kind"] == "Job" and "helm.sh/hook" in (d["metadata"].get("annotations") or {})
    }


def _hook(docs: list[dict[str, Any]], job: str) -> tuple[str, int, int]:
    meta = _objects(docs)[f"Job/{job}"]
    annotations = meta["metadata"]["annotations"]
    return (
        str(annotations["helm.sh/hook"]),
        int(annotations["helm.sh/hook-weight"]),
        int(meta["spec"]["backoffLimit"]),
    )


def check_the_sealing_check_hook() -> None:
    upgrade = ("--is-upgrade",)
    publishing = render(*upgrade, *sets("mustMatchChange.publish=t1"))
    hook, weight, backoff = _hook(publishing, "loom-sealing-check")
    assert (hook, backoff) == ("pre-upgrade", 0), (hook, backoff)
    publish_hook, publish_weight, _ = _hook(publishing, "loom-publish")
    assert publish_hook == "pre-upgrade" and weight < publish_weight, (weight, publish_weight)
    plain = render(*upgrade)
    assert "Job/loom-publish" not in _objects(plain)
    assert _hook(plain, "loom-sealing-check") == (hook, weight, backoff)
    command = _command(plain, "loom-sealing-check")
    # Exit 1 names stored values; exit 2 (no sealing root, a key manager that did not
    # answer) and any other failure say the check did not run.
    refusal = REFUSAL.format(release=sealing_release())
    for exit_code, text in ((1, refusal), (2, NOT_RUN), (127, NOT_RUN)):
        rc, calls, err = _run_err(command, {}, [exit_code])
        assert (rc, calls) == (1, ["secrets reseal --check-open"]), (exit_code, rc, calls)
        assert err.strip() == text, (exit_code, err)
    rc, calls, err = _run_err(command, {}, [0])
    assert (rc, calls, err) == (0, ["secrets reseal --check-open"], ""), (rc, calls, err)
    # Argo CD reads its own hook annotation in place of Helm's: the Job and the Secret and
    # ConfigMap it reads are never applied there, and every other hook keeps Helm's.
    name = "loom-sealing-check"
    for docs in (publishing, plain):
        skipped = {
            f"{d['kind']}/{d['metadata']['name']}"
            for d in docs
            if (d["metadata"].get("annotations") or {}).get(ARGO_HOOK) == "Skip"
        }
        assert skipped == {f"Job/{name}", f"Secret/{name}", f"ConfigMap/{name}"}, skipped
    # It reads every stored value, so its deadline is its own; the other hook Jobs keep theirs.
    deadline = "sealingCheck.activeDeadlineSeconds=3600"
    longer = _deadlines(render(*upgrade, *sets("mustMatchChange.publish=t1", deadline)))
    for docs in (publishing, plain):
        assert _deadlines(docs)[name] == 600, _deadlines(docs)
    assert longer.pop(name) == 3600 and set(longer.values()) == {600}, longer
    print(
        "sealing roots: the sealing-check Job runs before publish, refuses a failed check, "
        "is skipped by Argo CD and has a deadline of its own"
    )


def main() -> None:
    check_the_secrets_carry_each_root_set()
    check_the_refusals()
    check_a_changed_root_rolls_the_pods()
    check_the_reseal_command()
    check_the_sealing_check_hook()
    print("Helm sealing root contract passed")


if __name__ == "__main__":
    main()
