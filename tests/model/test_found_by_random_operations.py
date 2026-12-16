"""Faults found by random sequences of operations (`random_operations.py`), each reduced to
the few steps that show it."""
import json
import math
from dataclasses import replace

import pytest

from multilayer_optical_network.gnpy_adapter import adapter
from multilayer_optical_network.model import self_check
from multilayer_optical_network.model.allocation import (
    solve_allocation, solve_allocation_model)
from multilayer_optical_network.model.assets import Lightpath
from multilayer_optical_network.model.commit import commit_plan, reconcile
from multilayer_optical_network.model.ip_assets import IPLink
from multilayer_optical_network.model.ip_routing import simulate_ip_routing
from multilayer_optical_network.model.objective import evaluate_objective
from multilayer_optical_network.model.plan import (
    Plan, PlanError, ProvisionLightpath, RerouteService, SetModulationFormat,
    TeardownLightpath, apply_op)
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.restoration import compute_restoration
from multilayer_optical_network.model.route_service import route_service
from multilayer_optical_network.model.snapshots import SnapshotStore
from multilayer_optical_network.model.solvers import SolverStatus
from multilayer_optical_network.model.validate import ViolationType as V, validate_plan
from multilayer_optical_network.model.whatif import inject_degradation, inject_failure
from multilayer_optical_network.state_file import StateFileError, dump_state, load_state
from tests.model.small_networks import GRID, ConstQot, fill_span, light, network, serve


def _unchanged(before, after):
    return not list(self_check.differences(before, after))


def _provision(name, *oms, slot=0, mode="100G", ends=None):
    a, z = ends or (oms[0].split("_")[1], oms[-1].split("_")[2])
    return ProvisionLightpath(
        Lightpath(f"lp-{name}", oms, mode, GRID.freq(slot)),
        IPLink(f"ip-{name}", f"router_{a}", f"router_{z}", f"lp-{name}"))


# ---------------------------------------------------------------- the cost after a failure

def _square_with_a_cut():
    m = network("AB", "BC", "CA", "AD", "DB")
    light(m, "ab", "oms_A_B")
    light(m, "ad", "oms_A_D", slot=5)
    serve(m, "s", "A", "B", working=("ip-ab",))
    inject_failure(m, ("oms_A_B",))
    return m


def test_a_failed_lightpath_does_not_make_every_cost_infinite():
    m = _square_with_a_cut()
    cost = evaluate_objective(m)
    assert cost.total_margin == pytest.approx(m.get_qot_state("lp-ad").margin_db)
    assert math.isfinite(cost.scalar)


def test_restoration_options_are_ranked_after_a_failure():
    options = compute_restoration(_square_with_a_cut(), ConstQot(), "s").candidates
    costs = [c.cost_vector["scalar"] for c in options]
    assert len(set(costs)) > 1 and costs == sorted(costs)
    assert all(math.isfinite(c) for c in costs)


def test_latency_and_risk_follow_the_path_the_service_rides():
    """The working path is down, so the service rides its protection path: two spans, on a
    lightpath with little margin."""
    m = network("AB", "BC", "CA")
    light(m, "ab", "oms_A_B")
    light(m, "acb", "oms_A_C", "oms_C_B", gsnr_db=6.0)       # margin 0.5 dB
    serve(m, "s", "A", "B", working=("ip-ab",), protection=("ip-acb",))
    assert evaluate_objective(m).added_latency == pytest.approx(0.005 * 80)
    assert evaluate_objective(m).services_at_risk == 0
    inject_failure(m, ("oms_A_B",))
    assert simulate_ip_routing(m).restored_services == ("s",)
    assert evaluate_objective(m).added_latency == pytest.approx(0.005 * 160)
    assert evaluate_objective(m).services_at_risk == 1


# ---------------------------------------------------------------- refused means unchanged

def test_a_refused_provision_leaves_nothing_behind():
    m = network("AB", "BC")
    light(m, "neighbour", "oms_A_B", slot=1)
    before = m.clone()
    with pytest.raises(PlanError):
        apply_op(m, _provision("new", "oms_A_B", ends="AC"))      # routers at the wrong site
    assert _unchanged(before, m)


def test_a_refused_degradation_leaves_nothing_behind():
    m = network("AB")
    before = m.clone()
    amp = next(iter(m._amplifiers))
    with pytest.raises(KeyError):
        inject_degradation(m, store=QoTResultStore(), asset_id=amp, nf_delta=1.0,
                           loss_delta=1.0)                        # an amplifier is no fiber
    assert _unchanged(before, m)


# ---------------------------------------------------------------- names that come back

def test_an_ip_link_cannot_take_a_name_that_breaks_a_service_path():
    """`ip-ab` is torn down and a link of that name is lit elsewhere. The service still
    names it, and read as connected although its path no longer was one."""
    m = network("AB", "BC", "CD")
    light(m, "ab", "oms_A_B")
    light(m, "bc", "oms_B_C")
    serve(m, "s", "A", "C", working=("ip-ab", "ip-bc"))
    m.remove_lightpath("lp-ab")
    with pytest.raises(PlanError, match="service 's'"):
        apply_op(m, _provision("ab", "oms_C_D"))
    apply_op(m, _provision("ab", "oms_A_B", slot=3))              # between the same sites: fine
    assert simulate_ip_routing(m).dropped_services == ()


def test_a_name_is_also_refused_while_the_rest_of_the_path_is_gone():
    m = network("AB", "BC", "CD")
    light(m, "ab", "oms_A_B")
    light(m, "bc", "oms_B_C")
    serve(m, "s", "A", "C", working=("ip-ab", "ip-bc"))
    m.remove_lightpath("lp-ab")
    m.remove_lightpath("lp-bc")
    with pytest.raises(PlanError, match="service 's'"):
        apply_op(m, _provision("bc", "oms_A_B"))
    apply_op(m, _provision("bc", "oms_B_C"))
    apply_op(m, _provision("ab", "oms_A_B"))


def test_removing_the_failed_ip_link_lets_the_lightpath_recover():
    m = network("AB")
    light(m, "ab", "oms_A_B")
    inject_failure(m, ("ip-ab",))
    m.remove_ip_link("ip-ab")
    assert m.failed_assets() == frozenset()
    assert "lp-ab" not in m._qot_state                            # to be computed again


def test_a_lightpath_lit_again_under_a_failed_name_is_not_failed():
    m = network("AB")
    light(m, "ab", "oms_A_B")
    inject_failure(m, ("lp-ab", "ip-ab", "oms_B_A"))
    m.remove_lightpath("lp-ab")
    assert m.failed_assets() == {"oms_B_A"}


# ---------------------------------------------------------------- state files

def _reloaded(m, *spans):
    new = network(*spans)
    new.modes = m.modes
    load_state(new, json.loads(json.dumps(dump_state(m, fingerprint="x", meta={}))))
    return new


def test_a_network_with_a_removed_ip_link_survives_saving():
    m = network("AB", "BC")
    light(m, "ab", "oms_A_B")
    light(m, "bc", "oms_B_C")
    serve(m, "s", "A", "C", working=("ip-ab", "ip-bc"), protection=("ip-ab", "ip-bc"))
    m.remove_lightpath("lp-ab")
    assert _unchanged(m, _reloaded(m, "AB", "BC"))


def test_a_state_file_naming_an_unknown_ip_link_is_still_refused():
    m = network("AB")
    light(m, "ab", "oms_A_B")
    serve(m, "s", "A", "B", working=("ip-ab",))
    doc = dump_state(m, fingerprint="x", meta={})
    doc["services"][0]["working_path"] = ["ip-typo"]
    with pytest.raises(StateFileError, match="ip-typo"):
        load_state(network("AB"), doc)


# ---------------------------------------------------------------- snapshots

def test_a_new_snapshot_is_never_the_one_evicted():
    store = SnapshotStore(network("AB"), max_snapshots=1)
    store.restore(store.create())                                 # this one is now protected
    sid = store.create()
    assert store.get(sid) is not None


def test_a_commit_stays_in_sync_in_a_store_of_one():
    m = network("AB")
    store = SnapshotStore(m, max_snapshots=1)
    store.restore(store.create())
    done = commit_plan(store, Plan((_provision("new", "oms_A_B"),)), dry_run=False,
                       store_results=QoTResultStore(), confirm=True,
                       recompute=lambda model, results: None)
    assert reconcile(store, done.intended_snapshot_id).in_sync


# ---------------------------------------------------------------- packing demands

def test_a_later_demand_can_still_use_a_lightpath_that_was_there_before():
    """The first demand lights a lightpath next to `lp-ac`, which wiped the recorded quality
    of `lp-ac`; the second demand then lit a new lightpath instead of reusing it."""
    m = network("AB", "AC")
    light(m, "ac", "oms_A_C", mode="400G")
    demands = [
        {"id": "1", "src": "B", "dst": "C", "demand_gbps": 400.0},
        {"id": "2", "src": "A", "dst": "C", "demand_gbps": 100.0}]
    light(m, "full", "oms_A_B", gsnr_db=0.0)
    serve(m, "busy", "A", "C", gbps=300.0, working=("ip-ac",))
    answer = solve_allocation(m, ConstQot(), demands, {s: 99 for s in "ABC"})
    assert [p.reused_lightpaths for p in answer.placements] == [(), ("lp-ac",)]


# ---------------------------------------------------------------- judged on what got worse

@pytest.fixture
def fixed_gsnr(monkeypatch):
    """Recompute gives each lightpath the GSNR in this dict (16 dB if absent)."""
    by_route = {}

    def gated(*, model, oms_sequence, mode_id, **_):
        g = by_route.get(tuple(oms_sequence), 16.0)
        state = ConstQot(g)(oms_sequence=oms_sequence, direction=None, mode_id=mode_id,
                            loading=None)
        return replace(state, margin_db=g - model.modes.get(mode_id).required_gsnr_db
                       - model.design_margin_db), "fixed"
    monkeypatch.setattr(adapter, "gated_qot", gated)
    return by_route


def _standing(m, *ops):
    return validate_plan(m, Plan(ops), store=QoTResultStore(), baseline="standing")


def _triangle():
    m = network("AB", "BC", "CA")
    for name, *oms in (("ab", "oms_A_B"), ("ac", "oms_A_C"), ("cb", "oms_C_B")):
        light(m, name, *oms)
    return m


def test_a_plan_that_lowers_an_overload_is_not_blamed_for_it(fixed_gsnr):
    m = _triangle()
    for i in "123":
        serve(m, f"s{i}", "A", "B", working=("ip-ab",))
    report = _standing(m, RerouteService("s1", ("ip-ac", "ip-cb")))
    assert report.ok
    assert [v.type for v in report.pre_existing] == [V.IP_LINK_OVERLOAD]


def test_a_plan_that_repairs_one_of_two_outages_is_not_blamed_for_the_other(fixed_gsnr):
    """First removed link on the path: `ip-ac` before the plan, `ip-cb` after it."""
    m = _triangle()
    serve(m, "s", "A", "B", working=("ip-ac", "ip-cb"))
    m.remove_lightpath("lp-ac")
    m.remove_lightpath("lp-cb")
    assert _standing(m, _provision("ac", "oms_A_C")).ok


def test_more_noise_on_a_lightpath_that_is_already_down_is_no_new_damage(fixed_gsnr):
    m = network("AB")
    light(m, "weak", "oms_A_B", mode="400G", gsnr_db=9.0)         # 400G fails, 100G works
    fixed_gsnr["oms_A_B",] = 8.9
    assert _standing(m, _provision("new", "oms_A_B", slot=4)).ok
    fixed_gsnr["oms_A_B",] = 5.4                                  # now 100G fails as well
    report = _standing(m, _provision("new", "oms_A_B", slot=4, mode="400G"))
    assert "lp-weak" in {v.asset_id for v in report.violations}


def test_an_old_wavelength_clash_does_not_hide_what_a_plan_breaks(fixed_gsnr):
    m = _triangle()
    light(m, "clash", "oms_A_C")                                  # same wavelength as lp-ac
    serve(m, "s", "A", "B", working=("ip-ab",))
    report = _standing(m, TeardownLightpath("lp-ab"))
    assert [(v.type, v.asset_id) for v in report.violations] == [(V.DROPPED_TRAFFIC, "s")]


def test_a_third_lightpath_on_a_clashing_wavelength_is_a_new_violation(fixed_gsnr):
    m = _triangle()
    light(m, "clash", "oms_A_C")
    assert _standing(m, SetModulationFormat("lp-ab", "400G")).ok
    report = _standing(m, _provision("third", "oms_A_C"))
    assert [v.type for v in report.violations] == [V.SPECTRUM_CLASH]


def test_taking_one_lightpath_out_of_a_clash_of_three_is_fine(fixed_gsnr):
    """The clash is named on the line of its first lightpath, so it moves to the return
    line when that lightpath goes."""
    m = network("AB")
    light(m, "1", "oms_A_B")
    light(m, "2", "oms_B_A")
    light(m, "3", "oms_B_A")
    assert _standing(m, TeardownLightpath("lp-1")).ok


def test_the_packer_does_not_reuse_a_link_name_a_service_still_holds():
    m = network("AB", "BC")
    light(m, "ab", "oms_A_B")
    m.remove_ip_link("ip-ab")
    m.add_ip_link(IPLink("ipl-cand-new-0", "router_A", "router_B", "lp-ab"))
    serve(m, "old", "A", "B", working=("ipl-cand-new-0",))
    m.remove_lightpath("lp-ab")
    answer, packed = solve_allocation_model(
        m, ConstQot(), [{"id": "new", "src": "B", "dst": "C", "demand_gbps": 50.0}],
        {s: 9 for s in "ABC"})
    assert answer.unplaced == ()
    assert packed.get_service("new").working_path == ("ipl-cand-new-0-2",)


def test_a_protected_pair_that_carries_only_part_is_a_partial_answer():
    """Every wavelength is taken, so both paths must reuse a 100G lightpath. 50 Gbps fit;
    300 Gbps do not, on either path."""
    for gbps, status in ((50.0, SolverStatus.SOLUTION), (300.0, SolverStatus.PARTIAL)):
        m = network("AB", "AC", "CB")
        for oms in ("oms_A_B", "oms_A_C", "oms_C_B"):
            fill_span(m, oms, first_slot=1)
            light(m, oms, oms)
        serve(m, "s", "A", "B", gbps=gbps)
        answer = route_service(m, ConstQot(), "s", protected=True)
        assert len(answer.pairs) == 1 and answer.pairs[0].disjoint
        assert answer.status is status


# ---------------------------------------------------------------- one IP link per lightpath

def test_a_second_ip_link_on_a_lightpath_is_refused():
    """Each link would get the lightpath's full rate: 200 Gbps over a 100G lightpath."""
    m = network("AB")
    light(m, "ab", "oms_A_B")
    before = m.clone()
    with pytest.raises(ValueError, match="already carries IP link 'ip-ab'"):
        m.add_ip_link(IPLink("second", "router_A", "router_B", "lp-ab"))
    assert _unchanged(before, m)
    m.remove_ip_link("ip-ab")
    m.add_ip_link(IPLink("second", "router_A", "router_B", "lp-ab"))     # free again


def test_the_self_check_sees_two_ip_links_on_a_lightpath():
    m = network("AB")
    light(m, "ab", "oms_A_B")
    m._ip_links["second"] = IPLink("second", "router_A", "router_B", "lp-ab")
    assert [(r.rule, r.asset_id) for r in self_check.broken_rules(m)] == [
        (self_check.Rule.SHARED_LIGHTPATH, "lp-ab")]
