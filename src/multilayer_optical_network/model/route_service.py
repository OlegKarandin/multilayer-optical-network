# src/multilayer_optical_network/model/route_service.py
"""Service-level routing/restoration on the layered graph (menu, no-consume).

avoid=None -> first-time routing (empty net -> all-new candidates).
avoid={assets?, srlgs?, risk_groups?} -> restoration over survivors. srlgs matches
static SRLG ids, risk_groups matches dynamic RiskGroup ids only (two distinct
namespaces, S6-7 fix).
protected=False -> up to k single candidates; protected=True -> disjoint-pair menu.
Read-only: every score is computed on a throwaway clone.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .network import NetworkModel
from .plan import PlanError
from .self_check_ip import checked, routing_rules
from .solvers import SolverStatus
from .multilayer_graph import build_layered_graph, NewLightpathRun
from .placement_common import _forbidden_assets, _lever, _status, _harvest_placements
from .multilayer_disjoint import search_pairs
from .objective import score_candidate, score_pair, placement_materializable
from .spectrum import SpectrumGrid


@dataclass(frozen=True)
class RouteServiceCandidate:
    lever: str
    reused_lightpaths: Tuple[str, ...]
    new_lightpaths: Tuple[NewLightpathRun, ...]
    restored_gbps: float
    shortfall_gbps: float
    cost_vector: Dict[str, float]


@dataclass(frozen=True)
class RoutePair:
    working: RouteServiceCandidate
    protection: RouteServiceCandidate
    disjoint: bool
    shared_assets: Tuple[str, ...]
    shared_groups: Tuple[str, ...]
    cost_vector: Dict[str, float]


@dataclass(frozen=True)
class RouteServiceResult:
    status: SolverStatus
    service_id: str
    demand_gbps: float
    protected: bool
    candidates: Tuple[RouteServiceCandidate, ...] = ()
    pairs: Tuple[RoutePair, ...] = ()
    # protected only: False when a search limit was hit, so NO_SOLUTION (or an
    # overlapping best-effort pair) does not prove that no disjoint pair exists.
    exhaustive: bool = True


def _vec(res) -> Dict[str, float]:
    d = {k: getattr(res, k) for k in
         ("spectrum_used", "transponders", "max_util", "dropped_traffic",
          "added_latency", "total_margin", "services_at_risk")}
    d["scalar"] = res.scalar
    return d


@checked(routing_rules)
def route_service(model: NetworkModel, qot, service_id: str, *, protected: bool = False,
                  basis: str = "physical", level: str = "link", best_effort: bool = False,
                  avoid: Optional[dict] = None, weights: Optional[dict] = None,
                  k: int = 8, top_n: int = 5) -> RouteServiceResult:
    """`weights` here is PER-COST-TERM WEIGHTS passed through to
    evaluate_objective's 7-term objective scalar (e.g. `{"transponders": 2.0}`);
    it is not a per-demand priority (that's solve_allocation's `weights`, a
    different meaning of the same parameter name).

    `k` is how many cheapest routes to consider. With `protected`, the search widens past
    `k` on its own when those contain no disjoint pair.

    The service's present traffic does not count against the links it already uses: its
    working path is being replaced (and, with `protected`, its protection path too)."""
    svc = model.get_service(service_id)
    src = model.get_router(svc.src_router).site
    dst = model.get_router(svc.dst_router).site
    grid = SpectrumGrid.default()
    g = build_layered_graph(model, forbidden_assets=_forbidden_assets(model, avoid), grid=grid,
                            rerouting=service_id, replaces_protection=protected)
    if protected:
        return _protected_menu(model, qot, svc, g, src, dst, basis=basis, level=level,
                               best_effort=best_effort, weights=weights, k=k,
                               top_n=top_n, grid=grid)
    placements = _harvest_placements(model, qot, g, src, dst, svc.demand_gbps, k, grid=grid)
    # A placement whose new run terminates at a router-less optical node cannot be
    # bound to an IP link (score_candidate/score_pair would KeyError provisioning
    # it). Such a placement is an INFEASIBLE service-routing candidate: exclude it
    # so the typed contract holds (empty -> NO_SOLUTION via _status/empty pairs),
    # never crash. build_layered_graph creates TxE/RxE at EVERY optical node, so a
    # split placement through a pass-through ROADM is a normal, reachable case.
    placements = [p for p in placements if placement_materializable(model, p)]

    cands = []
    for p in placements:
        # score_candidate provisions the placement on a throwaway clone via
        # the real apply_op path, which can raise PlanError on a stale/bad
        # reference (e.g. an OMS id the harvest saw but that no longer
        # resolves). This is a solver-menu tool: CLAUDE.md requires typed
        # results, never exceptions, so an unscoreable placement is dropped
        # from the menu rather than crashing the whole route_service call.
        try:
            scored = score_candidate(model, p, svc, weights)
        except PlanError:
            continue
        cands.append(RouteServiceCandidate(
            _lever(p), p.reused_lightpaths, p.new_lightpaths,
            p.restored_gbps, p.shortfall_gbps, _vec(scored)))
    cands.sort(key=lambda c: c.cost_vector["scalar"])
    status = _status(bool(cands), any(c.shortfall_gbps == 0.0 for c in cands))
    return RouteServiceResult(status, service_id, svc.demand_gbps, False,
                              candidates=tuple(cands))


def _protected_menu(model, qot, svc, g, src, dst, *, basis, level, best_effort, weights,
                    k, top_n, grid) -> RouteServiceResult:
    found = search_pairs(model, qot, g, src=src, dst=dst, demand_gbps=svc.demand_gbps,
                         basis=basis, level=level, best_effort=best_effort, top_n=top_n,
                         k=k, grid=grid)
    pairs: List[RoutePair] = []
    for p in found.pairs:
        # Same PlanError-tolerance as the unprotected branch above: an
        # unscoreable pair is dropped from the menu, not a crash.
        try:
            sr = score_pair(model, p.working, p.protection, svc, weights)
        except PlanError:
            continue
        def _c(pl):
            return RouteServiceCandidate(_lever(pl), pl.reused_lightpaths,
                pl.new_lightpaths, pl.restored_gbps, pl.shortfall_gbps, {})
        pairs.append(RoutePair(_c(p.working), _c(p.protection), p.disjoint,
                               p.shared_assets, p.shared_groups, _vec(sr)))
    pairs.sort(key=lambda pr: pr.cost_vector["scalar"])
    # As for single candidates: a pair that shares something, or a path that carries only
    # part of the demand, is a partial answer.
    status = _status(bool(pairs), any(
        p.disjoint and p.working.shortfall_gbps == p.protection.shortfall_gbps == 0.0
        for p in pairs))
    return RouteServiceResult(status, svc.id, svc.demand_gbps, True,
                              pairs=tuple(pairs), exhaustive=found.exhaustive)
