from __future__ import annotations
from dataclasses import dataclass
from typing import FrozenSet, Iterable, Tuple
from .network import NetworkModel
# oms_seq_asset_set / terminal_roadm_id / lightpath_footprint moved to
# optical_network (they read only optical state, and clear_failed needs
# lightpath_footprint without dragging in the IP layer). Re-exported here so
# every existing consumer keeps importing them from exposure.
from .optical_network import (  # noqa: F401
    lightpath_footprint,
    oms_routing_assets,
    oms_seq_asset_set,
    terminal_roadm_id,
)


@dataclass(frozen=True)
class ExposureResult:
    """Result of intersecting a service's asset footprint with a risk group.

    `both_intersect` is the load-bearing signal: working AND protection both
    touch the group, so the pair that was disjoint at design time is now
    correlated under this partition (CLAUDE.md scenario 1).
    """
    service_id: str
    risk_group_id: str
    working_intersects: bool
    protection_intersects: bool
    both_intersect: bool
    working_intersection: Tuple[str, ...]
    protection_intersection: Tuple[str, ...]


def path_endpoint_exclusions(
    model: NetworkModel, oms_sequence: Tuple[str, ...],
    *, endpoints: "tuple[str, str] | None" = None,
) -> "tuple[FrozenSet[str], FrozenSet[str]]":
    """A path's own ingress/egress nodes and their ROADM uids.

    Two paths between the same endpoints must share those endpoints; that sharing
    is mandated by the demand, not a routing choice, so it is excluded from every
    disjointness comparison (see ``path_basis_keys``). Uses the ``roadm_<node>``
    convention already relied on by ``terminal_roadm_id`` and ``_resolve_endpoint``;
    the ROADM set is empty for endpoints with no registered ROADM (legacy toy
    transceiver endpoints), which makes the exclusion a safe no-op there.

    ``endpoints``, when given as ``(src_node, dst_node)``, is used VERBATIM
    instead of inferring the path's ingress/egress from ``oms_sequence[0]``/
    ``[-1]``. Required for a Placement whose reused-lightpath and new-run
    segments are stored out of true physical traversal order (see
    ``multilayer_disjoint.placement_footprint_keys``), where positional
    inference silently names the wrong node as a "mandated endpoint".

    Endpoint *failure*-correlation ("do they die together?") is a different
    question and stays with ``get_exposure`` / ``service_asset_set``, not here.
    """
    if endpoints is not None:
        nodes = set(endpoints)
    else:
        if not oms_sequence:
            return frozenset(), frozenset()
        first = model.get_oms(oms_sequence[0])
        last = model.get_oms(oms_sequence[-1])
        nodes = {first.src_node_id, last.dst_node_id}
    roadms = {f"roadm_{n}" for n in nodes if model.has_roadm(f"roadm_{n}")}
    return frozenset(nodes), frozenset(roadms)


def oms_seq_node_set(model: NetworkModel, oms_sequence: Tuple[str, ...]) -> FrozenSet[str]:
    """The optical node ids an OMS-sequence touches (each OMS endpoint). Used
    for node-level disjointness."""
    nodes: set[str] = set()
    for oms_id in oms_sequence:
        oms = model.get_oms(oms_id)
        nodes.add(oms.src_node_id)
        nodes.add(oms.dst_node_id)
    return frozenset(nodes)


def _path_asset_set(model: NetworkModel, ip_link_ids: Tuple[str, ...]) -> FrozenSet[str]:
    """Expand IP-link-id sequence to the full multi-layer asset set:
    {ip_link_ids} ∪ {lightpath_ids} ∪ {oms_ids} ∪ {fiber/amp/roadm uids} ∪
    {terminal drop ROADM}.

    Risk groups may be expressed at any of these layers (fiber-level for a
    storm hitting a span; oms-level for a cable cut; lightpath-level for a
    transponder failure). Including every layer in the asset set makes
    intersection layer-agnostic. Uses lightpath_footprint (not the narrower
    oms_seq_asset_set) so a risk group/asset query naming a lightpath's own
    destination ROADM is not silently missed (the importer convention omits
    the drop ROADM from oms.elements). A dangling ip-link id (removed
    lightpath/link, a documented valid state) contributes nothing.
    """
    assets: set[str] = set()
    for ip_id in ip_link_ids:
        lp_id = model.get_ip_link_lightpath_id(ip_id)
        if lp_id is None:
            continue
        assets.add(ip_id)
        assets.add(lp_id)
        assets |= lightpath_footprint(model, model.get_lightpath(lp_id).oms_sequence)
    return frozenset(assets)


# Internal key namespaces so physical assets, SRLG ids, and risk-group ids
# never collide under the `union` basis.
_PHYS = "phys:"
_NODE = "node:"
_SRLG = "srlg:"
_RG = "rg:"


def lightpath_names(model: NetworkModel, lightpath_ids: Iterable[str]) -> FrozenSet[str]:
    """The ids of these lightpaths and of the IP links riding them."""
    return frozenset(name for lp_id in lightpath_ids
                     for name in (lp_id, *model.ip_links_for_lightpath(lp_id)))


BASES = ("physical", "srlg", "risk_group", "union")
LEVELS = ("node", "link", "srlg", "risk_group")


def check_basis_and_level(basis: str, level: str) -> None:
    """Raise ValueError on a name that is neither, rather than compare something else."""
    if basis not in BASES:
        raise ValueError(f"unknown basis {basis!r}: it must be one of {BASES}")
    if level not in LEVELS:
        raise ValueError(f"unknown level {level!r}: it must be one of {LEVELS}")


def level_is_significant(basis: str) -> bool:
    """True iff `level` actually affects path_basis_keys' output for `basis`.
    `physical` and `union` both include a physical component that branches on
    `level` (see add_physical below); `srlg`/`risk_group` never consult it --
    they always use the coarsest/strictest whole-group-membership reading
    regardless of `level`'s value (see path_basis_keys' docstring). Callers
    that report `level` back to a caller (e.g. a violation detail) should use
    this to avoid implying a narrower check ran than actually did."""
    return basis in ("physical", "union")


def path_basis_keys(
    model: NetworkModel,
    oms_sequence: Tuple[str, ...],
    *,
    basis: str,
    level: str,
    endpoints: "tuple[str, str] | None" = None,
    names: FrozenSet[str] = frozenset(),
) -> FrozenSet[str]:
    """Project an OMS-sequence path into the set of namespaced comparison keys
    for a (basis, level). Two paths are disjoint under (basis, level) iff their
    key sets are disjoint.

    `names`: the ids of the existing lightpaths and IP links the path rides, which the
    OMS sequence cannot tell. An SRLG or risk group may name one of them (a transponder
    that may fail), and then the path is in that group.

    - basis `physical`: raw physical keys. `level=node` compares optical nodes;
      any other level compares spans (fiber/amp/oms uids), so
      two link-disjoint paths may share a ROADM site.
    - basis `srlg` / `risk_group`: the group ids whose members intersect the
      path's physical asset set. `level` has NO EFFECT for these two bases —
      `add_srlg`/`add_risk_group` always use the same whole-group-membership
      reading (a group counts as shared if ANY of its member assets intersects
      the path's physical footprint, regardless of whether that overlap is a
      node or a span) no matter which of `node`/`link`/`srlg`/`risk_group` is
      passed as `level`. This is the coarsest/strictest reading: it never
      under-reports a correlation, it just doesn't offer the narrower
      node-only or span-only granularity that `level` implies for `physical`.
      True per-level SRLG/risk-group granularity (e.g. "only count a group
      membership that lands on a shared node, not any shared span") is not
      implemented; no caller currently depends on it (checked
      route_service.py, allocation.py, solvers.py, and the MCP tool callers —
      all either default `level` to "link" or pass it as a same-named
      convention, e.g. `basis="srlg", level="srlg"`, never expecting
      `level="node"` to narrow an `srlg`/`risk_group`-basis result).
    - basis `union`: union of physical (at the given level) + srlg + risk_group
      keys — disjoint under union means disjoint under all of them, subject to
      the srlg/risk_group level caveat above.
    """
    check_basis_and_level(basis, level)
    endpoint_nodes, endpoint_roadms = path_endpoint_exclusions(
        model, oms_sequence, endpoints=endpoints)
    # Exclude the path's own endpoints under EVERY basis: an endpoint shared by
    # both paths is mandated by the demand, not a routing correlation, so it must
    # not intersect for physical, srlg, risk_group, or union.
    #
    # Uses lightpath_footprint (not the narrower oms_seq_asset_set) so the
    # path's own TERMINAL drop ROADM -- omitted from oms.elements by the
    # importer convention (see lightpath_footprint's docstring) -- is present
    # to intersect against. endpoint_roadms already correctly names that
    # terminal ROADM when it IS this path's own true endpoint (subtracted
    # below), so a NON-endpoint terminal ROADM (e.g. one path's destination
    # that isn't the other path's, or an SRLG/risk-group asset naming it) now
    # correctly registers instead of silently never intersecting.
    phys = lightpath_footprint(model, oms_sequence) - endpoint_roadms
    keys: set[str] = set()

    def add_physical() -> None:
        # Node-disjointness must never be WEAKER than link-disjointness: two
        # vertex-disjoint paths are automatically edge-disjoint (standard
        # graph-theory implication), so level="node" includes the span-level
        # (phys) keys as a floor, plus the node-only interior-node refinement
        # on top -- making it a strictly harder (superset) condition, not an
        # independent, sometimes-weaker one. Without the phys floor, a
        # single-hop path's node-only set is always empty (its only touched
        # nodes ARE its own endpoints), so it would be trivially "disjoint"
        # from anything, including itself.
        #
        # A ROADM is a node, not a span: below node level, two paths may share one.
        # (An SRLG or risk group naming the ROADM still counts, via add_srlg /
        # add_risk_group.)
        keys.update(_PHYS + a for a in phys
                    if level == "node" or not model.has_roadm(a))
        if level == "node":
            nodes = oms_seq_node_set(model, oms_sequence) - endpoint_nodes
            keys.update(_NODE + n for n in nodes)

    def add_srlg() -> None:
        # `level` is intentionally not consulted here: whole-group membership
        # is the only reading implemented for basis="srlg" (see the docstring
        # above). Any intersection between the group's asset ids and the
        # path's physical footprint -- node or span -- counts.
        for g in model.list_srlgs():
            if set(g.asset_ids) & (phys | names):
                keys.add(_SRLG + g.id)

    def add_risk_group() -> None:
        # Same caveat as add_srlg(): `level` is not consulted, whole-group
        # membership only.
        for g in model.list_risk_groups():
            if set(g.asset_ids) & (phys | names):
                keys.add(_RG + g.id)

    if basis == "physical":
        add_physical()
    elif basis == "srlg":
        add_srlg()
    elif basis == "risk_group":
        add_risk_group()
    else:
        add_physical()
        add_srlg()
        add_risk_group()
    return frozenset(keys)


def split_shared_keys(keys: FrozenSet[str]) -> tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Split namespaced keys into (shared_assets, shared_groups), stripping the
    namespace prefixes, for structured reporting."""
    assets: list[str] = []
    groups: list[str] = []
    for k in keys:
        if k.startswith(_PHYS):
            assets.append(k[len(_PHYS):])
        elif k.startswith(_NODE):
            assets.append(k[len(_NODE):])
        elif k.startswith(_SRLG):
            groups.append(k[len(_SRLG):])
        elif k.startswith(_RG):
            groups.append(k[len(_RG):])
    return tuple(sorted(assets)), tuple(sorted(groups))


def service_asset_set(
    model: NetworkModel, service_id: str, *, which: str,
) -> FrozenSet[str]:
    """Return the full asset footprint of a service's `working` or
    `protection` path. Raises KeyError on unknown service."""
    svc = model.get_service(service_id)
    if which == "working":
        return _path_asset_set(model, svc.working_path)
    if which == "protection":
        return _path_asset_set(model, svc.protection_path)
    raise ValueError(f"which must be 'working' or 'protection', got {which!r}")


def compute_exposure(
    model: NetworkModel, service_id: str, risk_group_id: str,
) -> ExposureResult:
    """Intersect a service's working+protection asset footprints with a
    risk group. Unknown asset ids in the risk group miss silently."""
    rg = model.get_risk_group(risk_group_id)
    rg_assets = frozenset(rg.asset_ids)
    working = service_asset_set(model, service_id, which="working")
    protection = service_asset_set(model, service_id, which="protection")
    w_hit = tuple(sorted(working & rg_assets))
    p_hit = tuple(sorted(protection & rg_assets))
    return ExposureResult(
        service_id=service_id,
        risk_group_id=risk_group_id,
        working_intersects=bool(w_hit),
        protection_intersects=bool(p_hit),
        both_intersect=bool(w_hit) and bool(p_hit),
        working_intersection=w_hit,
        protection_intersection=p_hit,
    )
