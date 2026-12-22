#!/usr/bin/env python3
"""Render the chart with the sealing root set and unset, and check where it goes: the
release Secret and every hook Secret carry `LOOM_SEALING_SECRET` and
`LOOM_SEALING_SECRET_PREVIOUS` exactly when `secrets.sealingSecret` and
`secrets.sealingSecretPrevious` are set; a short root, a root set through another route
or beside `secrets.existingSecret` fails the render; a changed root rolls the pods; and
the post-upgrade reseal Job's command runs `loom secrets reseal` when any root other than
the signing root is set, retries an exit 2, ends successfully on an exit 3 and fails on
any other failure. The command runs under `sh` with a stub `loom` on PATH.

    python -m scripts.gates.helm_sealing

Needs `helm` and `sh` on PATH and PyYAML.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from scripts.gates.helm_metadata_egress import CHART, REQUIRED, render, sets

ROOT_A = "a" * 32
ROOT_B = "b" * 40
KEYS = ("LOOM_SEALING_SECRET", "LOOM_SEALING_SECRET_PREVIOUS")
# The env names whose presence starts the reseal.
ROOT_NAMES = (
    "LOOM_JWT_SECRET_PREVIOUS",
    "LOOM_SEALING_SECRET",
    "LOOM_SEALING_SECRET_PREVIOUS",
    "LOOM_SEALING_KMS_KEY",
)
ROLLED = ("Deployment/loom", "StatefulSet/loom-workers")


def _refused(*args: str) -> str:
    done = subprocess.run(
        ["helm", "template", "loom", str(CHART), *sets(*REQUIRED), *args],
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


def reseal_command(docs: list[dict[str, Any]]) -> str:
    """The post-upgrade reseal Job's shell command."""
    job = _objects(docs)["Job/loom-reseal"]
    container = job["spec"]["template"]["spec"]["containers"][0]
    shell, flag, command = container["command"]
    assert (shell, flag) == ("sh", "-c"), container["command"]
    return str(command)


def check_the_secrets_carry_each_root_set() -> None:
    # The publish hook renders only with a new publish token.
    hooks = ("loom", "loom-publish", "loom-reseal", "loom-rollback-check")
    publish = sets("mustMatchChange.publish=t1")
    unset = _secrets(render(*publish))
    carriers = sorted(n for n, keys in unset.items() if set(KEYS) & set(keys))
    assert not carriers, f"no sealing root set, yet {carriers} carry one"
    for value, key in (("sealingSecret", KEYS[0]), ("sealingSecretPrevious", KEYS[1])):
        found = _secrets(render(*publish, *sets(f"secrets.{value}={ROOT_A}")))
        for name in hooks:
            assert name in found, f"no Secret {name} in the render"
            assert key in found[name], f"secrets.{value} set, yet Secret {name} lacks {key}"
        other = KEYS[1 - KEYS.index(key)]
        assert not any(other in keys for keys in found.values()), f"{value} set {other}"
    print("sealing roots: the release and hook Secrets carry each root set")


def check_the_refusals() -> None:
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
    print("sealing roots: a short root and every other route are refused")


def check_a_changed_root_rolls_the_pods() -> None:
    workers = sets("workers.enabled=true")
    before = render(*workers, *sets(f"secrets.sealingSecret={ROOT_A}"))
    after = render(*workers, *sets(f"secrets.sealingSecret={ROOT_B}"))
    unset = render(*workers)
    for name in ROLLED:
        assert _checksum(before, name) != _checksum(after, name), f"{name} does not roll"
        assert _checksum(unset, name) != _checksum(before, name), f"{name}: set rolls nothing"
    previous = render(*workers, *sets(f"secrets.sealingSecretPrevious={ROOT_A}"))
    assert _checksum(previous, ROLLED[0]) != _checksum(unset, ROLLED[0])
    print("sealing roots: a changed root rolls the Deployment and the workers")


def _run(command: str, env: dict[str, str], exits: list[int]) -> tuple[int, list[str]]:
    """`command` under sh with a stub `loom` that exits each of `exits` in turn and logs
    its arguments, and a `sleep` that returns at once."""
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
        done = subprocess.run(["sh", "-c", command], env=run_env, timeout=30, check=False)
        calls = log.read_text().splitlines() if log.exists() else []
        return done.returncode, calls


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


def main() -> None:
    check_the_secrets_carry_each_root_set()
    check_the_refusals()
    check_a_changed_root_rolls_the_pods()
    check_the_reseal_command()
    print("Helm sealing root contract passed")


if __name__ == "__main__":
    main()
