"""Disjointness over multilayer Placements.

A Placement's physical footprint is the union of the OMS its reused lightpaths
traverse AND the OMS its new runs light. Flattening reused lightpaths to their
oms_sequence (never treating a lightpath id as opaque) is the load-bearing step:
two different lightpaths sharing a fiber must read as correlated.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, replace
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from .network import NetworkModel
from .multilayer_graph import Placement, lpe_edges
from .exposure import lightpath_names, path_basis_keys, split_shared_keys
from .placement_common import _harvest_placements
from .spectrum import (
    FillPolicy, SpectrumGrid, build_spectrum_state, first_fit_slot, reserve,
)


def placement_footprint_keys(model: NetworkModel, placement: Placement, *,
                             basis: str, level: str,
                             endpoints: "tuple[str, str] | None" = None,
                             ) -> frozenset[str]:
    """`endpoints`, when given as (src_node, dst_node), is passed through to
    path_basis_keys verbatim rather than letting it infer the path's mandated
    endpoints positionally from the flattened oms_sequence -- Placement stores
    reused_lightpaths and new_lightpaths as separate tuples with no shared
    traversal-order information, so for a hybrid placement (both non-empty)
    the concatenation below is NOT reliably in true physical order, and
    positional inference can silently exclude the wrong node."""
    oms_seq: List[str] = []
    for lp_id in placement.reused_lightpaths:
        oms_seq += list(model.get_lightpath(lp_id).oms_sequence)
    for run in placement.new_lightpaths:
        oms_seq += list(run.oms_sequence)
    return path_basis_keys(model, tuple(oms_seq), basis=basis, level=level,
                           endpoints=endpoints,
                           names=lightpath_names(model, placement.reused_lightpaths))


@dataclass(frozen=True)
class PlacementPair:
    working: Placement
    protection: Placement
    disjoint: bool
    shared_assets: Tuple[str, ...]
    shared_groups: Tuple[str, ...]
    overlap: int                 # count of shared namespaced keys (S6-8 semantics)


def disjoint_pairs(model: NetworkModel, candidates, *, basis: str, level: str,
                   best_effort: bool, top_n: Optional[int],
                   endpoints: "tuple[str, str] | None" = None,
                   ) -> List[PlacementPair]:
    """O(k^2) pairwise scan. Fully-disjoint pairs (shared == empty) first; if none
    and best_effort, min-overlap pairs (ranked by count of shared keys, S6-8 —
    count of namespaced keys, not physical severity). Returns up to top_n pairs
    (all of them when top_n is None).

    `endpoints`, when given as (src_node, dst_node) -- the demand's TRUE
    optical endpoints -- is passed through to placement_footprint_keys so
    endpoint exclusion never depends on a Placement's internal storage order
    (see placement_footprint_keys' docstring)."""
    keyed = [(c, placement_footprint_keys(model, c, basis=basis, level=level,
                                          endpoints=endpoints))
             for c in candidates]
    disjoint: List[PlacementPair] = []
    overlapping: List[PlacementPair] = []
    for i in range(len(keyed)):
        ci, ki = keyed[i]
        for j in range(i + 1, len(keyed)):
            cj, kj = keyed[j]
            shared = ki & kj
            if not shared:
                disjoint.append(PlacementPair(ci, cj, True, (), (), 0))
            else:
                assets, groups = split_shared_keys(shared)
                overlapping.append(
                    PlacementPair(ci, cj, False, assets, groups, len(shared)))
    if disjoint:
        return disjoint[:top_n]
    if best_effort and overlapping:
        overlapping.sort(key=lambda p: p.overlap)
        return overlapping[:top_n]
    return []


# Widest candidate frontier search_pairs asks for. place_demands' own route budget is
# the same size, so asking for more would find nothing new.
_MAX_PAIR_FRONTIER = 64


@dataclass(frozen=True)
class PairSearch:
    pairs: Tuple[PlacementPair, ...]
    any_route: bool          # False: not even one feasible route
    exhaustive: bool         # False: a search limit was hit, so "no pair" is not proven


def search_pairs(model: NetworkModel, qot, g, *, src: str, dst: str, demand_gbps: float,
                 basis: str, level: str, best_effort: bool, top_n: int, k: int,
                 grid: SpectrumGrid, fill_policy: FillPolicy = FillPolicy.FULL) -> PairSearch:
    """Up to `top_n` working/protection pairs for one demand over the layered graph *g*.

    Starts from the `k` cheapest routes and widens until a disjoint pair turns up or the
    routes run out: the cheapest few often share one span, which says nothing about
    whether a disjoint pair exists. Only then does `best_effort` settle for the pair
    sharing least. Every pair returned can be lit and loaded as given."""
    from .objective import placement_materializable

    def usable(routes, allow_overlap: bool) -> Tuple[PlacementPair, ...]:
        pairs = disjoint_pairs(model, routes, basis=basis, level=level,
                               best_effort=allow_overlap, top_n=None,
                               endpoints=(src, dst))
        return tuple(itertools.islice(
            _usable_pairs(model, qot, g, pairs, demand_gbps, grid, fill_policy), top_n))

    while True:
        truncation: dict = {}
        routes = [p for p in _harvest_placements(
                      model, qot, g, src, dst, demand_gbps, k, fill_policy=fill_policy,
                      grid=grid, truncation=truncation)
                  if placement_materializable(model, p)]
        pairs = usable(routes, allow_overlap=False)
        if pairs or not truncation or k >= _MAX_PAIR_FRONTIER:
            break
        k = min(2 * k, _MAX_PAIR_FRONTIER)
    if not pairs and best_effort:
        pairs = usable(routes, allow_overlap=True)
    return PairSearch(pairs, bool(routes), not truncation)


def _directions(placement: Placement) -> Tuple[Tuple[str, str], ...]:
    """(lightpath, site entered at) for each lightpath the placement reuses."""
    return tuple(zip(placement.reused_lightpaths, placement.reused_from, strict=True))


def _usable_pairs(model, qot, g, pairs: Iterable[PlacementPair], demand_gbps: float,
                  grid: SpectrumGrid, fill_policy: FillPolicy) -> Iterator[PlacementPair]:
    """The pairs whose two legs can exist at the same time. Each leg was placed as if
    alone; legs that overlap (best effort, or a basis that ignores the shared span) may
    want the same wavelength, or the same spare capacity in the same direction."""
    spectrum = build_spectrum_state(model, grid)
    residual = {(d["lightpath_id"], u[1]): d["residual_gbps"] for u, _, d in lpe_edges(g)}
    for pair in pairs:
        both = set(_directions(pair.working)) & set(_directions(pair.protection))
        booked = pair.working.restored_gbps + pair.protection.restored_gbps
        if any(booked > residual[direction] for direction in both):
            continue
        protection = _clear_of(model, qot, pair.working, pair.protection, spectrum,
                               residual, demand_gbps, grid, fill_policy)
        if protection is not None:
            yield replace(pair, protection=protection)


def _clear_of(model, qot, working: Placement, protection: Placement,
              spectrum: Dict[str, int], residual: Dict[Tuple[str, str], float],
              demand_gbps: float, grid: SpectrumGrid,
              fill_policy: FillPolicy) -> Optional[Placement]:
    """*protection* on wavelengths *working* does not use, or None if there are none.
    A run that has to move is re-evaluated, since GSNR depends on the wavelength."""
    from .allocation import _best_feasible_mode, _build_loading
    taken: Dict[str, int] = {}
    for run in working.new_lightpaths:
        reserve(model, taken, run.oms_sequence, run.lam)
    if not any(taken.get(oms, 0) >> run.lam & 1
               for run in protection.new_lightpaths for oms in run.oms_sequence):
        return protection
    ref_mode = model.modes.list()[0].id
    runs = []
    for run in protection.new_lightpaths:
        slot = first_fit_slot(spectrum, run.oms_sequence, grid, extra_state=taken)
        if slot is None:
            return None
        if slot != run.lam:
            lit = {oms: spectrum.get(oms, 0) | taken.get(oms, 0) for oms in run.oms_sequence}
            loading = _build_loading(grid, lit, run.oms_sequence, slot, ref_mode, fill_policy)
            mode, gsnr, estimated = _best_feasible_mode(
                model, qot, run.oms_sequence, loading, ref_mode)
            if mode is None:
                return None
            run = replace(run, lam=slot, mode_id=mode.id, gsnr_db=gsnr,
                          bitrate_gbps=mode.bitrate_gbps, gsnr_estimated=estimated)
        reserve(model, taken, run.oms_sequence, slot)
        runs.append(run)
    restored = min(demand_gbps, *(r.bitrate_gbps for r in runs),
                   *(residual[direction] for direction in _directions(protection)))
    return replace(protection, new_lightpaths=tuple(runs), restored_gbps=restored,
                   shortfall_gbps=max(0.0, demand_gbps - restored))
