"""Deterministic propagation budget for the german_17 packer.

The packer's wall-clock is dominated by GNPy propagation (measured: 88-92 % of `_pack`
with empty caches and no estimates). Wall-clock is not
assertable in CI, but the NUMBER OF PROPAGATIONS is: it is a pure function of
the model, the frozen demand set and the cache keying, none of which involve
timing or floating-point luck.

So this test stubs the adapter's two propagation entry points with counting
fakes -- no GNPy, milliseconds to run -- and pins the count. Every caching or
frontier change shows up here as a hard before/after number.

Both stubs return a constant, comfortably-feasible GSNR so every candidate
route survives the physics filter. That maximizes candidate exploration, which
makes the count a stable upper bound and keeps it independent of the physics
numbers themselves (which the pinned gnpy version, not this test, owns).
"""
import json

from multilayer_optical_network.data import reference_topology
from multilayer_optical_network.model import allocation
from multilayer_optical_network.model.allocation import (
    make_adapter_evaluator, solve_allocation_model,
)
from multilayer_optical_network.model.modes import default_modes
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.qot_results import (
    HarvestCache, IncrementCache, QoTCache, QoTResultStore,
)
from multilayer_optical_network.model.spectrum import SpectrumGrid
from multilayer_optical_network.model.topology_import import model_from_abstract_graph
from tests.conftest import FIXTURES_DIR

# Propagations `solve_allocation_model` performs on german_17 with the frozen
# 22-demand set. UPDATE DELIBERATELY, in the commit that changes it, and say
# why in the commit message. A surprise change here is the point of the test.
#
# What keeps it low, each measured on this set on top of the ones before it:
#
#   352  harvest cache keyed by ids and direction
#   179  harvest cache keyed by physics only, so a symmetric span's two directions
#        share one entry. Not an exact half: 173 path/mode combinations are asked
#        for in both directions, 6 in only one.
#    69  an unprotected demand (~70% of the set) stops at the first candidate that
#        carries it in full. Protected ones need the whole frontier for a disjoint pair.
#    19  candidate routes are composed from per-OMS increments (the increment cache),
#        so a route over OMS already seen needs no propagation
#        (gnpy_adapter/composition.py)
#    28  the accepted estimates are verified exactly (objective.verify_and_reseed):
#        18 of the 23 new lightpaths are estimates, 36 calls for both directions, of
#        which 27 are already in the harvest cache.
#
# The stubs make the composed and the exact value disagree on almost every verified
# run: the exact path returns the flat `_STUB_GSNR_DB`, the composed one runs REAL
# endpoint-noise physics over near-zero increments. So `AllocationResult.violations` is
# non-empty here, which says nothing about the real error of the estimate.
PROPAGATION_BUDGET = 28

_STUB_GSNR_DB = 30.0


def _stub_state(model, mode_id):
    m = model.modes.get(mode_id)
    return QoTState(gsnr_db=_STUB_GSNR_DB, osnr_db=_STUB_GSNR_DB,
                    margin_db=_STUB_GSNR_DB - m.required_gsnr_db,
                    limiting_element_id=None)


def _german_17():
    graph = json.loads(
        reference_topology("german_17").read_text(encoding="utf-8"))["graph"]
    return model_from_abstract_graph(graph, modes=default_modes())


def _frozen_demands():
    path = FIXTURES_DIR / "german_17_demands_seed0.json"
    return json.loads(path.read_text(encoding="utf-8"))["demands"]


def test_german_17_pack_propagation_budget(monkeypatch):
    """Pin the propagation count of a full 22-demand pack."""
    calls = {"harvest": 0, "compute": 0}
    grid = SpectrumGrid.default()

    def _harvest(model, oms_sequence, direction, mode_id, full_comb, *,
                 capture_increments=False):
        calls["harvest"] += 1
        state = _stub_state(model, mode_id)
        vec = {s: state for s in range(grid.num_slots)}
        if capture_increments:
            # Near-zero-noise per-OMS increments (comfortably feasible, same
            # spirit as _STUB_GSNR_DB -- see the module docstring): the point
            # of this stub is to prove composition SKIPS a propagation when
            # it fires, not to reproduce _STUB_GSNR_DB's exact number.
            increments = {oms_id: {s: 0.0 for s in range(grid.num_slots)}
                         for oms_id in oms_sequence}
            return vec, increments
        return vec

    def _compute(**kw):
        calls["compute"] += 1
        return _stub_state(kw["model"], kw["mode_id"]), ""

    # allocation.py binds both names at import time (allocation.py:41), so the
    # patch must land on the allocation module, not on gnpy_adapter.adapter.
    monkeypatch.setattr(allocation, "harvest_qot", _harvest)
    monkeypatch.setattr(allocation, "compute_qot", _compute)

    model = _german_17()
    demands = _frozen_demands()
    inventory = {r.site: 10 ** 6 for r in model.list_routers()}
    qot = make_adapter_evaluator(model, QoTResultStore(), cache=QoTCache(),
                                 harvest_cache=HarvestCache(),
                                 increment_cache=IncrementCache())

    result, _work = solve_allocation_model(model, qot, demands, inventory)

    assert result.placements, "the harness must actually place demands"
    total = calls["harvest"] + calls["compute"]
    assert total == PROPAGATION_BUDGET, (
        f"propagation count changed: {total} "
        f"(harvest={calls['harvest']}, compute={calls['compute']}); "
        f"budget={PROPAGATION_BUDGET}. If this change is intended, update "
        f"PROPAGATION_BUDGET in this file and say why in the commit message.")
