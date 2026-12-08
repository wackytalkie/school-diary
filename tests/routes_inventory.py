"""Inventory of the HTTP routes an application actually serves.

FastAPI 0.165 keeps every ``app.include_router(...)`` as one ``_IncludedRouter``
entry in ``app.routes``; the routes inside it are reachable only through
``_IncludedRouter.effective_candidates()`` (which applies the router prefix), so
a plain ``isinstance(route, APIRoute)`` scan of ``app.routes`` misses them.

This module flattens the router tree in Starlette's dispatch order (declaration
order, nested routers expanded in place) and replays the dispatcher's rule —
the first route whose path regex and method match wins — on a concrete probe
URL built for every route. Each ``(method, route)`` is then either

* **served**: the dispatcher reaches it for its own URL shape, or
* **shadowed**: an earlier route answers that method and URL, so the handler is
  registered but never runs.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from fastapi.routing import APIRoute, _IncludedRouter
from starlette.convertors import IntegerConvertor
from starlette.routing import BaseRoute, Mount


@dataclass(frozen=True)
class _Flat:
    original: BaseRoute
    path: str                 # effective path format (router prefixes applied)
    path_regex: Any
    param_convertors: dict
    methods: frozenset[str]
    endpoint: Callable[..., Any] | None
    order: int


@dataclass(frozen=True)
class ServedRoute:
    """One method of one route, with the route object the dispatcher selects."""

    method: str
    path: str
    endpoint: Callable[..., Any]
    route: APIRoute
    order: int

    @property
    def handler(self) -> str:
        return f"{self.endpoint.__module__}:{self.endpoint.__qualname__}"

    @property
    def row(self) -> str:
        return f"{self.method} {self.path}"


@dataclass(frozen=True)
class Shadowed:
    dead: ServedRoute         # registered, never dispatched
    served_by: ServedRoute    # the earlier route that answers instead


@dataclass(frozen=True)
class Inventory:
    served: list[ServedRoute]          # dispatch order
    shadowed: list[Shadowed]
    mounts: list[str]

    def rows(self) -> list[str]:
        return sorted(item.row for item in self.served)

    def by_row(self) -> dict[str, ServedRoute]:
        return {item.row: item for item in self.served}


def _flatten(routes, start: int = 0) -> Iterator[_Flat]:
    order = start
    for route in routes:
        if isinstance(route, _IncludedRouter):
            for flat in _flatten_included(route, order):
                yield flat
                order = flat.order + 1
            continue
        yield _flat(route, route, order)
        order += 1


def _flatten_included(included: _IncludedRouter, start: int) -> Iterator[_Flat]:
    order = start
    for candidate in included.effective_candidates():
        if isinstance(candidate, _IncludedRouter):
            for flat in _flatten_included(candidate, order):
                yield flat
                order = flat.order + 1
            continue
        # Starlette routes/mounts get a prefixed copy; APIRoutes get the context itself.
        effective = candidate.starlette_route or candidate
        yield _flat(candidate.original_route, effective, order)
        order += 1


def _flat(original: BaseRoute, effective: Any, order: int) -> _Flat:
    methods = getattr(effective, "methods", None)
    return _Flat(original=original, path=effective.path_format if isinstance(original, Mount)
                 else effective.path, path_regex=effective.path_regex,
                 param_convertors=dict(effective.param_convertors),
                 methods=frozenset(methods or ()), endpoint=getattr(effective, "endpoint", None),
                 order=order)


_PARAM = re.compile(r"\{([^}:]+)(?::[^}]+)?\}")


def _probe_url(flat: _Flat) -> str:
    """A concrete URL of this route's shape: ints for ``int`` parameters, a token
    no literal segment uses for the others."""
    def value(match: re.Match) -> str:
        conv = flat.param_convertors.get(match.group(1))
        return "7" if isinstance(conv, IntegerConvertor) else "probe-q"
    return _PARAM.sub(value, flat.path)


def _first_match(flats: list[_Flat], url: str, method: str) -> _Flat | None:
    for flat in flats:
        if not flat.path_regex.match(url):
            continue
        if isinstance(flat.original, Mount):
            return flat                       # a mount takes every method under its prefix
        if method in flat.methods:
            return flat
    return None


def route_inventory(app) -> Inventory:
    low_priority = list(app.router._iter_low_priority_routes())
    assert not low_priority, f"low-priority (frontend) routes are not modelled: {low_priority}"
    flats = list(_flatten(app.routes))
    mounts = [flat.path for flat in flats if isinstance(flat.original, Mount)]
    items: dict[tuple[int, str], ServedRoute] = {}
    for flat in flats:
        if isinstance(flat.original, Mount):
            continue
        assert isinstance(flat.original, APIRoute), (
            f"unmodelled route type {type(flat.original).__name__} at {flat.path}")
        for method in sorted(flat.methods):
            items[(flat.order, method)] = ServedRoute(method=method, path=flat.path,
                                                      endpoint=flat.endpoint, route=flat.original,
                                                      order=flat.order)
    served: list[ServedRoute] = []
    shadowed: list[Shadowed] = []
    for flat in flats:
        if isinstance(flat.original, Mount):
            continue
        url = _probe_url(flat)
        for method in sorted(flat.methods):
            item = items[(flat.order, method)]
            winner = _first_match(flats, url, method)
            assert winner is not None, f"{item.row}: its own probe URL {url} does not match"
            if winner.order == flat.order:
                served.append(item)
            elif isinstance(winner.original, Mount):
                raise AssertionError(f"{item.row} ({item.handler}) is swallowed by mount {winner.path}")
            else:
                shadowed.append(Shadowed(dead=item, served_by=items[(winner.order, method)]))
    served.sort(key=lambda item: (item.order, item.method))
    return Inventory(served=served, shadowed=shadowed, mounts=mounts)


def format_shadowed(inventory: Inventory) -> str:
    return "\n".join(f"{s.dead.handler}  {s.dead.row}   (served by {s.served_by.handler})"
                     for s in inventory.shadowed)
