"""The central dominance property: merging layers must not lose a route.

`maximal_slot_classes` keeps only maximal free-slot signatures (a signature is the set
of OMS on which a slot is free). The claim is that a dominated layer contributes no
route a maximal layer doesn't. The reference graph keeps one layer per DISTINCT
signature, so it differs from the merged graph only by the dominance filter; both sides
run the same enumeration code.

Two limits on the comparison:
- Enumeration stops after `_PATH_BUDGET` routes and breaks cost ties arbitrarily, so the
  merged side gets a larger budget. Otherwise a tie at the limit reads as a lost route.
- Routes that pass a node twice are left out. With several layers a path can revisit a
  node on another layer, so the reference finds a few such detours and one merged layer
  does not. They are never better than the direct route."""
import json

import pytest

from multilayer_optical_network.data import reference_state, reference_topology
from multilayer_optical_network.model import multilayer_graph as mg
from multilayer_optical_network.model.modes import default_modes
from multilayer_optical_network.model.multilayer_graph import (
    SlotClass, build_layered_graph, place_demands,
)
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.spectrum import SpectrumGrid
from multilayer_optical_network.model.topology_import import model_from_abstract_graph
from multilayer_optical_network.state_file import load_model_from_state_file


class _FlatQot:
    """Route-agnostic GSNR: this test is about the ROUTE SET, not physics."""
    def __call__(self, *, oms_sequence, direction, mode_id, loading):
        return QoTState(gsnr_db=30.0, osnr_db=40.0, margin_db=10.0)


def _distinct_slot_classes(non_forbidden, spectrum, grid):
    """Reference layer selection: one class per distinct non-empty signature, with no
    maximality filter."""
    slots_by_sig = {}
    for lam in range(grid.num_slots):
        sig = frozenset(o.id for o in non_forbidden
                        if not ((spectrum.get(o.id, 0) >> lam) & 1))
        if sig:
            slots_by_sig.setdefault(sig, []).append(lam)
    return tuple(SlotClass(class_id=i, slots=tuple(slots), oms_ids=sig)
                 for i, (sig, slots) in enumerate(slots_by_sig.items()))


def _german17():
    graph = json.loads(
        reference_topology("german_17").read_text(encoding="utf-8"))["graph"]
    return model_from_abstract_graph(graph, modes=default_modes())


def _german17_packaged():
    return load_model_from_state_file(
        reference_topology("german_17"), reference_state("german_17"),
        modes=default_modes())


def _route_set(model, *, src, dst, policy, forbidden, grid):
    g = build_layered_graph(model, forbidden_assets=forbidden, grid=grid)
    res = place_demands(model, g, _FlatQot(), src=src, dst=dst,
                        demand_gbps=100.0, policy=policy, k=200, grid=grid)
    return {(p.reused_lightpaths,
             tuple(r.oms_sequence for r in p.new_lightpaths)) for p in res}


def _visits_each_node_once(model, route) -> bool:
    omses = [model.get_oms(o) for run in route[1] for o in run]
    sources = [o.src_node_id for o in omses]
    targets = [o.dst_node_id for o in omses]
    return len(set(sources)) == len(sources) and len(set(targets)) == len(targets)


def _assert_merging_loses_no_route(monkeypatch, model, **query):
    with monkeypatch.context() as m:
        m.setattr(mg, "maximal_slot_classes", _distinct_slot_classes)
        reference = _route_set(model, **query)
    with monkeypatch.context() as m:
        m.setattr(mg, "_PATH_BUDGET", 160)
        merged = _route_set(model, **query)
    expected = {r for r in reference if _visits_each_node_once(model, r)}
    assert len(expected) > 10, "reference found too few routes to compare"
    assert not (expected - merged), sorted(expected - merged)


PAIRS = [("0", "5"), ("1", "9"), ("3", "12"), ("7", "16"), ("2", "11")]


@pytest.mark.parametrize("src,dst", PAIRS)
@pytest.mark.parametrize("policy", ["groom_or_new", "new_only"])
@pytest.mark.parametrize("forbidden", [frozenset(), frozenset({"oms_0_3"})])
def test_merging_layers_loses_no_route_on_the_loaded_network(
        monkeypatch, src, dst, policy, forbidden):
    """Only the loaded network is used: on an empty one every slot has the same
    signature, so there is nothing to merge."""
    _assert_merging_loses_no_route(
        monkeypatch, _german17_packaged(), src=src, dst=dst, policy=policy,
        forbidden=forbidden, grid=SpectrumGrid.default())


def test_merged_graph_is_much_smaller():
    """The measured payoff on the packaged topology: one maximal layer instead of the
    cap heuristic's several, and a graph that stays flat as the network fills."""
    model = _german17()
    g = build_layered_graph(model)
    assert len(g.graph["slot_classes"]) == 1
    assert g.number_of_nodes() < 60      # was 175 under the cap heuristic


def _fill_first_fit(model, grid, *, fraction: float) -> None:
    """Light lightpaths on first-fit slots along random-ish 2-hop routes until
    `fraction` of (OMS, slot) pairs are occupied. Deterministic: OMS are walked in
    model order, no RNG.

    Genuinely 2-hop, chaining each OMS `a` with the first continuator OMS `b`
    sharing its dst node (`by_src[a.dst_node_id]`), because a 1-hop version (one
    lightpath per single OMS, round-robin) provably CANNOT ever produce more than
    one maximal signature here: first-fit on an independent single-OMS state always
    fills each OMS's slots contiguously from 0, so every OMS's free set is a simple
    suffix {k, k+1, ..., num_slots-1} for its own fill count k. Free-sets that are
    all suffixes of the same axis are totally ordered by inclusion (a chain), and a
    chain's dominance-maximal filter always collapses to exactly one top element —
    confirmed empirically on this topology up to fraction=0.995, still 1 class, see
    task-B4-report.md. Sharing OMS across 2-hop routes breaks that independence
    (a slot free on `a` alone can still be blocked by `b`'s occupancy), which is
    what makes several incomparable signatures possible, matching this function's
    own original docstring text (2-hop) that the literal 1-hop code contradicted."""
    from multilayer_optical_network.model.assets import Lightpath
    from multilayer_optical_network.model.spectrum import (
        build_spectrum_state, first_fit_slot,
    )
    oms_list = model.list_oms()
    oms_ids = [o.id for o in oms_list]
    by_src: dict = {}
    for o in oms_list:
        by_src.setdefault(o.src_node_id, []).append(o)
    target = int(len(oms_ids) * grid.num_slots * fraction)
    i = 0
    mode = model.modes.list()[0].id
    while i < len(oms_ids) * grid.num_slots:
        a = oms_list[i % len(oms_ids)]
        continuators = by_src.get(a.dst_node_id, [])
        b = next((o for o in continuators if o.dst_node_id != a.src_node_id), None)
        seq = (a.id, b.id) if b is not None else (a.id,)
        spectrum = build_spectrum_state(model, grid)
        if sum(lit.bit_count() for lit in spectrum.values()) >= target:
            break
        slot = first_fit_slot(spectrum, seq, grid)
        i += 1
        if slot is None:
            continue
        lp_id = f"fill{i}"
        model.add_lightpath(Lightpath(lp_id, seq, mode, grid.freq(slot)))
        model.set_qot_state(lp_id, QoTState(gsnr_db=30.0, osnr_db=40.0, margin_db=10.0))


def test_saturated_state_keeps_several_maximal_layers_and_loses_no_route(monkeypatch):
    """With no slot free everywhere, several signatures are maximal. More than one layer
    must be built, and the route set must still be complete. A 6-slot grid reaches this
    regime with far fewer lightpaths than the default 48."""
    model = _german17()
    grid = SpectrumGrid(anchor_hz=191.4e12, spacing_hz=100e9, num_slots=6)
    _fill_first_fit(model, grid, fraction=0.55)
    g = build_layered_graph(model, grid=grid)
    assert len(g.graph["slot_classes"]) > 1
    _assert_merging_loses_no_route(
        monkeypatch, model, src=PAIRS[0][0], dst=PAIRS[0][1], policy="new_only",
        forbidden=frozenset(), grid=grid)
