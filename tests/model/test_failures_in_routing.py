"""Routing must respect failed equipment, whichever engine does it and whichever layer
or direction the failure is named in."""
import pytest

from multilayer_optical_network.model.allocation import solve_allocation, solve_rsa
from multilayer_optical_network.model.exposure import compute_exposure
from multilayer_optical_network.model.ip_routing import affected_services
from multilayer_optical_network.model.restoration import compute_restoration
from multilayer_optical_network.model.route_service import route_service
from multilayer_optical_network.model.solvers import (
    SolverStatus, check_disjointness, compute_paths,
)
from multilayer_optical_network.model.whatif import inject_failure
from tests.model.small_networks import (
    ONLY_100G, ConstQot, fill_span, light, network, new_routes, serve,
)

DETOUR = ("oms_A_D", "oms_D_C", "oms_C_B")


@pytest.fixture
def cut_ring():
    """Ring A-B-C-D with span A-B cut; the only A to B route left is the long way."""
    m = network("AB", "BC", "CD", "DA")
    serve(m, "s", "A", "B")
    inject_failure(m, ("fiber_A_B_0",))
    return m


@pytest.mark.parametrize("engine", [route_service, compute_restoration])
def test_service_routing_avoids_a_cut_fibre_unasked(cut_ring, engine):
    res = engine(cut_ring, ConstQot(), "s")
    assert res.candidates
    for c in res.candidates:
        assert [o for run in new_routes(c) for o in run] == list(DETOUR)


def test_allocation_avoids_a_cut_fibre(cut_ring):
    res = solve_allocation(cut_ring, ConstQot(),
                           [{"id": "d", "src": "A", "dst": "B", "demand_gbps": 100.0}],
                           spare_inventory=dict.fromkeys("ABCD", 9))
    assert [new_routes(p) for p in res.placements] == [[DETOUR]]


def test_a_failed_roadm_blocks_routes_that_end_there():
    m = network("AB", "BC", "CD", "DA")
    serve(m, "s", "A", "C")
    inject_failure(m, ("roadm_C",))
    assert compute_paths(m, "A", "C", 4).status is SolverStatus.NO_SOLUTION
    assert solve_rsa(m, ConstQot(), [{"id": "d", "src": "A", "dst": "C"}]
                     ).status is SolverStatus.NO_SOLUTION
    assert route_service(m, ConstQot(), "s").status is SolverStatus.NO_SOLUTION


# --- a lightpath needs its return fibre too


@pytest.fixture
def one_span():
    m = network("AB")
    light(m, "ab", "oms_A_B", mode="400G")      # room to spare, so it could be reused
    serve(m, "s", "A", "B", working=("ip-ab",))
    return m


def test_cutting_only_the_return_fibre_takes_the_lightpath_down(one_span):
    report = inject_failure(one_span, ("fiber_B_A_0",))
    assert report.downed_lightpaths == ("lp-ab",)
    assert one_span.ip_link_capacity_gbps("ip-ab") == 0.0


def test_repairing_the_return_fibre_clears_the_failure(one_span):
    inject_failure(one_span, ("fiber_B_A_0",))
    one_span.clear_failed(("fiber_B_A_0",))
    with pytest.raises(LookupError):      # unknown until the next recompute
        one_span.get_qot_state("lp-ab")


def test_a_risk_group_on_the_return_fibre_exposes_the_service(one_span):
    one_span.define_risk_group("zone", ("fiber_B_A_0",))
    assert compute_exposure(one_span, "s", "zone").working_intersects
    assert affected_services(one_span, "fiber_B_A_0") == ("s",)


def test_opposite_directions_of_one_span_are_not_disjoint(one_span):
    assert not check_disjointness(one_span, ("oms_A_B",), ("oms_B_A",),
                                  "physical", "link").disjoint


def test_no_new_lightpath_over_a_span_whose_return_fibre_is_cut():
    m = network("AB", "BC", "CA")
    inject_failure(m, ("fiber_B_A_0",))
    assert [p.oms_sequence for p in compute_paths(m, "A", "B", 4).paths] == [
        ("oms_A_C", "oms_C_B")]


# --- failures and risk groups named at the lightpath or IP-link level


@pytest.mark.parametrize("asset", ["lp-ab", "ip-ab"])
def test_failing_a_lightpath_or_ip_link_takes_it_down(one_span, asset):
    assert inject_failure(one_span, (asset,)).downed_lightpaths == ("lp-ab",)


@pytest.mark.parametrize("asset", ["lp-ab", "ip-ab"])
def test_avoiding_a_lightpath_level_risk_group_does_not_reuse_it(one_span, asset):
    one_span.define_risk_group("transponder-fault", (asset,))
    res = route_service(one_span, ConstQot(), "s",
                        avoid={"risk_groups": ["transponder-fault"]})
    assert res.candidates
    assert not any(c.reused_lightpaths for c in res.candidates)


# --- restoration


def _service_with_a_dead_second_hop(*, first_hop_relightable=True):
    m = network("AB", "BC", "BD", "DC")
    if not first_hop_relightable:
        fill_span(m, "oms_A_B", first_slot=1)
    light(m, "ab", "oms_A_B")
    light(m, "bc", "oms_B_C")
    serve(m, "s", "A", "C", working=("ip-ab", "ip-bc"))
    inject_failure(m, ("fiber_B_C_0",))
    return m


def test_restoration_can_keep_the_healthy_part_of_the_path():
    m = _service_with_a_dead_second_hop(first_hop_relightable=False)
    res = compute_restoration(m, ConstQot(ONLY_100G), "s")
    assert res.status is SolverStatus.SOLUTION
    assert ("lp-ab",) in [c.reused_lightpaths for c in res.candidates]


def test_restoration_does_not_reuse_capacity_filled_by_another_service():
    m = _service_with_a_dead_second_hop()
    serve(m, "other", "A", "B", working=("ip-ab",))
    res = compute_restoration(m, ConstQot(ONLY_100G), "s")
    assert not any(c.reused_lightpaths for c in res.candidates)


# --- direction


@pytest.mark.parametrize("src,dst", ["AB", "BA"])
def test_a_lightpath_can_be_reused_from_either_end(src, dst):
    m = network("AB")
    light(m, "ab", "oms_A_B")
    res = solve_allocation(m, ConstQot(),
                           [{"id": "d", "src": src, "dst": dst, "demand_gbps": 100.0}],
                           spare_inventory={})          # no spares: reuse or nothing
    assert [p.reused_lightpaths for p in res.placements] == [("lp-ab",)]


# --- failing things by name

def test_failing_a_site_fails_its_roadm():
    m = network("AB", "BC")
    light(m, "ab", "oms_A_B")
    report = inject_failure(m, ("B",))
    assert report.failed_assets == ("roadm_B",)
    assert report.downed_lightpaths == ("lp-ab",)
    assert m.failed_assets() == {"roadm_B"}


def test_a_site_can_be_repaired_by_either_name():
    for name in ("B", "roadm_B"):
        m = network("AB", "BC")
        light(m, "ab", "oms_A_B")
        inject_failure(m, ("B",))
        m.clear_failed((name,))
        assert m.failed_assets() == frozenset()


@pytest.mark.parametrize("call", [inject_failure, lambda m, ids: m.mark_failed(ids)])
def test_failing_an_unknown_name_is_an_error_and_changes_nothing(call):
    m = network("AB")
    with pytest.raises(KeyError, match="fibre_A_B_0"):
        call(m, ("fiber_A_B_0", "fibre_A_B_0"))
    assert m.failed_assets() == frozenset()


def test_repairing_an_unknown_name_is_an_error():
    m = network("AB")
    inject_failure(m, ("fiber_A_B_0",))
    with pytest.raises(KeyError, match="fibre_A_B_0"):
        m.clear_failed(("fiber_A_B_0", "fibre_A_B_0"))
    assert m.failed_assets() == {"fiber_A_B_0"}


def test_a_failed_lightpath_can_be_cleared_after_it_was_removed():
    m = network("AB")
    light(m, "ab", "oms_A_B")
    inject_failure(m, ("lp-ab",))
    m.remove_lightpath("lp-ab")
    m.clear_failed(("lp-ab",))
    assert m.failed_assets() == frozenset()
