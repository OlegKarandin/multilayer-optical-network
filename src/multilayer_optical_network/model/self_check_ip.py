"""Self-check rules that need the IP layer. See ``self_check.py``."""
from __future__ import annotations

import functools
import inspect
from dataclasses import dataclass
from itertools import chain
from typing import (
    TYPE_CHECKING, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple,
)

from . import self_check
from .self_check import BrokenRule, Rule
from .spectrum import SpectrumGrid

if TYPE_CHECKING:
    from .ip_assets import Service
    from .network import NetworkModel


def ip_rules(model: "NetworkModel") -> Iterator[BrokenRule]:
    yield from _ip_links(model)
    yield from _service_paths(model)


def _ip_links(model: "NetworkModel") -> Iterator[BrokenRule]:
    for link in model._ip_links.values():
        lp = model._lightpaths.get(link.lightpath_id)
        if lp is None:
            yield BrokenRule(Rule.IP_LINK_WITHOUT_LIGHTPATH, link.id,
                             {"lightpath_id": link.lightpath_id})
            continue
        routers = {model._routers[link.a_router].site, model._routers[link.z_router].site}
        ends = {model._oms[lp.oms_sequence[0]].src_node_id,
                model._oms[lp.oms_sequence[-1]].dst_node_id} if lp.oms_sequence else set()
        if routers != ends:
            yield BrokenRule(Rule.IP_LINK_SITES, link.id, {
                "router_sites": tuple(sorted(routers)), "lightpath_id": lp.id,
                "lightpath_ends": tuple(sorted(ends))})


def _walk(model: "NetworkModel", start: str,
          path: Iterable[str]) -> Tuple[List[Tuple[str, bool]], str]:
    """Follow IP links from router *start*: each link with whether it is crossed from its
    a_router to its z_router, and the router reached. Stops early at a removed link, or
    one that does not touch the router reached so far."""
    crossed: List[Tuple[str, bool]] = []
    at = start
    for link_id in path:
        link = model._ip_links.get(link_id)
        if link is None or at not in (link.a_router, link.z_router):
            break
        forward = at == link.a_router
        crossed.append((link_id, forward))
        at = link.z_router if forward else link.a_router
    return crossed, at


def _service_paths(model: "NetworkModel") -> Iterator[BrokenRule]:
    """A path whose links all exist connects the service's two routers. A path naming a
    removed link is legal (see ``remove_ip_link``)."""
    for svc in model._services.values():
        for which, path in (("working", svc.working_path),
                            ("protection", svc.protection_path)):
            if not path or any(link_id not in model._ip_links for link_id in path):
                continue
            crossed, reached = _walk(model, svc.src_router, path)
            if len(crossed) < len(path) or reached != svc.dst_router:
                yield BrokenRule(Rule.SERVICE_PATH, svc.id, {
                    "which": which, "path": path, "reached": reached,
                    "dst_router": svc.dst_router})


# ---------------------------------------------------------------- what a solver returns
#
# A solver may be given a network that is already damaged; only damage in its answer counts.

def checked(rules: Callable[[Mapping[str, object], object], Iterable[BrokenRule]]):
    """Decorator for a solver with a `model` argument. While the self-check is on, the
    solver must leave that model as it was, and its answer must satisfy *rules*, which gets
    the call's arguments by name and the answer."""
    def decorate(solver):
        signature = inspect.signature(solver)

        @functools.wraps(solver)
        def run(*args, **kwargs):
            if not self_check.ENABLED:
                return solver(*args, **kwargs)
            call = signature.bind(*args, **kwargs)
            call.apply_defaults()
            before = call.arguments["model"].clone()
            answer = solver(*args, **kwargs)
            self_check.stop_if_broken(solver.__name__, chain(
                self_check.differences(before, call.arguments["model"]),
                rules(call.arguments, answer)))
            return answer
        return run
    return decorate


@dataclass(frozen=True)
class _NewLightpath:
    oms_sequence: Tuple[str, ...]
    ends: Tuple[str, str]              # the sites it is meant to connect
    slot: Optional[int] = None         # None: the solver only chose a route


@dataclass(frozen=True)
class _Path:
    """A service's path in an answer: lightpaths it reuses and lightpaths to light."""
    name: str
    new: Tuple[_NewLightpath, ...] = ()
    reused: Tuple[str, ...] = ()


def _placed(name: str, new_runs, reused: Iterable[str]) -> _Path:
    return _Path(name, tuple(_NewLightpath(r.oms_sequence, (r.src_node, r.dst_node), r.lam)
                             for r in new_runs), tuple(reused))


def _group_members(model: "NetworkModel", avoid: Optional[Mapping]) -> Set[str]:
    """Every asset an `avoid` constraint rules out."""
    avoid = avoid or {}
    out = set(avoid.get("assets") or ())
    for group_id in avoid.get("srlgs") or ():
        if group_id in model._srlgs:
            out.update(model._srlgs[group_id].asset_ids)
    for group_id in avoid.get("risk_groups") or ():
        if group_id in model._risk_groups:
            out.update(model._risk_groups[group_id].asset_ids)
    return out


def _sites(model: "NetworkModel", oms_sequence: Iterable[str]) -> Set[str]:
    return {site for oms_id in oms_sequence
            for site in (model._oms[oms_id].src_node_id, model._oms[oms_id].dst_node_id)}


def _connects(model: "NetworkModel", new: _NewLightpath) -> bool:
    at, end = new.ends
    for oms_id in new.oms_sequence:
        oms = model._oms.get(oms_id)
        if oms is None or oms.src_node_id != at:
            return False
        at = oms.dst_node_id
    return at == end and bool(new.oms_sequence)


def _path_is_usable(model: "NetworkModel", path: _Path,
                    forbidden: Set[str]) -> Iterator[BrokenRule]:
    """Each lightpath of *path* exists or can be lit, and needs nothing *forbidden*."""
    slots = SpectrumGrid.default().num_slots
    for i, new in enumerate(path.new):
        name = f"{path.name} new {i}"
        if not _connects(model, new):
            yield BrokenRule(Rule.BROKEN_ROUTE, name,
                             {"oms_sequence": new.oms_sequence, "ends": new.ends})
            continue
        if new.slot is not None and not 0 <= new.slot < slots:
            yield BrokenRule(Rule.OFF_GRID, name, {"slot": new.slot})
        hit = forbidden & (self_check.dependencies(model, new.oms_sequence)
                           | _sites(model, new.oms_sequence))
        if hit:
            yield BrokenRule(Rule.FORBIDDEN_ASSET, name, {"assets": tuple(sorted(hit))})
    for lp_id in path.reused:
        lp, qot = model._lightpaths.get(lp_id), model._qot_state.get(lp_id)
        if lp is None or qot is None or not qot.margin_db >= 0:
            yield BrokenRule(Rule.REUSED_NOT_UP, f"{path.name} {lp_id}", {
                "exists": lp is not None, "margin_db": qot.margin_db if qot else None})
            continue
        hit = forbidden & (self_check.dependencies(model, lp.oms_sequence)
                           | _sites(model, lp.oms_sequence) | model._names_riding(lp_id))
        if hit:
            yield BrokenRule(Rule.FORBIDDEN_ASSET, f"{path.name} {lp_id}",
                             {"assets": tuple(sorted(hit))})


def _lit(model: "NetworkModel") -> Dict[str, Tuple[Tuple[str, ...], int]]:
    """Each lightpath's lines and slot, on the grid every solver uses."""
    grid = SpectrumGrid.default()
    return {lp.id: (lp.oms_sequence,
                    round((lp.center_freq_hz - grid.anchor_hz) / grid.spacing_hz))
            for lp in model._lightpaths.values()}


def _new_clashes(model: "NetworkModel", paths: Iterable[_Path]) -> Iterator[BrokenRule]:
    """*paths* are to be lit together, next to what *model* already has."""
    new = {f"{path.name} new {i}": (run.oms_sequence, run.slot)
           for path in paths for i, run in enumerate(path.new)
           if run.slot is not None and _connects(model, run)}
    return self_check.wavelength_clashes(
        model, {**_lit(model), **new}, new,
        both_directions=self_check.WAVELENGTH_TAKEN_IN_BOTH_DIRECTIONS)


def _shared(model: "NetworkModel", a: _Path, b: _Path, ends: Tuple[str, str], basis: str,
            level: str) -> Iterator[BrokenRule]:
    """What two paths that should be disjoint have in common. Their own end sites do not
    count, and below node level neither does a site they both pass."""
    def footprint(path: _Path) -> Tuple[Set[str], Set[str]]:
        lines = [oms_id for new in path.new for oms_id in new.oms_sequence]
        names: Set[str] = set()
        for lp_id in path.reused:
            lines += model._lightpaths[lp_id].oms_sequence
            names |= model._names_riding(lp_id)
        return ((self_check.dependencies(model, lines) | names) - {f"roadm_{e}" for e in ends},
                _sites(model, lines) - set(ends))

    (assets_a, sites_a), (assets_b, sites_b) = footprint(a), footprint(b)
    shared: Set[str] = set()
    if basis in ("physical", "union"):
        shared |= assets_a & assets_b
        if level == "node":
            shared |= sites_a & sites_b
        else:
            shared -= set(model._roadms)
    groups = {"srlg": [model._srlgs], "risk_group": [model._risk_groups],
              "union": [model._srlgs, model._risk_groups]}.get(basis, [])
    for registry in groups:
        shared.update(g.id for g in registry.values()
                      if assets_a & set(g.asset_ids) and assets_b & set(g.asset_ids))
    if shared:
        yield BrokenRule(Rule.PATHS_SHARE, f"{a.name} / {b.name}", {
            "shared": tuple(sorted(shared)), "basis": basis, "level": level})


def _paths_are_sound(model: "NetworkModel", paths: Iterable[_Path], forbidden: Set[str],
                     ends: Tuple[str, str], disjoint: Optional[Tuple[str, str]],
                     ) -> Iterator[BrokenRule]:
    """*disjoint*: the (basis, level) under which two paths may share nothing, or None."""
    paths = list(paths)
    problems = [list(_path_is_usable(model, path, forbidden)) for path in paths]
    yield from chain.from_iterable(problems)
    # A path that does not exist has no footprint to compare.
    exist = not any(r.rule in (Rule.BROKEN_ROUTE, Rule.REUSED_NOT_UP)
                    for r in chain.from_iterable(problems))
    if disjoint and len(paths) == 2 and exist:
        yield from _shared(model, *paths, ends, *disjoint)


def routing_rules(call: Mapping, answer) -> Iterator[BrokenRule]:
    """`route_service` and `compute_restoration`: each candidate alone, each pair together."""
    model, service_id = call["model"], call["service_id"]
    svc = model._services[service_id]
    ends = (model._routers[svc.src_router].site, model._routers[svc.dst_router].site)
    forbidden = _group_members(model, call.get("avoid")) | model._failed_assets
    for i, c in enumerate(answer.candidates):
        path = _placed(f"{service_id} candidate {i}", c.new_lightpaths, c.reused_lightpaths)
        yield from _paths_are_sound(model, [path], forbidden, ends, None)
        yield from _new_clashes(model, [path])
    for i, pair in enumerate(getattr(answer, "pairs", ())):
        paths = [_placed(f"{service_id} pair {i} {which}", c.new_lightpaths,
                         c.reused_lightpaths)
                 for which, c in (("working", pair.working), ("protection", pair.protection))]
        promised = pair.disjoint or not call["best_effort"]
        yield from _paths_are_sound(model, paths, forbidden, ends,
                                    (call["basis"], call["level"]) if promised else None)
        yield from _new_clashes(model, paths)


def _promised_disjoint(demand: Mapping) -> Optional[Tuple[str, str]]:
    constraints = demand.get("constraints") or {}
    if not demand.get("protected") or constraints.get("best_effort"):
        return None
    return constraints.get("basis", "physical"), constraints.get("level", "link")


def rsa_rules(call: Mapping, answer) -> Iterator[BrokenRule]:
    """`solve_rsa`: all placements are lit together."""
    model = call["model"]
    demands = {d["id"]: d for d in call["demands"]}
    everything: List[_Path] = []
    for placement in answer.placements:
        demand = demands[placement.demand_id]
        ends = (demand["src"], demand["dst"])
        paths = [_Path(f"{placement.demand_id} {which}",
                       (_NewLightpath(a.oms_path.oms_sequence, ends, a.slot_index),))
                 for which, a in (("working", placement.working),
                                  ("protection", placement.protection)) if a is not None]
        avoid = (demand.get("constraints") or {}).get("avoid")
        yield from _paths_are_sound(
            model, paths, _group_members(model, avoid) | model._failed_assets, ends,
            _promised_disjoint(demand))
        everything += paths
    yield from _new_clashes(model, everything)


def allocation_rules(call: Mapping, answer) -> Iterator[BrokenRule]:
    """The packer behind `solve_allocation` and `solve_allocation_model`: the network it
    returns is compared with the one it was given."""
    before: "NetworkModel" = call["model"]
    result, after = answer
    demands = {d["id"]: d for d in call["demands"]}
    for placement in result.placements:
        demand = demands[placement.demand_id]
        paths = [_placed(f"{placement.demand_id} working", placement.new_lightpaths,
                         placement.reused_lightpaths)]
        if placement.protection_new or placement.protection_reused:
            paths.append(_placed(f"{placement.demand_id} protection",
                                 placement.protection_new, placement.protection_reused))
        avoid = (demand.get("constraints") or {}).get("avoid")
        yield from _paths_are_sound(after, paths, _group_members(before, avoid),
                                    (demand["src"], demand["dst"]),
                                    _promised_disjoint(demand))
    new = [lp for lp in after._lightpaths.values() if lp.id not in before._lightpaths]
    for lp in new:
        hit = before._failed_assets & (self_check.dependencies(after, lp.oms_sequence)
                                       | _sites(after, lp.oms_sequence))
        if hit:
            yield BrokenRule(Rule.FORBIDDEN_ASSET, lp.id, {"assets": tuple(sorted(hit))})
    yield from self_check.wavelength_clashes(
        after, _lit(after), {lp.id for lp in new},
        both_directions=self_check.WAVELENGTH_TAKEN_IN_BOTH_DIRECTIONS)
    yield from _new_overloads(before, after, result)


def building_rules(call: Mapping, answer) -> Iterator[BrokenRule]:
    """`build_operating_network`: the packed network once more, after its signal quality
    was computed for the load it ended up with."""
    if answer.allocation is None:
        return iter(())
    return allocation_rules({"model": call["model"], "demands": answer.demands},
                            (answer.allocation, answer.model))


def path_rules(call: Mapping, answer) -> Iterator[BrokenRule]:
    """`compute_paths` and `compute_disjoint_paths`: routes without a wavelength."""
    model, ends = call["model"], (call["src"], call["dst"])
    avoid = (call["constraints"] or {}).get("avoid")
    forbidden = _group_members(model, avoid) | model._failed_assets
    if hasattr(answer, "paths"):
        routes, disjoint = answer.paths, None
    else:
        routes = [p for p in (answer.path_a, answer.path_b) if p is not None]
        promised = answer.disjoint or not call["best_effort"]
        disjoint = (call["basis"], call["level"]) if promised else None
    paths = [_Path(f"{ends[0]}->{ends[1]} route {i}", (_NewLightpath(r.oms_sequence, ends),))
             for i, r in enumerate(routes)]
    yield from _paths_are_sound(model, paths, forbidden, ends, disjoint)


# ----------------------------------------------------------------------------- IP load

_LOAD_TOLERANCE_GBPS = 1e-6


def _crossings(model: "NetworkModel", svc: "Service",
               path: Tuple[str, ...]) -> List[Tuple[str, bool]]:
    """Each link of *path* and its direction. A removed link hides the direction of what
    follows, so the rest is walked back from the destination."""
    crossed, _ = _walk(model, svc.src_router, path)
    back, _ = _walk(model, svc.dst_router, reversed(path[len(crossed):]))
    return crossed + [(link_id, not forward) for link_id, forward in back]


def overloads(model: "NetworkModel") -> Iterator[BrokenRule]:
    """Links that working traffic plus reservations fill beyond the lightpath's full rate,
    counted separately for each direction (decided 2026-12-15; the validator still adds the
    two directions up, so it may report an overload that this does not)."""
    load: Dict[Tuple[str, bool], float] = {}
    for svc in model._services.values():
        for path in (svc.working_path, svc.protection_path):
            for crossing in _crossings(model, svc, path):
                load[crossing] = load.get(crossing, 0.0) + svc.demand_gbps
    for (link_id, forward), gbps in load.items():
        link = model._ip_links[link_id]
        qot = model._qot_state.get(link.lightpath_id)
        if qot is None:
            continue                                  # not computed yet: rate unknown
        mode = model.modes.get(model._lightpaths[link.lightpath_id].mode_id)
        rate = mode.bitrate_gbps if qot.margin_db >= 0 else 0.0
        if gbps > rate + _LOAD_TOLERANCE_GBPS:
            yield BrokenRule(Rule.OVERLOAD, link_id, {
                "from_router": link.a_router if forward else link.z_router,
                "load_gbps": gbps, "rate_gbps": rate})


def _new_overloads(before: "NetworkModel", after: "NetworkModel",
                   result) -> Iterator[BrokenRule]:
    """Overloads that *before* did not have, or had less of, and that the answer does not
    admit: a demand carried only in part overloads its links by design, and a lightpath
    that turned out infeasible is named in `violations`."""
    old = {(r.asset_id, r.detail["from_router"]): r.detail["load_gbps"]
           for r in overloads(before)}
    infeasible = {v.asset_id for v in result.violations}
    admitted = {link.id for link in after._ip_links.values()
                if link.lightpath_id in infeasible}
    for p in result.placements:
        svc = after._services.get(p.demand_id)
        if svc is not None and p.shortfall_gbps > 0:
            admitted.update(svc.working_path, svc.protection_path)
    for r in overloads(after):
        known = old.get((r.asset_id, r.detail["from_router"]), 0.0)
        if r.asset_id not in admitted and r.detail["load_gbps"] > known + _LOAD_TOLERANCE_GBPS:
            yield r
