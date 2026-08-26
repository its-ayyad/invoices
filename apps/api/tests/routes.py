"""Route introspection for the two suites that audit the API as a whole.

FastAPI 0.141 does not flatten included routers into ``app.routes``. It stores an
``_IncludedRouter`` per ``include_router`` call and resolves the real routes
lazily through ``effective_candidates()``. A test that iterated ``app.routes``
looking for ``APIRoute`` objects would therefore find **none**, pass vacuously,
and keep passing forever while covering nothing -- which is the precise failure
mode the coverage assertions exist to prevent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RouteInfo:
    path: str
    methods: frozenset[str]
    name: str
    dependency_names: frozenset[str]

    @property
    def label(self) -> str:
        return f"{'/'.join(sorted(self.methods))} {self.path}"


def iter_routes(app: Any) -> list[RouteInfo]:
    """Every real API route, recursing through included routers."""
    collected: list[RouteInfo] = []
    _walk(list(app.routes), collected)
    return collected


def _walk(routes: list[Any], collected: list[RouteInfo]) -> None:
    for route in routes:
        candidates = getattr(route, "effective_candidates", None)
        if callable(candidates):
            _walk(list(candidates()), collected)
            continue

        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        dependant = getattr(route, "dependant", None)
        if path is None or methods is None or dependant is None:
            continue

        collected.append(
            RouteInfo(
                path=path,
                methods=frozenset(m for m in methods if m not in ("HEAD", "OPTIONS")),
                name=getattr(route, "name", "") or "",
                dependency_names=frozenset(_dependency_names(dependant)),
            )
        )


def _dependency_names(dependant: Any, seen: set[int] | None = None) -> set[str]:
    """Every callable reachable in a route's dependency graph, by name.

    Names rather than objects because the interesting question is "does this
    route go through ``get_current_membership``", and the dependency graph holds
    wrapped copies rather than the original function objects.
    """
    seen = seen if seen is not None else set()
    if id(dependant) in seen:
        return set()
    seen.add(id(dependant))

    names: set[str] = set()
    call = getattr(dependant, "call", None)
    if call is not None:
        names.add(getattr(call, "__name__", ""))

    for sub in getattr(dependant, "dependencies", []) or []:
        names |= _dependency_names(sub, seen)
    return names


#: Dependencies that establish an authenticated caller.
AUTHN_DEPENDENCIES = frozenset(
    {"get_clerk_claims", "get_current_user", "get_current_membership", "get_actor"}
)

#: The dependency that resolves and scopes an organization. A route with this in
#: its graph is org-scoped and must appear in the isolation suite.
ORG_SCOPE_DEPENDENCY = "get_current_membership"


def org_scoped_routes(app: Any) -> list[RouteInfo]:
    return [route for route in iter_routes(app) if ORG_SCOPE_DEPENDENCY in route.dependency_names]
