"""A lightpath is two signals, one each way (decided 2026-12-15): it occupies its
wavelength on the return line too, and each direction carries the full data rate."""
import pytest

from multilayer_optical_network.data import reference_state, reference_topology
from multilayer_optical_network.gnpy_adapter.adapter import recompute_qot_under_loading
from multilayer_optical_network.model.allocation import solve_allocation_model, solve_rsa
from multilayer_optical_network.model.assets import Lightpath, OMS
from multilayer_optical_network.model.ip_routing import (
    committed_load_per_direction, offered_load_per_direction, reserved_per_direction,
    simulate_ip_routing,
)
from multilayer_optical_network.model.modes import default_modes
from multilayer_optical_network.model.multilayer_disjoint import (
    PlacementPair, _usable_pairs,
)
from multilayer_optical_network.model.multilayer_graph import (
    ACCESS, Placement, _assign_slots, build_layered_graph, lpe_edges, place_demands,
)
from multilayer_optical_network.model.objective import evaluate_objective
from multilayer_optical_network.model.plan import Plan, RerouteService
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.route_service import route_service
from multilayer_optical_network.model.spectrum import (
    FillPolicy, build_spectrum_state, first_fit_slot, reserve,
)
from multilayer_optical_network.model.validate import (
    ViolationType, _ip_findings, _protection_oversubscription_findings,
    _spectrum_clash_findings, validate_plan,
)
from multilayer_optical_network.model.views import ip_routing_result_dict, ip_topology_dict
from multilayer_optical_network.model.violations import (
    IpLinkOverloadViolation, ProtectionOversubscribedViolation,
)
from multilayer_optical_network.model.whatif import loading_from_model
from multilayer_optical_network.state_file import load_model_from_state_file
from multilayer_optical_network.testing import _toy_model
from tests.model.small_networks import GRID, ONLY_100G, ConstQot, light, network, serve

A, B, C = "router_A", "router_B", "router_C"


# ----------------------------------------------------------------- wavelength: booking

def test_a_lightpath_books_the_return_line():
    m = network("AB", "BC")
    light(m, "ac", "oms_A_B", "oms_B_C", slot=3)
    assert build_spectrum_state(m, GRID) == dict.fromkeys(
        ("oms_A_B", "oms_B_A", "oms_B_C", "oms_C_B"), 1 << 3)


def test_parallel_lines_book_only_the_line_crossed():
    """Nobody can tell which return line belongs to which of two parallel lines."""
    m = network("AB")
    m.add_oms(OMS("second_A_B", "A", "B", ()))
    light(m, "ab", "second_A_B", slot=3)
    assert build_spectrum_state(m, GRID) == {"second_A_B": 1 << 3}


def test_a_solver_reservation_books_the_return_line():
    m = network("AB")
    state = {}
    reserve(m, state, ("oms_A_B",), 0)
    assert first_fit_slot(state, ("oms_B_A",), GRID) == 1


def test_rsa_gives_opposite_demands_different_wavelengths():
    result = solve_rsa(network("AB"), ConstQot(), [
        {"id": "there", "src": "A", "dst": "B"}, {"id": "back", "src": "B", "dst": "A"}])
    assert [p.working.slot_index for p in result.placements] == [0, 1]


def test_two_new_lightpaths_of_one_route_meeting_head_on():
    runs = [(("oms_A_B",), 0, "A", "B"), (("oms_B_A",), 0, "B", "A")]
    assert _assign_slots(network("AB"), runs, {}, GRID) == [0, 1]


def test_head_on_neighbour_in_the_same_route_is_counted_as_interference():
    """Only C-A-B and B-A-D work here, so the route from C to D crosses A-B both ways."""
    m = network("CA", "AB", "AD", "AP", "AQ")
    # Slot 0 is lit on A-P only, slot 1 on A-Q only: two routing layers, both clear on the
    # spans this route uses.
    for slot in range(GRID.num_slots):
        for line, spared in (("oms_A_P", 1), ("oms_A_Q", 0)):
            if slot != spared:
                light(m, f"{line}-{slot}", line, slot=slot, gsnr_db=0.0)
    there, back = ("oms_C_A", "oms_A_B"), ("oms_B_A", "oms_A_D")
    seen = {}

    class Qot(ConstQot):
        def __call__(self, *, oms_sequence, loading, **rest):
            seen[oms_sequence] = {GRID.slot_of(c.center_freq_hz) for c in loading.channels}
            self.gsnr_db = ONLY_100G if oms_sequence in (there, back) else 0.0
            return super().__call__(oms_sequence=oms_sequence, loading=loading, **rest)

    route, = place_demands(m, build_layered_graph(m), Qot(), src="C", dst="D",
                           demand_gbps=100.0, policy="new_only",
                           fill_policy=FillPolicy.ACTUAL)
    assert [(r.oms_sequence, r.lam) for r in route.new_lightpaths] == [(there, 0), (back, 1)]
    assert seen[there] == seen[back] == {0, 1}


# ------------------------------------------------------- wavelength: clashes and quality

@pytest.mark.parametrize("order", [("there", "back"), ("back", "there")])
def test_head_on_lightpaths_on_one_wavelength_are_one_clash(order):
    m = network("AB")
    for name in order:
        light(m, name, {"there": "oms_A_B", "back": "oms_B_A"}[name], slot=5)
    (kind, line, detail), = _spectrum_clash_findings(m)
    assert kind is ViolationType.SPECTRUM_CLASH
    assert line == "oms_B_A"        # as crossed by lp-back, the first by name
    assert detail["lightpaths"] == ["lp-back", "lp-there"] and detail["slot"] == 5


def test_retuning_avoids_wavelengths_lit_the_other_way():
    m = network("AB")
    light(m, "one", "oms_A_B", slot=5)
    light(m, "two", "oms_A_B", slot=5)
    light(m, "back", "oms_B_A", slot=0)
    (_, _, detail), = _spectrum_clash_findings(m)
    assert detail["retune_candidates"]["lp-one"][0] == 1


def test_a_new_or_removed_lightpath_outdates_quality_the_other_way():
    m = network("AB")
    light(m, "there", "oms_A_B", slot=0)
    known = m.get_qot_state("lp-there")
    back = Lightpath("lp-back", ("oms_B_A",), "100G", GRID.freq(1))
    m.add_lightpath(back)
    with pytest.raises(LookupError):
        m.get_qot_state("lp-there")
    m.set_qot_state("lp-there", known)
    m.remove_lightpath("lp-back")
    with pytest.raises(LookupError):
        m.get_qot_state("lp-there")


def test_a_lightpath_the_other_way_adds_interference():
    def gsnr(*others):
        m = _toy_model()
        m.add_lightpath(Lightpath("lp", ("oms-AZ",), "400G@7.1dB", GRID.freq(20)))
        for i, line in enumerate(others):
            m.add_lightpath(Lightpath(f"n{i}", (line,), "400G@7.1dB", GRID.freq(21 + i)))
        recompute_qot_under_loading(model=m, store=QoTResultStore(),
                                    loading=loading_from_model(m))
        return m.get_qot_state("lp").gsnr_db
    assert gsnr("oms-ZA") == pytest.approx(gsnr("oms-AZ"))
    assert gsnr("oms-ZA", "oms-ZA") < gsnr("oms-ZA")


def test_spectrum_cost_counts_a_lightpath_once_per_span():
    """So the weights of the objective keep their meaning."""
    m = network("AB", "BC")
    light(m, "ac", "oms_A_B", "oms_B_C")
    assert evaluate_objective(m).spectrum_used == 2


# ----------------------------------------------------------------------- IP load

@pytest.fixture
def line():
    """A - B - C, one 100G lightpath per span."""
    m = network("AB", "BC")
    light(m, "ab", "oms_A_B")
    light(m, "bc", "oms_B_C", slot=1)
    return m


def test_load_is_counted_per_direction(line):
    serve(line, "there", "A", "C", gbps=60.0, working=("ip-ab", "ip-bc"))
    serve(line, "back", "B", "A", gbps=70.0, working=("ip-ab",))
    assert offered_load_per_direction(line) == {
        ("ip-ab", A): 60.0, ("ip-ab", B): 70.0, ("ip-bc", B): 60.0, ("ip-bc", C): 0.0}


def test_reservations_are_counted_per_direction(line):
    serve(line, "back", "C", "A", gbps=70.0, protection=("ip-bc", "ip-ab"))
    assert reserved_per_direction(line) == {
        ("ip-ab", A): 0.0, ("ip-ab", B): 70.0, ("ip-bc", B): 0.0, ("ip-bc", C): 70.0}


def test_rerouting_frees_only_the_service_s_own_direction(line):
    serve(line, "there", "A", "B", gbps=60.0, working=("ip-ab",))
    serve(line, "back", "B", "A", gbps=70.0, working=("ip-ab",))
    load = committed_load_per_direction(line, rerouting="back")
    assert (load["ip-ab", A], load["ip-ab", B]) == (60.0, 0.0)


def test_direction_after_a_removed_link_is_read_from_the_far_end(line):
    serve(line, "s", "A", "C", gbps=60.0, working=("ip-ab", "ip-bc"))
    line.remove_ip_link("ip-ab")
    assert offered_load_per_direction(line) == {("ip-bc", B): 60.0, ("ip-bc", C): 0.0}


def test_a_link_between_two_removed_ones_counts_both_ways():
    m = network("AB", "BC", "CD")
    for i, (name, oms) in enumerate((("ab", "oms_A_B"), ("bc", "oms_B_C"), ("cd", "oms_C_D"))):
        light(m, name, oms, slot=i)
    serve(m, "s", "A", "D", gbps=60.0, working=("ip-ab", "ip-bc", "ip-cd"))
    m.remove_ip_link("ip-ab")
    m.remove_ip_link("ip-cd")
    assert offered_load_per_direction(m) == {("ip-bc", B): 60.0, ("ip-bc", C): 60.0}


def test_full_both_ways_is_not_congested(line):
    serve(line, "there", "A", "B", working=("ip-ab",))
    serve(line, "back", "B", "A", gbps=40.0, working=("ip-ab",))
    result = simulate_ip_routing(line)
    ab = next(u for u in result.utilizations if u.ip_link_id == "ip-ab")
    assert result.congested_links == () and result.overflow_gbps == 0.0
    assert (ab.offered_gbps, ab.utilization) == (100.0, 1.0)       # the busier direction
    assert ab.offered_from == {A: 100.0, B: 40.0}


def test_overflow_adds_up_both_directions(line):
    serve(line, "there", "A", "B", gbps=150.0, working=("ip-ab",))
    serve(line, "back", "B", "A", gbps=120.0, working=("ip-ab",))
    result = simulate_ip_routing(line)
    assert result.congested_links == ("ip-ab",) and result.overflow_gbps == 70.0


def test_views_show_both_directions(line):
    serve(line, "there", "A", "B", working=("ip-ab",))
    serve(line, "back", "B", "A", gbps=40.0, working=("ip-ab",))
    link = next(x for x in ip_topology_dict(line)["ip_links"] if x["id"] == "ip-ab")
    assert link["load_gbps"] == 100.0 and link["load_from"] == {A: 100.0, B: 40.0}
    row = next(x for x in ip_routing_result_dict(simulate_ip_routing(line))["utilizations"]
               if x["ip_link_id"] == "ip-ab")
    assert row["offered_gbps"] == 100.0 and row["offered_from"] == {A: 100.0, B: 40.0}


# --------------------------------------------------------------------- IP load: validation

def test_overload_names_its_direction(line):
    serve(line, "there", "A", "B", gbps=90.0, working=("ip-ab",))
    serve(line, "back", "B", "A", gbps=130.0, working=("ip-ab",))
    (kind, link, detail), = _ip_findings(line, 0.0)
    assert (kind, link) == (ViolationType.IP_LINK_OVERLOAD, "ip-ab")
    assert (detail["from_router"], detail["offload_gbps"]) == (B, 30.0)
    IpLinkOverloadViolation(state_index=0, asset_id=link, transient=False, **detail)


def test_overload_both_ways_is_two_findings(line):
    serve(line, "there", "A", "B", gbps=110.0, working=("ip-ab",))
    serve(line, "back", "B", "A", gbps=130.0, working=("ip-ab",))
    assert {d["from_router"]: d["offload_gbps"] for _, _, d in _ip_findings(line, 0.0)} == {
        A: 10.0, B: 30.0}


def test_overload_that_moves_to_the_other_direction_was_temporary():
    m = network("AB", "AC", "CB")
    light(m, "ab", "oms_A_B")
    light(m, "acb", "oms_A_C", "oms_C_B", slot=1, mode="400G")
    serve(m, "there", "A", "B", gbps=150.0, working=("ip-acb",))
    serve(m, "back", "B", "A", gbps=150.0, working=("ip-acb",))
    report = validate_plan(m, Plan(ops=(
        RerouteService(service_id="there", ip_path=("ip-ab",)),
        RerouteService(service_id="there", ip_path=("ip-acb",)),
        RerouteService(service_id="back", ip_path=("ip-ab",)))), store=QoTResultStore())
    assert [(v.state_index, v.detail["from_router"], v.transient)
            for v in report.violations] == [(0, A, True), (2, B, False)]


def test_reservation_against_the_traffic_is_not_oversubscribed(line):
    serve(line, "there", "A", "B", working=("ip-ab",))
    serve(line, "back", "B", "A", protection=("ip-ab",))
    assert _protection_oversubscription_findings(line) == []


def test_oversubscription_names_its_direction_and_services(line):
    serve(line, "there", "A", "B", gbps=60.0, protection=("ip-ab",))
    serve(line, "back", "B", "A", gbps=60.0, protection=("ip-ab",))
    serve(line, "load", "B", "A", gbps=60.0, working=("ip-ab",))
    (_, link, detail), = _protection_oversubscription_findings(line)
    assert (detail["from_router"], detail["overflow_gbps"]) == (B, 20.0)
    assert detail["reserving_services"] == ["back"]
    ProtectionOversubscribedViolation(state_index=0, asset_id=link, transient=False, **detail)


# ------------------------------------------------------------------------ IP load: routing

def test_spare_capacity_differs_per_direction(line):
    serve(line, "there", "A", "B", gbps=60.0, working=("ip-ab",))
    spare = {(u, v): d["residual_gbps"] for u, v, d in lpe_edges(build_layered_graph(line))
             if d["lightpath_id"] == "lp-ab"}
    assert spare == {((ACCESS, "A"), (ACCESS, "B")): 40.0,
                     ((ACCESS, "B"), (ACCESS, "A")): 100.0}


def test_routing_uses_a_lightpath_that_is_full_the_other_way(line):
    serve(line, "there", "A", "B", working=("ip-ab",))
    serve(line, "back", "B", "A")
    offers = route_service(line, ConstQot(ONLY_100G), "back").candidates
    assert any(c.reused_lightpaths == ("lp-ab",) and c.shortfall_gbps == 0.0 for c in offers)


def test_allocation_fills_a_lightpath_in_both_directions():
    result, loaded = solve_allocation_model(
        network("AB"), ConstQot(ONLY_100G),
        [{"id": "1", "src": "A", "dst": "B", "demand_gbps": 100.0},
         {"id": "2", "src": "B", "dst": "A", "demand_gbps": 100.0}], {"A": 9, "B": 9})
    assert len(loaded.list_lightpaths()) == 1
    assert [p.shortfall_gbps for p in result.placements] == [0.0, 0.0]


@pytest.mark.parametrize("entered_at, possible", [("A", False), ("B", True)])
def test_both_paths_of_a_service_on_one_lightpath(line, entered_at, possible):
    """In the same direction the two paths need twice the rate; head-on they do not."""
    def path(site):
        return Placement(("lp-ab",), (), 100.0, 0.0, reused_from=(site,))
    pair = PlacementPair(path("A"), path(entered_at), False, (), (), 1)
    found = list(_usable_pairs(line, ConstQot(), build_layered_graph(line), [pair], 100.0,
                               GRID, FillPolicy.FULL))
    assert bool(found) is possible


def test_a_route_records_where_it_enters_each_lightpath(line):
    best = place_demands(line, build_layered_graph(line), ConstQot(), src="C", dst="A",
                         demand_gbps=100.0, policy="groom_only")[0]
    assert (best.reused_lightpaths, best.reused_from) == (("lp-bc", "lp-ab"), ("C", "B"))


# ------------------------------------------------------------------- the packaged network

def test_packaged_network_has_no_violations():
    m = load_model_from_state_file(reference_topology("german_17"),
                                   reference_state("german_17"), modes=default_modes())
    assert validate_plan(m, Plan(ops=()), store=QoTResultStore()).violations == ()
