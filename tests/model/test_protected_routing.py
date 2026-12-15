"""Working/protection pairs: finding one whenever it exists, under the requested
disjointness, without wavelength clashes or double-booked capacity."""
import pytest

from multilayer_optical_network.data import reference_topology
from multilayer_optical_network.model.allocation import (
    solve_allocation, solve_allocation_model, solve_rsa,
)
from multilayer_optical_network.model.assets import SRLG
from multilayer_optical_network.model.modes import default_modes
from multilayer_optical_network.model.plan import Plan
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.route_service import route_service
from multilayer_optical_network.model.solvers import (
    SolverStatus, check_disjointness, compute_disjoint_paths,
)
from multilayer_optical_network.model.validate import (
    ViolationType, _protection_oversubscription_findings, _spectrum_clash_findings,
    validate_plan,
)
from multilayer_optical_network.topology_loader import load_model_from_topology_file
from tests.model.small_networks import (
    ONLY_100G, ConstQot, fill_span, light, network, new_routes, serve,
)


def _protected(sid, src, dst, **constraints):
    return {"id": sid, "src": src, "dst": dst, "demand_gbps": 100.0,
            "protected": True, "constraints": constraints}


# --- link level allows a shared site, node level does not


@pytest.fixture
def bow_tie():
    """Every A to B route crosses site X, over separate spans."""
    return network("AX", "AC", "CX", "XB", "XD", "DB")


def test_link_disjoint_paths_may_share_a_site(bow_tie):
    link = compute_disjoint_paths(bow_tie, "A", "B", "physical", "link")
    assert link.status is SolverStatus.SOLUTION
    node = compute_disjoint_paths(bow_tie, "A", "B", "physical", "node")
    assert node.status is SolverStatus.NO_SOLUTION


def test_link_level_still_counts_a_shared_site_inside_a_risk_group(bow_tie):
    bow_tie.define_risk_group("site-x", ("roadm_X",))
    pair = (("oms_A_X", "oms_X_D", "oms_D_B"), ("oms_A_C", "oms_C_X", "oms_X_B"))
    assert check_disjointness(bow_tie, *pair, "physical", "link").disjoint
    assert not check_disjointness(bow_tie, *pair, "union", "link").disjoint


# --- the requested basis reaches the result


@pytest.fixture
def shared_duct():
    """Three A to B routes; the two shortest are separate spans in one duct."""
    m = network("AC", "CB", "AD", "DB", "AE", "EF", "FB")
    m.add_srlg(SRLG(id="duct", asset_ids=("fiber_A_C_0", "fiber_A_D_0")))
    return m


def test_route_service_honours_the_srlg_basis(shared_duct):
    serve(shared_duct, "s", "A", "B")
    for basis, expect_shared in (("physical", True), ("srlg", False)):
        best = route_service(shared_duct, ConstQot(), "s", protected=True,
                             basis=basis, level="link").pairs
        uses_duct_twice = [
            {"oms_A_C", "oms_A_D"} <= {o for leg in (p.working, p.protection)
                                       for run in new_routes(leg) for o in run}
            for p in best]
        assert any(uses_duct_twice) is expect_shared


def test_validation_honours_the_risk_group_basis():
    m = network("AB", "AC", "CB")
    light(m, "ab", "oms_A_B")
    light(m, "acb", "oms_A_C", "oms_C_B")
    serve(m, "s", "A", "B", working=("ip-ab",), protection=("ip-acb",))
    m.define_risk_group("zone", ("fiber_A_B_0", "fiber_A_C_0"))

    def collapsed(basis):
        report = validate_plan(m, Plan(ops=()), store=QoTResultStore(), basis=basis)
        return [v.asset_id for v in report.violations
                if v.type is ViolationType.DISJOINTNESS_COLLAPSE]
    assert collapsed("physical") == []
    assert collapsed("risk_group") == ["s"]


# --- a pair that exists is found


def test_protected_routing_looks_past_the_cheapest_routes():
    """german_17, 0 to 11: the eight cheapest routes all end on span 10-11."""
    m = load_model_from_topology_file(reference_topology("german_17"),
                                      modes=default_modes())
    serve(m, "s", "0", "11")
    res = route_service(m, ConstQot(30.0), "s", protected=True)
    assert res.status is SolverStatus.SOLUTION
    alloc = solve_allocation(m, ConstQot(30.0), [_protected("d", "0", "11")],
                             spare_inventory={str(n): 9 for n in range(17)})
    assert alloc.status is SolverStatus.SOLUTION


def test_no_pair_is_reported_as_proven_when_every_route_was_seen():
    m = network("AB")
    serve(m, "s", "A", "B")
    res = route_service(m, ConstQot(), "s", protected=True)
    assert res.status is SolverStatus.NO_SOLUTION
    assert res.exhaustive


def test_a_truncated_pair_search_says_so(monkeypatch):
    from multilayer_optical_network.model import multilayer_graph
    monkeypatch.setattr(multilayer_graph, "_PATH_BUDGET", 1)
    m = network("AB", "AC", "CB")
    serve(m, "s", "A", "B")
    res = route_service(m, ConstQot(), "s", protected=True)
    assert res.status is SolverStatus.NO_SOLUTION
    assert not res.exhaustive


def test_rsa_tries_another_pair_when_the_first_has_no_wavelength():
    m = network("AC", "CB", "AD", "DB", "AE", "EB")
    fill_span(m, "oms_A_C")
    res = solve_rsa(m, ConstQot(), [_protected("d", "A", "B")])
    assert res.status is SolverStatus.SOLUTION
    placed = res.placements[0]
    assert {placed.working.oms_path.oms_sequence,
            placed.protection.oms_path.oms_sequence} == {
        ("oms_A_D", "oms_D_B"), ("oms_A_E", "oms_E_B")}


# --- legs that share a span need different wavelengths


@pytest.fixture
def ring_on_a_stub():
    """S reaches the ring A-B-C-D over one span, so both S to C legs share it."""
    return network("SA", "AB", "BC", "AD", "DC")


BEST_EFFORT = dict(basis="physical", level="link", best_effort=True)


def test_allocated_legs_on_a_shared_span_do_not_clash(ring_on_a_stub):
    res, loaded = solve_allocation_model(
        ring_on_a_stub, ConstQot(), [_protected("d", "S", "C", **BEST_EFFORT)],
        dict.fromkeys("SABCD", 9))
    assert res.placements
    assert _spectrum_clash_findings(loaded) == []


def test_offered_pairs_on_a_shared_span_do_not_clash(ring_on_a_stub):
    serve(ring_on_a_stub, "s", "S", "C")
    pairs = route_service(ring_on_a_stub, ConstQot(), "s", protected=True,
                          **BEST_EFFORT).pairs
    assert pairs
    for p in pairs:
        used = [(oms, run.lam) for leg in (p.working, p.protection)
                for run in leg.new_lightpaths for oms in run.oms_sequence]
        assert len(used) == len(set(used))


def test_no_pair_when_the_shared_span_has_one_wavelength_left(ring_on_a_stub):
    fill_span(ring_on_a_stub, "oms_S_A", first_slot=1)
    res = solve_allocation(ring_on_a_stub, ConstQot(),
                           [_protected("d", "S", "C", **BEST_EFFORT)],
                           dict.fromkeys("SABCD", 9))
    assert res.status is SolverStatus.NO_SOLUTION


# --- reserved capacity is not free capacity


def _triangle_with_protected_service():
    m = network("AB", "BC", "AC")
    light(m, "ab", "oms_A_B")
    light(m, "ac", "oms_A_C")
    light(m, "cb", "oms_C_B")
    return m


def test_allocation_leaves_protection_reservations_alone():
    m = _triangle_with_protected_service()
    res, loaded = solve_allocation_model(
        m, ConstQot(ONLY_100G),
        [_protected("d1", "A", "B"),
         {"id": "d2", "src": "A", "dst": "C", "demand_gbps": 100.0}],
        spare_inventory={}, weights={"d1": 2.0, "d2": 1.0})
    assert [p.demand_id for p in res.placements] == ["d1"]
    assert [did for did, _ in res.unplaced] == ["d2"]
    assert _protection_oversubscription_findings(loaded) == []


def test_route_service_does_not_offer_reserved_capacity():
    m = _triangle_with_protected_service()
    serve(m, "p", "A", "B", working=("ip-ab",), protection=("ip-ac", "ip-cb"))
    serve(m, "q", "A", "C")
    res = route_service(m, ConstQot(ONLY_100G), "q")
    assert not any("lp-ac" in c.reused_lightpaths for c in res.candidates)


def test_replanning_a_protected_service_may_reuse_its_own_lightpaths():
    m = _triangle_with_protected_service()
    serve(m, "p", "A", "B", working=("ip-ab",), protection=("ip-ac", "ip-cb"))
    res = route_service(m, ConstQot(ONLY_100G), "p", protected=True)
    assert any({p.working.reused_lightpaths, p.protection.reused_lightpaths}
               == {("lp-ab",), ("lp-ac", "lp-cb")} for p in res.pairs)


# --- status


def test_a_partly_carried_demand_is_partial():
    m = network("AB")
    res = solve_allocation(m, ConstQot(ONLY_100G),
                           [{"id": "d", "src": "A", "dst": "B", "demand_gbps": 250.0}],
                           spare_inventory={"A": 9, "B": 9})
    assert [p.shortfall_gbps for p in res.placements] == [150.0]
    assert res.status is SolverStatus.PARTIAL
