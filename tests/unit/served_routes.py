"""The routes the server serves, for the tests that read every route: the app's routes
with each included router's own in its place (`flattened`), which hold only the routers
the test's settings attach; every route, the routers a setting attaches included
(`every_route`); and the declared body of each route that is not an op route
(`route_bodies`)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter
from fastapi.routing import APIRoute
from pydantic.fields import FieldInfo

from server.operations.registry import ALL_OPERATIONS


def flattened(routes: list[Any]) -> Iterator[Any]:
    """`routes` with each included router's own routes in its place."""
    for route in routes:
        included = getattr(route, "original_router", None)
        yield from flattened(included.routes) if included is not None else (route,)


def attached_by_a_setting() -> tuple[APIRouter, ...]:
    """The routers the app holds only where a setting is on: sign-in wherever auth is
    required, MCP connect, and SCIM provisioning."""
    from server.auth import (
        alias_proof,
        delegation_page,
        device,
        oauth,
        platform_signin,
        scim_routes,
    )
    from server.identity.app import agent_claim, password_link

    return (
        oauth.router,
        oauth.connect_router,
        platform_signin.router,
        alias_proof.router,
        delegation_page.router,
        device.router,
        agent_claim.router,
        password_link.router,
        scim_routes.router,
    )


def every_route() -> list[Any]:
    """Every route of the server. A router a setting attaches is read from its router,
    since the app holds it only where that setting is on; where it is on, its routes are
    here twice."""
    from server.main import app

    by_setting = [route for router in attached_by_a_setting() for route in router.routes]
    return list(flattened([*app.routes, *by_setting]))


def route_bodies() -> dict[str, FieldInfo]:
    """The declared body of every route of the server that is not an op route, by
    `"<METHODS> <path>"`."""
    op_paths = {op.http_path for op in ALL_OPERATIONS}
    return {
        f"{','.join(sorted(route.methods or ()))} {route.path}": route.body_field.field_info
        for route in every_route()
        if isinstance(route, APIRoute) and route.path not in op_paths and route.body_field
    }
