"""`python -m loom_extractor`: the service on LOOM_EXTRACTOR_HOST (127.0.0.1)
and LOOM_EXTRACTOR_PORT (8790), configured by `service.Config.from_env`."""

from __future__ import annotations

import logging
import os
import platform
import sys
from collections.abc import Mapping
from pathlib import Path

import uvicorn

from loom_extractor import ocr
from loom_extractor.child import landlock_abi, no_dump, no_new_privileges, socket_filter
from loom_extractor.service import Config, create_app, number

# CAP_SYS_ADMIN and CAP_SYS_RESOURCE: either lifts the limit on new processes.
_LIFTING_CAPS = (21, 24)
# The exit status of a start refused (sysexits' EX_CONFIG), its reason on stderr.
EXIT_REFUSED_TO_START = 78


def permitted_capabilities(status: str | None = None) -> int:
    """This process's permitted capability set, from /proc/self/status: what it
    or a child could raise into effect, ambient ones included."""
    text = Path("/proc/self/status").read_text() if status is None else status
    for line in text.splitlines():
        if line.startswith("CapPrm:"):
            return int(line.split()[1], 16)
    raise SystemExit("cannot read this process's capabilities from /proc/self/status")


def refuse_root() -> None:
    """The kernel does not hold root, or a process with CAP_SYS_ADMIN or
    CAP_SYS_RESOURCE, to a child's limit on new processes, so a child of such
    a service could start one that outlives its extraction."""
    if os.getuid() == 0:
        raise SystemExit("the extractor does not run as root; run it as an unprivileged user")
    if sys.platform != "linux":
        return
    caps = permitted_capabilities()
    if any(caps >> bit & 1 for bit in _LIFTING_CAPS):
        raise SystemExit("the extractor does not run with CAP_SYS_ADMIN or CAP_SYS_RESOURCE")


def refuse_unfiltered_machine() -> None:
    """Every child confines itself (`child.confine`: on Linux a socket filter for
    its architecture, on macOS a Seatbelt profile) and refuses to run without it;
    a service that could start none should not start at all."""
    if sys.platform == "darwin":
        return
    if sys.platform != "linux":
        raise SystemExit(f"no confinement for {sys.platform}: the extractor runs on Linux or macOS")
    try:
        socket_filter(platform.machine())
    except OSError as e:
        raise SystemExit(str(e)) from e


def refuse_unconfinable(config: Config) -> None:
    """A private directory (a supervisor's data) needs a kernel that can confine a
    child's reads on Linux (`child.restrict_reads`); without one each child would
    refuse, so the service does not start."""
    if config.private_dir and sys.platform == "linux" and landlock_abi() < 1:
        raise SystemExit(
            "LOOM_EXTRACTOR_PRIVATE_DIR needs Landlock (Linux 5.13 or later, with landlock "
            "in the kernel's lsm= list) to keep a parser from reading your files"
        )


def check_ocr(config: Config, env: Mapping[str, str]) -> None:
    """OCR that is on and cannot run: a language set for it whose model is not
    installed stops the service; an image without the libraries (built with
    OCR=off) is said once, as such pages are then reported not complete."""
    if not config.ocr:
        return
    missing, why = ocr.check(config.ocr_languages)
    if missing == "model" and "LOOM_EXTRACTOR_OCR_LANGUAGES" in env:
        raise SystemExit(f"LOOM_EXTRACTOR_OCR_LANGUAGES: {why}")
    if missing:
        logging.getLogger("loom_extractor").warning(
            "OCR cannot run (%s): scanned pages and large pictures are reported not complete", why
        )


def _start() -> Config:
    """The service's settings, once every check it starts behind passes; each that
    fails raises SystemExit with why."""
    refuse_root()
    refuse_unfiltered_machine()
    if sys.platform == "linux":
        # Every child inherits it: no setuid binary or file capability gives one privileges.
        no_new_privileges()
        # Before the token is read: a process of the same user cannot then read this
        # process's environment through /proc.
        no_dump()
    config = Config.from_env(os.environ)
    refuse_unconfinable(config)
    check_ocr(config, os.environ)
    return config


def main() -> None:
    try:
        config = _start()
        port = number(os.environ, "LOOM_EXTRACTOR_PORT", 8790, int)
    except SystemExit as e:
        if not isinstance(e.code, str):
            raise
        # The privileges it runs with, the kernel or its settings: a start again
        # refuses the same way, so a supervisor does not restart it.
        print(e.code, file=sys.stderr)
        raise SystemExit(EXIT_REFUSED_TO_START) from None
    app = create_app(config)
    uvicorn.run(
        app,
        host=os.environ.get("LOOM_EXTRACTOR_HOST", "127.0.0.1"),
        port=port,
        access_log=False,
    )


if __name__ == "__main__":
    main()
