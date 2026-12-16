"""IP routing models and functions.

Coupling chokepoint: capacity is DERIVED from the bound lightpath's QoT-gated
mode (NetworkModel.ip_link_capacity_gbps), never stored — CLAUDE.md's
derived-capacity rule. `simulate_ip_routing` is a pure read: it never reroutes,
never mutates state, and (S5-4) never raises out of the MCP surface.

Stage 5 assumptions (recorded explicitly, from the inspection roadmap):
- Every IP link's lightpath is assumed to have a recorded QoT state; before the
  first `recompute_qot_under_loading`, `ip_link_capacity_gbps` raises
  LookupError and callers here treat that as capacity "unknown" (S5-4), never a
  crash.
- `working_path` is the steady-state load-bearing path; `protection_path` is a
  dedicated 1:1 standby that reserves (but does not carry) its full demand and is
  activated by `simulate_ip_routing` the instant any working link goes down.
- An IP link is usable from either end (`is_contiguous_path`) and carries its
  lightpath's full rate in EACH direction: load is counted per direction, against one
  capacity figure that both directions share (S5-6 — per-direction optical asymmetry
  never reaches this layer; see NetworkModel.ip_link_capacity_gbps).
- `offered_load_per_direction` is the working-only NOMINAL load; a pinned path may now
  reference a removed link (Phase 7 `remove_lightpath`/`remove_ip_link`), which
  the failover-aware `simulate_ip_routing` treats as a down link, never a KeyError.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .network import NetworkModel


@dataclass(frozen=True)
class GroomingMap:
    """Bidirectional mapping between services and lightpaths.

    Attributes:
        by_service: Map from service id to tuple of lightpath ids on its working
            path, IN PATH ORDER, WITH DUPLICATES if the path crosses one
            lightpath twice (a routing loop). S5-2: chosen over dedup so
            by_service stays a faithful trace of the path, consistent with how
            offered_load_per_direction sums demand per link traversal (also not
            deduped). by_lightpath (the reverse map) DOES dedup service ids,
            since "does this service use this lightpath" is boolean.
        by_lightpath: Map from lightpath id to tuple of service ids using it (sorted).
    """

    by_service: Dict[str, Tuple[str, ...]]
    by_lightpath: Dict[str, Tuple[str, ...]]


def build_grooming_map(model: NetworkModel) -> GroomingMap:
    """Build a bidirectional grooming map from the network model.

    Derives which services (IP demands) ride which lightpaths by tracing each
    service's working_path (sequence of IP link ids) to the lightpaths those links
    are bound to.

    Args:
        model: The network model.

    Returns:
        GroomingMap with by_service and by_lightpath dictionaries.
    """
    by_service: Dict[str, Tuple[str, ...]] = {}
    rev: Dict[str, list] = {}

    for svc in model.list_services():
        # Get lightpath ids for each IP link in the service's working path.
        # A dangling ip-link id (removed lightpath/link) contributes nothing.
        lps = tuple(
            lp_id for lp_id in (model.get_ip_link_lightpath_id(ip) for ip in svc.working_path)
            if lp_id is not None
        )
        by_service[svc.id] = lps

        # Build reverse mapping: lightpath -> list of service ids
        for lp in lps:
            rev.setdefault(lp, [])
            if svc.id not in rev[lp]:
                rev[lp].append(svc.id)

    # Convert reverse mapping to sorted tuples
    by_lightpath = {lp: tuple(sorted(svcs)) for lp, svcs in rev.items()}

    return GroomingMap(by_service=by_service, by_lightpath=by_lightpath)


# One direction of an IP link: (link id, the router the traffic leaves from).
LinkDirection = Tuple[str, str]


def _far_router(link, router: str) -> str:
    return link.z_router if router == link.a_router else link.a_router


def _walk(model: NetworkModel, router: str, path: Tuple[str, ...],
          ) -> List[LinkDirection]:
    """The links of *path* as crossed from *router*, up to the first one that is gone or
    does not touch the router reached."""
    crossed: List[LinkDirection] = []
    for ip_id in path:
        try:
            link = model.get_ip_link(ip_id)
        except KeyError:
            break
        if router not in (link.a_router, link.z_router):
            break
        crossed.append((ip_id, router))
        router = _far_router(link, router)
    return crossed


def directions_crossed(model: NetworkModel, svc, path: Tuple[str, ...],
                       ) -> Tuple[LinkDirection, ...]:
    """Every existing link of a service's *path*, with the direction its traffic takes.

    A removed link leaves open which way the links after it are crossed, so those are read
    backwards from the destination. A link between two removed ones stays undecided and
    counts in both directions: too much load is the safe side."""
    ahead = _walk(model, svc.src_router, path)
    rest = path[len(ahead):]
    behind = _walk(model, svc.dst_router, rest[::-1])
    between = rest[:len(rest) - len(behind)]
    return (*ahead,
            *(direction for link in model.list_ip_links() if link.id in between
              for direction in ((link.id, link.a_router), (link.id, link.z_router))),
            *((ip_id, _far_router(model.get_ip_link(ip_id), router))
              for ip_id, router in behind))


def _no_load(model: NetworkModel) -> Dict[LinkDirection, float]:
    return {(link.id, router): 0.0 for link in model.list_ip_links()
            for router in (link.a_router, link.z_router)}


def offered_load_per_direction(model: NetworkModel) -> Dict[LinkDirection, float]:
    """Working-only NOMINAL load: each routed service's demand on every IP link in
    its pinned working_path, in the direction it travels, ignoring failures. Empty
    working_path => unrouted, carries no load. Missing (removed) links are skipped.
    Feeds the 1:1 reservation-admission check and ip_topology; the failover-aware view
    lives in active_load_per_direction / simulate_ip_routing."""
    load = _no_load(model)
    for svc in model.list_services():
        for direction in directions_crossed(model, svc, svc.working_path):
            load[direction] += svc.demand_gbps
    return load


def reserved_per_direction(model: NetworkModel) -> Dict[LinkDirection, float]:
    """Σ protection-path demand reserved on each direction of each IP link. Dedicated 1:1:
    every protected service reserves its FULL demand on every link of its protection
    path, and reservations SUM across services sharing a link, so the reservation
    holds under any single-or-simultaneous failover. Feeds PROTECTION_OVERSUBSCRIBED."""
    reserved = _no_load(model)
    for svc in model.list_services():
        for direction in directions_crossed(model, svc, svc.protection_path):
            reserved[direction] += svc.demand_gbps
    return reserved


def committed_load_per_direction(
    model: NetworkModel, *, rerouting: Optional[str] = None,
    replaces_protection: bool = False,
) -> Dict[LinkDirection, float]:
    """Capacity already spoken for on each direction of each IP link: working load plus
    protection reservations, the same sum PROTECTION_OVERSUBSCRIBED checks.

    `rerouting` names a service whose working path is being replaced; its own working
    load is left out, so it may keep the healthy links it already fills. Its protection
    reservation still counts unless `replaces_protection`: a new working path on top of
    a protection path that stays would book the link twice."""
    load = offered_load_per_direction(model)
    for direction, gbps in reserved_per_direction(model).items():
        load[direction] += gbps
    if rerouting is not None:
        svc = model.get_service(rerouting)
        for path in (svc.working_path, svc.protection_path if replaces_protection else ()):
            for direction in directions_crossed(model, svc, path):
                load[direction] -= svc.demand_gbps
    return load


def _link_status(model: NetworkModel, ip_id: str) -> str:
    """Three-state link status (C5-1, S5-4): "removed" (absent), "unknown" (present
    but no QoT recomputed yet — NOT down), "down" (capacity 0 / margin-negative),
    or "up" (capacity > 0). The unknown state is what stops a freshly-provisioned
    link from spuriously dropping its service before the first recompute."""
    try:
        cap = model.ip_link_capacity_gbps(ip_id)
    except KeyError:
        return "removed"
    except LookupError:
        return "unknown"
    return "up" if cap > 0.0 else "down"


def _path_usable(model: NetworkModel, path: Tuple[str, ...]) -> bool:
    """A path is ridable iff it is non-empty and every link is up OR unknown — an
    un-evaluated link is treated optimistically (unknown != down), so only a
    provably down/removed link forces failover."""
    return bool(path) and all(
        _link_status(model, ip) in ("up", "unknown") for ip in path)


def _active_path(model: NetworkModel, svc) -> Tuple[Optional[Tuple[str, ...]], str]:
    """The path a service currently rides under 1:1 auto-failover: working if
    ridable; else the reserved protection path if ridable; else (None, "none").
    Returns (path, "working" | "protection" | "none")."""
    if _path_usable(model, svc.working_path):
        return svc.working_path, "working"
    if _path_usable(model, svc.protection_path):
        return svc.protection_path, "protection"
    return None, "none"


def active_load_per_direction(model: NetworkModel) -> Dict[LinkDirection, float]:
    """Failover-aware load: each service contributes its demand to whichever path
    it currently rides (working if up, else reserved protection). A service with
    no usable path contributes nothing — it is dropped."""
    load = _no_load(model)
    for svc in model.list_services():
        path, _which = _active_path(model, svc)
        for direction in directions_crossed(model, svc, path or ()):
            load[direction] += svc.demand_gbps
    return load


def _first_bad_link(model: NetworkModel, path: Tuple[str, ...]) -> Tuple[str, str]:
    """First link in `path` that is provably removed or down (an unknown link is
    NOT bad); ("", "none") if none. Attributes a drop to a concrete failed link."""
    for ip_id in path:
        status = _link_status(model, ip_id)
        if status in ("removed", "down"):
            return ip_id, status
    return "", "none"


@dataclass(frozen=True)
class LinkUtilization:
    """`offered_gbps` and `utilization` are those of the busier direction; `offered_from`
    has both loads, by the router the traffic leaves from."""
    ip_link_id: str
    offered_gbps: float
    capacity_gbps: Optional[float]  # None when the bound lightpath has no recorded QoT
    utilization: Optional[float]    # offered/capacity; None when down or capacity unknown
    down: bool                      # capacity == 0 (margin-negative or torn down)
    offered_from: Dict[str, float]


@dataclass(frozen=True)
class DroppedService:
    service_id: str
    reason: str                    # "link_down" | "link_removed" | "unrouted"
    on_link: str                   # the failed link ("" for an unrouted service)


@dataclass(frozen=True)
class IPRoutingResult:
    """S5-9: `overflow_gbps` (excess on congested links) and `dropped_services`
    (losses on down links) are computed from disjoint link SETS — a link is
    either congested or down, never both — but one SERVICE can appear in both:
    once via a congested link's overflow and again, via a different link on its
    path, in dropped_services. Do not sum the two as "total lost traffic": that
    double-counts any such service."""
    utilizations: Tuple[LinkUtilization, ...]
    congested_links: Tuple[str, ...]      # utilization > 1 in either direction, not down
    down_links: Tuple[str, ...]           # every down link (capacity 0), loaded or idle
    dropped_services: Tuple[DroppedService, ...]
    overflow_gbps: float                  # Σ max(0, offered-cap) over both directions of them
    restored_services: Tuple[str, ...] = ()   # riding reserved protection after a working failure


def simulate_ip_routing(model: NetworkModel) -> IPRoutingResult:
    """Failover-aware pure read: place each service on its ACTIVE path (working if
    up, else its reserved 1:1 protection), account utilization, and report
    congestion, drops, and services restored onto protection. Routes nothing;
    only pins the paths already declared on each service.

    S5-7: this function never consults `model.failed_assets()` directly — it
    trusts that a QoT recompute has already left the right sentinel in
    `_qot_state` (a bare `mark_failed` with no recompute still downs nothing
    here; `whatif.inject_failure` / `recompute_qot_under_loading` are the
    documented entry points that write the -inf sentinel). A link is "down" for
    failover purposes when it is removed (absent) or margin-negative — see
    `_link_is_up`.
    """
    load = active_load_per_direction(model)
    utils: List[LinkUtilization] = []
    congested: List[str] = []
    down: List[str] = []
    overflow = 0.0
    for link in model.list_ip_links():
        offered_from = {r: load[link.id, r] for r in (link.a_router, link.z_router)}
        offered = max(offered_from.values())
        try:
            cap = model.ip_link_capacity_gbps(link.id)
        except LookupError:
            # S5-4: no QoT recorded yet (provisioned pre-recompute). Distinct
            # "unknown" state, not a crash and not down — a read tool never raises.
            utils.append(LinkUtilization(link.id, offered, None, None, False, offered_from))
            continue
        is_down = cap == 0.0
        util = None if is_down else offered / cap
        utils.append(LinkUtilization(link.id, offered, cap, util, is_down, offered_from))
        if is_down:
            down.append(link.id)  # S5-5: enumerate every down link, loaded or idle
        elif util is not None and util > 1.0:
            congested.append(link.id)
            overflow += sum(max(0.0, gbps - cap) for gbps in offered_from.values())
    dropped: List[DroppedService] = []
    restored: List[str] = []
    for svc in model.list_services():
        path, which = _active_path(model, svc)
        if path is None:
            if not svc.working_path:
                # A service with demand but no working path: its demand must not
                # silently vanish — it is lost traffic (Decision 6 conservation).
                dropped.append(DroppedService(svc.id, "unrouted", ""))
            else:
                bad_id, kind = _first_bad_link(model, svc.working_path)
                reason = "link_removed" if kind == "removed" else "link_down"
                dropped.append(DroppedService(svc.id, reason, bad_id))
        elif which == "protection":
            restored.append(svc.id)  # survived via reserved 1:1 failover
    return IPRoutingResult(
        utilizations=tuple(utils),
        congested_links=tuple(congested),
        down_links=tuple(down),
        dropped_services=tuple(dropped),
        overflow_gbps=overflow,
        restored_services=tuple(restored),
    )


def is_contiguous_path(
    model: NetworkModel, src_router: str, dst_router: str,
    ip_path: Tuple[str, ...],
) -> bool:
    """True iff ip_path forms a connected walk src_router -> dst_router,
    traversing each IP link in either orientation. Empty path is contiguous
    only when src == dst. A dangling ip_path entry (the documented valid state
    left by remove_lightpath/remove_ip_link -- see module docstring) makes the
    walk not contiguous rather than raising KeyError, consistent with how
    every other dangling-link-aware path in this module treats the same
    state."""
    cur = src_router
    for ip_id in ip_path:
        try:
            link = model.get_ip_link(ip_id)
        except KeyError:
            return False
        if link.a_router == cur:
            cur = link.z_router
        elif link.z_router == cur:
            cur = link.a_router
        else:
            return False
    return cur == dst_router


def may_connect(model: NetworkModel, svc, path: Tuple[str, ...]) -> bool:
    """Whether *path* connects the service's two routers, or still can once the links
    removed from it are back: no existing link may be in the wrong place."""
    if all(ip_id in model._ip_links for ip_id in path):
        return is_contiguous_path(model, svc.src_router, svc.dst_router, path)
    ahead = _walk(model, svc.src_router, path)
    behind = _walk(model, svc.dst_router, path[::-1])
    return (path[len(ahead)] not in model._ip_links
            and path[-1 - len(behind)] not in model._ip_links)


def affected_services(model: NetworkModel, asset_id: str) -> Tuple[str, ...]:
    """Reverse lookup: services whose working OR protection path touches
    asset_id, where asset_id may be an IP link, lightpath, OMS, or
    fiber/amp/roadm uid. Unknown asset -> empty tuple (not an error)."""
    from .exposure import _path_asset_set
    hits = []
    for svc in model.list_services():
        footprint = (_path_asset_set(model, svc.working_path)
                     | _path_asset_set(model, svc.protection_path))
        if asset_id in footprint:
            hits.append(svc.id)
    return tuple(sorted(hits))
