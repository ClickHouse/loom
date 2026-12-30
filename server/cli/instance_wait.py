"""Optional wait for the source's own erasure worker before a transfer."""

from __future__ import annotations

import argparse


def _seconds(value: str) -> int:
    seconds = int(value)
    if seconds < 0:
        raise argparse.ArgumentTypeError("seconds must be nonnegative")
    return seconds


def add_erasure_wait(parser: argparse.ArgumentParser, *, requires: str = "") -> None:
    parser.add_argument(
        "--wait-for-erasures",
        type=_seconds,
        metavar="SECONDS",
        default=0,
        help=f"{requires}Wait up to this many seconds for erasures to finish on the source "
        "before reading content (default: refuse immediately)",
    )
