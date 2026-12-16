# src/multilayer_optical_network/model/topology_import.py
"""IP-layer half of the importer: NetworkModel <- an abstract node/edge graph.

model_from_abstract_graph builds the optical layer via
optical_topology_import.populate_optical (fiber types, per node roadm_/trx_/
router_<id>, per edge two directed OMS) onto a NetworkModel, then adds one
router_<id> per node. The pure-optical half (no IP-layer imports, ever) lives
in optical_topology_import.py, whose importer assumptions hold here too; this file
is the IP-coupled side, so it imports Router/NetworkModel at module scope like any
other IP-layer module.

One Router per node, named router_<id>. `Router.site == optical-node id` is the
src_router -> optical-node convention that restoration depends on.
"""
from __future__ import annotations

from typing import Any, Dict

from .ip_assets import Router
from .modes import ModeRegistry
from .network import NetworkModel
from .optical_topology_import import SSMF_LOSS_COEF_DB_PER_KM, populate_optical
from .spectrum import SpectrumGrid


def model_from_abstract_graph(
    graph: Dict[str, Any],
    *,
    modes: ModeRegistry,
    fiber_loss_coef_db_per_km: float = SSMF_LOSS_COEF_DB_PER_KM,
) -> NetworkModel:
    """Build a NetworkModel (optical layer plus one router per node) from an
    abstract node/edge graph."""
    n = NetworkModel(modes=modes, grid=SpectrumGrid.default())
    populate_optical(n, graph, fiber_loss_coef_db_per_km)
    for node in graph["nodes"]:
        n.add_router(Router(id=f"router_{node['id']}", site=str(node["id"])))
    return n
