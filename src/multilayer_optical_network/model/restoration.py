# src/multilayer_optical_network/model/restoration.py
"""Per-service restoration: enumerate recovery candidates over survivors.

Read-only. Prunes the layered graph by an avoid-set (failed assets / SRLGs / risk
groups; srlgs and risk_groups are distinct namespaces), harvests
k-best placements over the groom_or_new frontier plus a
new_only fallback, and returns typed candidates (lever ip_reroute / optical_reroute
/ hybrid) with restored/shortfall capacity. Carrying one out is the job of
validate_plan/commit_plan.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from .network import NetworkModel
from .solvers import SolverStatus
from .multilayer_graph import NewLightpathRun
from .placement_common import _status
from .self_check_ip import checked, routing_rules
from .route_service import route_service


@dataclass(frozen=True)
class RestorationCandidate:
    lever: str                              # "ip_reroute" | "optical_reroute" | "hybrid"
    reused_lightpaths: Tuple[str, ...]
    new_lightpaths: Tuple[NewLightpathRun, ...]
    restored_gbps: float
    shortfall_gbps: float
    cost_vector: Dict[str, float]           # route_service's 7-term objective + "scalar"


@dataclass(frozen=True)
class RestorationResult:
    status: SolverStatus
    service_id: str
    demand_gbps: float
    candidates: Tuple[RestorationCandidate, ...]
    protection_pending: bool = False        # True: svc had a protection_path before
                                             # the failure, and every candidate here
                                             # restores only the working leg -- caller
                                             # must separately re-protect (second step:
                                             # route_service(protected=True) + reroute_
                                             # service(which="protection")) if desired.


@checked(routing_rules)
def compute_restoration(
    model: NetworkModel, qot, service_id: str, avoid: Optional[dict] = None,
) -> RestorationResult:
    """Enumerate recovery candidates for a service over survivors. `avoid` is
    `{assets?: [...], srlgs?: [...], risk_groups?: [...]}` (typically
    inject_failure's set). `srlgs` matches static SRLG ids, `risk_groups` matches
    dynamic RiskGroup ids only.

    Thin wrapper over route_service's single-candidate (unprotected) menu, which does
    the harvest, dedup, and materializability filtering. Ranking
    is re-sorted here on (shortfall_gbps, cost_vector["scalar"]) rather than
    route_service's plain scalar order, because restoration must still surface a
    FULLY-restoring candidate ahead of a cheaper-but-partial one.

    Deliberately restores the working leg only (protected=False): get the service
    back up fast, then decide separately whether to re-protect it.
    `protection_pending` on the result flags whether that second step is needed.
    """
    svc = model.get_service(service_id)
    rs = route_service(model, qot, service_id, protected=False, avoid=avoid)
    candidates = tuple(
        RestorationCandidate(
            lever=c.lever,
            reused_lightpaths=c.reused_lightpaths,
            new_lightpaths=c.new_lightpaths,
            restored_gbps=c.restored_gbps,
            shortfall_gbps=c.shortfall_gbps,
            cost_vector=c.cost_vector,
        )
        for c in rs.candidates
    )
    candidates = tuple(sorted(candidates,
                              key=lambda c: (c.shortfall_gbps, c.cost_vector["scalar"])))
    status = _status(bool(candidates), any(c.shortfall_gbps == 0.0 for c in candidates))
    return RestorationResult(status, service_id, rs.demand_gbps, candidates,
                             protection_pending=bool(svc.protection_path))
