"""How the content scale ladder addresses a ClickHouse Cloud service: the path segment of
an id in a Cloud API call, and the service that serves an endpoint. The hosted rungs
(`content_scale_hosted`) and the fault gate's kept target both use it, so it imports
nothing of theirs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote


def segment(value: str) -> str:
    """`value` quoted as one segment of a Cloud API path. Dots are quoted too, so an id
    such as `abc/backups` or `..` addresses no other resource."""
    return quote(value, safe="").replace(".", "%2E")


def serves(endpoints: Sequence[Mapping[str, Any]], endpoint: str) -> bool:
    """True when `endpoint`'s first DNS label is the label of one of `endpoints`' hosts,
    whatever the port. A private link host, which the Cloud API does not list, shares it."""
    return label(endpoint) in {label(point["host"]) for point in endpoints}


def label(endpoint: str) -> str:
    """The first DNS label of `endpoint`'s host (`host:port` or a host): the service's own,
    which its public and private link hostnames share."""
    return endpoint.partition(":")[0].partition(".")[0].lower()
