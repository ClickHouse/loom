"""The fault proxy (tests/integration/_fault_proxy.py) as a sidecar in a Loom pod of a test
cell, which the hosted fault gate drives (docs/operations/kubernetes.md, "Fault proxy").

    python -m scripts.gates.fault_proxy_sidecar

Standard library only, like the proxy: the image (deploy/fault-proxy/Dockerfile) holds
these two files. The chart's `faultProxy` block sets the environment:

FAULT_PROXY_GROUP          `ch` or `pg`, the sidecars the gate sets together
FAULT_PROXY_LISTEN_PORT    the loopback port Loom dials in place of the store
FAULT_PROXY_UPSTREAM       the store, `host:port`
FAULT_PROXY_TLS            `true`: open TLS to the store under its host name, checked
                           against FAULT_PROXY_CA_FILE or the system's roots
FAULT_PROXY_RESOLVER       `resolv.conf` (its first nameserver and its search list) or a
                           nameserver: look the store's name up in DNS at each dial, since
                           the pod's hosts file maps it to the pod itself
FAULT_PROXY_TOKEN_FILE     the bearer token each poll carries
FAULT_PROXY_POLL_URL       the gate's control endpoint, polled every second ("" for none)
POD_NAME                   this pod, as the gate names it

The sidecar can hold or cut a cell's store traffic, so it listens on loopback only and
takes its modes from its own poll of the gate alone. It refuses to start without a token.
It applies the gate's current mode before it relays its first byte, and goes back to
`pass` when the gate has not answered for POLL_GRACE_S, so a gate that stopped mid-fault
leaves no store traffic held; once the gate answers again it applies the gate's mode anew.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import sys
import time
import urllib.request
from typing import Any

from tests.integration._fault_proxy import FaultProxy, nameserver, search_domains

MODES = ("pass", "delay", "hold", "cut", "drop_response")
POLL_S = 1.0
POLL_GRACE_S = 10.0


class Refused(RuntimeError):
    """The sidecar cannot start as configured."""


class Sidecar:
    def __init__(self, env: dict[str, str]) -> None:
        self.token = _token(env.get("FAULT_PROXY_TOKEN_FILE", ""))
        self.group = env.get("FAULT_PROXY_GROUP", "")
        if self.group not in ("ch", "pg"):
            raise Refused("FAULT_PROXY_GROUP must be ch or pg")
        self.pod = env.get("POD_NAME", "")
        self.poll_url = env.get("FAULT_PROXY_POLL_URL", "")
        self.listen_port = int(env["FAULT_PROXY_LISTEN_PORT"])
        host, _, port = env["FAULT_PROXY_UPSTREAM"].rpartition(":")
        resolver = env.get("FAULT_PROXY_RESOLVER", "")
        search: tuple[str, ...] = ()
        if resolver == "resolv.conf":
            resolver, search = nameserver(), search_domains()
        tls = None
        if env.get("FAULT_PROXY_TLS", "false") == "true":
            tls = ssl.create_default_context(cafile=env.get("FAULT_PROXY_CA_FILE") or None)
        self.proxy = FaultProxy(host, int(port), resolver=resolver, search=search, tls=tls)
        self.generation = 0
        self.answered = time.monotonic()

    # -- modes ------------------------------------------------------------------------------

    def apply(self, mode: dict[str, Any]) -> None:
        """Set the proxy's mode and its parameters; `held` is cleared by any mode but pass."""
        name = str(mode.get("mode", "pass"))
        if name not in MODES:
            raise ValueError(f"unknown mode {name!r}")
        p = self.proxy
        p.match = str(mode.get("match", "")).encode()
        p.hold_s = float(mode.get("hold_s", 0.0))
        p.delay_s = float(mode.get("delay_s", 0.0))
        if name != "pass":
            p.held.clear()
        p.mode = name

    def state(self) -> dict[str, Any]:
        p = self.proxy
        return {
            "mode": p.mode,
            "generation": self.generation,
            "held": p.held.is_set(),
            "delayed": p.delayed,
            "cuts": p.cuts,
            "drops": p.drops,
        }

    # -- the gate's control endpoint --------------------------------------------------------

    def _poll_once(self) -> dict[str, Any]:
        body = json.dumps(
            {"pod": self.pod, "group": self.group, "applied": self.generation, **self.state()}
        ).encode()
        request = urllib.request.Request(
            f"{self.poll_url}/poll",
            data=body,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=2.0) as answer:
            return dict(json.loads(answer.read()))

    async def poll(self) -> None:
        """One poll: apply the gate's mode when its generation moved, or fall back to `pass`
        once the gate has been silent past the grace. The fallback forgets the generation,
        so the next poll the gate answers applies its mode again and acknowledges it."""
        try:
            got = await asyncio.to_thread(self._poll_once)
        except (OSError, ValueError):
            if time.monotonic() - self.answered > POLL_GRACE_S and self.proxy.mode != "pass":
                print("fault proxy: the gate went silent; back to pass", file=sys.stderr)
                self.apply({"mode": "pass"})
                self.generation = -1
            return
        self.answered = time.monotonic()
        generation = int(got.get("generation", 0))
        if generation != self.generation:
            self.apply(dict(got.get("mode") or {}))
            self.generation = generation

    async def poll_forever(self) -> None:
        while True:
            await asyncio.sleep(POLL_S)
            await self.poll()

    # -- run ----------------------------------------------------------------------------------

    async def run(self) -> None:
        if self.poll_url:
            await self.poll()
        await self.proxy.start(self.listen_port)
        if self.poll_url:
            await self.poll_forever()
        else:
            await asyncio.Event().wait()


def _token(path: str) -> str:
    token = ""
    if path:
        try:
            with open(path) as f:
                token = f.read().strip()
        except OSError:
            token = ""
    if not token:
        raise Refused("FAULT_PROXY_TOKEN_FILE names no token: the sidecar starts only with one")
    return token


def main() -> int:
    try:
        sidecar = Sidecar(dict(os.environ))
    except (Refused, KeyError, ValueError) as e:
        print(f"fault proxy: {e}", file=sys.stderr)
        return 2
    asyncio.run(sidecar.run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
