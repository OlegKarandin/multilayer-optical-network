"""The self-check on what a solver returns.

The rules are tested on forged answers: a stand-in solver returns a wrong result, and the
check must name exactly what is wrong with it. The last part proves that the real solvers
are connected."""
from collections import Counter
from dataclasses import replace

import pytest

from multilayer_optical_network.model import allocation, self_check, self_check_ip, solvers
from multilayer_optical_network.model.allocation import (
    AllocationPlacement, AllocationResult, DemandPlacement, PlacementResult,
    SpectrumAssignment, solve_allocation, solve_allocation_model, solve_rsa,
)
from multilayer_optical_network.model.assets import Lightpath, OMS, RiskGroup, SRLG
from multilayer_optical_network.model.ip_assets import IPLink
from multilayer_optical_network.model.multilayer_graph import NewLightpathRun
from multilayer_optical_network.model.restoration import compute_restoration
from multilayer_optical_network.model.route_service import (
    RoutePair, RouteServiceCandidate, RouteServiceResult, route_service,
)
from multilayer_optical_network.model.scenario import build_operating_network
from multilayer_optical_network.model.self_check import Rule, SelfCheckError
from multilayer_optical_network.model.solvers import (
    DisjointnessResult, OmsPath, RoutingResult, SolverStatus, compute_disjoint_paths,
    compute_paths,
)
from tests.model.small_networks import GRID, ConstQot, light, network, serve

SOLUTION = SolverStatus.SOLUTION


@pytest.fixture(autouse=True)
def checking():
    with self_check.switched(True):
        yield
    self_check.raised.clear()


def ring():
    """A-B-C-D-A, a 100G lightpath A-B on slot 0, and an unrouted service A to C."""
    m = network("AB", "BC", "CD", "DA")
    light(m, "ab", "oms_A_B")
    serve(m, "s", "A", "C")
    return m


def run(*oms, slot=1, src=None, dst=None):
    return NewLightpathRun(
        oms_sequence=oms, lam=slot, mode_id="100G", gsnr_db=16.0, bitrate_gbps=100.0,
        src_node=src or oms[0].split("_")[1], dst_node=dst or oms[-1].split("_")[2])


def leg(*new, reused=()):
    return RouteServiceCandidate("", tuple(reused), tuple(new), 100.0, 0.0, {})


def broken(rules, answer, model, **arguments):
    """What the check says about a solver that gives *answer*."""
    @self_check_ip.checked(lambda call, result: rules({**call, **arguments}, result))
    def stand_in(model):
        return answer

    try:
        stand_in(model)
    except SelfCheckError as err:
        return [r.rule for r in err.broken]
    return []


def route(model, candidate, avoid=None):
    return broken(self_check_ip.routing_rules,
                  RouteServiceResult(SOLUTION, "s", 100.0, False, candidates=(candidate,)),
                  model, service_id="s", avoid=avoid)


def route_pair(model, working, protection, *, basis="physical", level="link",
               best_effort=False, disjoint=True):
    pair = RoutePair(working, protection, disjoint, (), (), {})
    return broken(self_check_ip.routing_rules,
                  RouteServiceResult(SOLUTION, "s", 100.0, True, pairs=(pair,)),
                  model, service_id="s", avoid=None, basis=basis, level=level,
                  best_effort=best_effort)


# ------------------------------------------------------------------- one routed service

def test_sound_route():
    assert route(ring(), leg(run("oms_A_B", "oms_B_C"))) == []
    assert route(ring(), leg(run("oms_B_C"), reused=["lp-ab"])) == []


@pytest.mark.parametrize("asset", [
    "fiber_A_D_0", "fiber_D_A_0", "oms_D_C", "roadm_A", "roadm_D", "roadm_C", "C"])
@pytest.mark.parametrize("how", ["failed", "avoided", "srlg", "risk_group"])
def test_new_lightpath_over_a_forbidden_asset(asset, how):
    m, avoid = ring(), {}
    if how == "failed":
        m._failed_assets.add(asset)
    elif how == "avoided":
        avoid = {"assets": [asset]}
    elif how == "srlg":
        m.add_srlg(SRLG("g", (asset,)))
        avoid = {"srlgs": ["g"]}
    else:
        m.add_risk_group(RiskGroup("g", (asset,)))
        avoid = {"risk_groups": ["g"]}
    assert route(m, leg(run("oms_A_D", "oms_D_C")), avoid) == [Rule.FORBIDDEN_ASSET]


@pytest.mark.parametrize("new", [
    run("oms_A_B", "oms_C_D"),                        # gap
    run("oms_B_A", "oms_B_C"),                        # first hop against the flow
    run("oms_A_B", "oms_B_C", dst="D"),               # ends elsewhere than it says
    run("oms_A_B", "oms_B_X"),                        # no such line
])
def test_new_lightpath_that_does_not_connect(new):
    assert route(ring(), leg(new)) == [Rule.BROKEN_ROUTE]


def test_new_lightpath_on_a_wavelength_in_use():
    assert route(ring(), leg(run("oms_A_B", "oms_B_C", slot=0))) == [Rule.WAVELENGTH_CLASH]


def test_new_lightpath_outside_the_grid():
    assert route(ring(), leg(run("oms_B_C", slot=GRID.num_slots))) == [Rule.OFF_GRID]


def test_damage_that_was_there_before_is_not_the_solvers_fault():
    m = ring()
    m.add_lightpath(Lightpath("twin", ("oms_A_B",), "100G", GRID.freq(0)))
    assert route(m, leg(run("oms_A_B", "oms_B_C"))) == []


@pytest.mark.parametrize("spoil", [
    lambda m: m._lightpaths.pop("lp-ab"),
    lambda m: m._qot_state.pop("lp-ab"),
    lambda m: m._qot_state.update({"lp-ab": replace(m._qot_state["lp-ab"], margin_db=-0.1)}),
])
def test_reused_lightpath_that_is_gone_or_not_up(spoil):
    m = ring()
    m._ip_links.clear()
    m._qot_state = dict(m._qot_state)
    spoil(m)
    m._qot_state = {k: v for k, v in m._qot_state.items() if k in m._lightpaths}
    assert route(m, leg(run("oms_B_C"), reused=["lp-ab"])) == [Rule.REUSED_NOT_UP]


@pytest.mark.parametrize("asset", ["lp-ab", "ip-ab", "fiber_B_A_0", "roadm_B"])
def test_reused_lightpath_that_was_to_be_avoided(asset):
    assert route(ring(), leg(reused=["lp-ab"]),
                 {"assets": [asset]}) == [Rule.FORBIDDEN_ASSET]


# ----------------------------------------------------------------------- protected pairs

LEFT, RIGHT = ("oms_A_B", "oms_B_C"), ("oms_A_D", "oms_D_C")


def test_sound_pair():
    assert route_pair(ring(), leg(run(*LEFT)), leg(run(*RIGHT))) == []


def test_pair_on_one_wavelength_of_a_shared_line():
    assert route_pair(ring(), leg(run(*LEFT)), leg(run(*LEFT)),
                      best_effort=True, disjoint=False) == [Rule.WAVELENGTH_CLASH] * 2


def test_pair_sharing_a_line():
    shared = leg(run(*LEFT)), leg(run(*LEFT, slot=2))
    assert route_pair(ring(), *shared) == [Rule.PATHS_SHARE]
    assert route_pair(ring(), *shared, best_effort=True) == [Rule.PATHS_SHARE], (
        "best effort may overlap, but not claim to be disjoint")
    assert route_pair(ring(), *shared, best_effort=True, disjoint=False) == []


def test_pair_sharing_a_line_through_a_reused_lightpath():
    assert route_pair(ring(), leg(run("oms_B_C"), reused=["lp-ab"]),
                      leg(run(*LEFT, slot=2))) == [Rule.PATHS_SHARE]


def test_pair_on_the_two_directions_of_one_line():
    """A lightpath needs both directions, so a cut takes both paths."""
    m = network("AP", "PQ", "QZ", "AQ", "PZ")
    serve(m, "s", "A", "Z")
    assert route_pair(m, leg(run("oms_A_P", "oms_P_Q", "oms_Q_Z")),
                      leg(run("oms_A_Q", "oms_Q_P", "oms_P_Z"))) == [Rule.PATHS_SHARE]


def bow_tie():
    m = network("AX", "AY", "YX", "XB", "XZ", "ZB")
    serve(m, "s", "A", "B")
    return m, leg(run("oms_A_X", "oms_X_B")), leg(run("oms_A_Y", "oms_Y_X", "oms_X_Z",
                                                     "oms_Z_B"))


@pytest.mark.parametrize("level, expected", [("link", []), ("node", [Rule.PATHS_SHARE])])
def test_pair_meeting_at_a_site(level, expected):
    m, a, b = bow_tie()
    assert route_pair(m, a, b, level=level) == expected


@pytest.mark.parametrize("basis, expected", [
    ("physical", []), ("srlg", [Rule.PATHS_SHARE]), ("risk_group", []),
    ("union", [Rule.PATHS_SHARE])])
def test_pair_inside_one_srlg(basis, expected):
    m = ring()
    m.add_srlg(SRLG("duct", ("fiber_A_B_0", "fiber_D_A_0")))
    assert route_pair(m, leg(run(*LEFT)), leg(run(*RIGHT)), basis=basis) == expected


def test_pair_inside_one_risk_group():
    m = ring()
    m.add_risk_group(RiskGroup("zone", ("roadm_B", "roadm_D")))
    assert route_pair(m, leg(run(*LEFT)), leg(run(*RIGHT)),
                      basis="risk_group") == [Rule.PATHS_SHARE]


def test_both_paths_share_their_own_ends():
    m = ring()
    m.add_srlg(SRLG("site", ("roadm_A",)))
    assert route_pair(m, leg(run(*LEFT)), leg(run(*RIGHT)), basis="union",
                      level="node") == []


# ------------------------------------------------------------------- wavelengths both ways

def test_wavelength_used_in_the_return_direction():
    """Decided 2026-12-15 but not implemented, so the automatic check leaves it out."""
    m = ring()
    lit = {"lp-ab": (("oms_A_B",), 0), "new": (("oms_B_A",), 0)}
    assert list(self_check.wavelength_clashes(m, lit, {"new"}, both_directions=False)) == []
    assert [r.asset_id for r in self_check.wavelength_clashes(
        m, lit, {"new"}, both_directions=True)] == ["oms_A_B", "oms_B_A"]
    assert not self_check.WAVELENGTH_TAKEN_IN_BOTH_DIRECTIONS
    assert route(m, leg(run("oms_B_A", slot=0))) == []


def test_return_direction_of_parallel_lines_is_left_out():
    m = ring()
    m.add_oms(OMS("second_A_B", "A", "B", ()))
    lit = {"lp-ab": (("oms_A_B",), 0), "new": (("oms_B_A",), 0)}
    assert list(self_check.wavelength_clashes(m, lit, {"new"}, both_directions=True)) == []


# ------------------------------------------------------------- optical routing (solve_rsa)

def assignment(*oms, slot=1):
    return SpectrumAssignment(OmsPath((), oms), slot, GRID.freq(slot), "100G", 16.0)


def rsa(model, *placements, demands):
    return broken(self_check_ip.rsa_rules, PlacementResult(SOLUTION, placements), model,
                  demands=demands)


DEMAND = {"id": "d", "src": "A", "dst": "C"}


def test_sound_rsa():
    assert rsa(ring(), DemandPlacement("d", assignment(*LEFT)), demands=[DEMAND]) == []


def test_rsa_route_to_the_wrong_site():
    assert rsa(ring(), DemandPlacement("d", assignment("oms_A_B")),
               demands=[DEMAND]) == [Rule.BROKEN_ROUTE]


def test_rsa_two_demands_on_one_wavelength():
    assert rsa(ring(), DemandPlacement("d", assignment(*LEFT)),
               DemandPlacement("e", assignment(*LEFT)),
               demands=[DEMAND, {**DEMAND, "id": "e"}]) == [Rule.WAVELENGTH_CLASH] * 2


def test_rsa_avoids_what_each_demand_asks():
    demand = {**DEMAND, "constraints": {"avoid": {"assets": ["fiber_B_C_0"]}}}
    assert rsa(ring(), DemandPlacement("d", assignment(*LEFT)),
               demands=[demand]) == [Rule.FORBIDDEN_ASSET]


@pytest.mark.parametrize("best_effort, expected", [(False, [Rule.PATHS_SHARE]), (True, [])])
def test_rsa_protected_pair_that_shares_a_line(best_effort, expected):
    demand = {**DEMAND, "protected": True, "constraints": {"best_effort": best_effort}}
    assert rsa(ring(), DemandPlacement("d", assignment(*LEFT), assignment(*LEFT, slot=2)),
               demands=[demand]) == expected


# -------------------------------------------------------------------- overloaded IP links

def loads(*services, margin=5.0):
    """Services (src, dst, gbps, kind) over one 100G IP link between A and B."""
    m = network("AB")
    light(m, "ab", "oms_A_B")
    m._qot_state["lp-ab"] = replace(m._qot_state["lp-ab"], margin_db=margin)
    for i, (src, dst, gbps, kind) in enumerate(services):
        serve(m, f"s{i}", src, dst, gbps=gbps, **{kind: ("ip-ab",)})
    return m


def over(model):
    return [(r.asset_id, r.detail["from_router"], r.detail["load_gbps"])
            for r in self_check_ip.overloads(model)]


def test_each_direction_has_the_full_rate():
    assert over(loads(("A", "B", 100.0, "working"), ("B", "A", 100.0, "working"))) == []


def test_one_direction_over_its_rate():
    assert over(loads(("A", "B", 60.0, "working"), ("A", "B", 60.0, "protection"),
                      ("B", "A", 60.0, "working"))) == [("ip-ab", "router_A", 120.0)]
    assert over(loads(("B", "A", 60.0, "working"), ("B", "A", 60.0, "working"))) == [
        ("ip-ab", "router_B", 120.0)]


def test_a_link_below_margin_carries_nothing():
    assert over(loads(("A", "B", 10.0, "working"), margin=-0.1)) == [
        ("ip-ab", "router_A", 10.0)]


def test_a_link_without_signal_quality_is_not_judged():
    m = loads(("A", "B", 500.0, "working"))
    m._qot_state.clear()
    assert over(m) == []


def test_direction_is_still_found_beyond_a_removed_link():
    m = network("AB", "BC", "CD")
    for a, b in ("AB", "BC", "CD"):
        light(m, (a + b).lower(), f"oms_{a}_{b}")
    serve(m, "s", "A", "D", gbps=200.0, working=("ip-ab", "ip-bc", "ip-cd"))
    m.remove_ip_link("ip-bc")
    assert over(m) == [("ip-ab", "router_A", 200.0), ("ip-cd", "router_C", 200.0)]


# --------------------------------------------------------------- loading a whole network

def alloc(before, after, *placements, demands=(DEMAND,)):
    return broken(self_check_ip.allocation_rules,
                  (AllocationResult(SOLUTION, placements), after), before, demands=demands)


def reuse(gbps_carried=100.0, shortfall=0.0):
    return AllocationPlacement("d", "", ("lp-ab",), (), restored_gbps=gbps_carried,
                               shortfall_gbps=shortfall)


def ab_network(*loads_gbps):
    m = network("AB")
    light(m, "ab", "oms_A_B")
    for i, gbps in enumerate(loads_gbps):
        serve(m, f"s{i}", "A", "B", gbps=gbps, working=("ip-ab",))
    return m


AB = {"id": "d", "src": "A", "dst": "B"}


def test_allocation_that_overloads_a_link():
    before, after = ab_network(60.0), ab_network(60.0)
    serve(after, "d", "A", "B", gbps=60.0, working=("ip-ab",))
    assert alloc(before, after, reuse(), demands=[AB]) == [Rule.OVERLOAD]


def test_allocation_that_says_it_carries_only_part():
    before, after = ab_network(), ab_network()
    serve(after, "d", "A", "B", gbps=250.0, working=("ip-ab",))
    assert alloc(before, after, reuse(shortfall=150.0), demands=[AB]) == []


def test_allocation_over_a_lightpath_that_is_down():
    before, after = ab_network(), ab_network()
    serve(after, "d", "A", "B", working=("ip-ab",))
    after._qot_state["lp-ab"] = replace(after._qot_state["lp-ab"], margin_db=-0.1)
    new = AllocationPlacement("d", "", (), (run("oms_A_B"),))
    assert alloc(before, after, new, demands=[AB]) == [Rule.OVERLOAD]
    assert alloc(before, after, replace(new, shortfall_gbps=100.0), demands=[AB]) == []


@pytest.mark.parametrize("admits, expected", [
    ("protection_shortfall_gbps", []), ("shortfall_gbps", [Rule.OVERLOAD])])
def test_each_path_answers_for_its_own_shortfall(admits, expected):
    before = ring()
    after = before.clone()
    serve(after, "d", "A", "B", gbps=300.0, protection=("ip-ab",))
    answer = AllocationPlacement("d", "", (), (run("oms_A_D", "oms_D_C", "oms_C_B"),),
                                 ("lp-ab",), **{admits: 200.0})
    assert alloc(before, after, answer, demands=[AB]) == expected


def test_overload_that_was_there_before():
    before = ab_network(150.0)
    assert alloc(before, before.clone()) == []
    after = before.clone()
    serve(after, "d", "A", "B", gbps=10.0, working=("ip-ab",))
    assert alloc(before, after, reuse(), demands=[AB]) == [Rule.OVERLOAD]


def test_allocation_lighting_two_lightpaths_on_one_wavelength():
    before = ring()
    after = before.clone()
    for name in ("x", "y"):
        after.add_lightpath(Lightpath(name, RIGHT, "100G", GRID.freq(3)))
    assert alloc(before, after) == [Rule.WAVELENGTH_CLASH] * 2


def test_allocation_lighting_a_lightpath_over_a_failure():
    before = ring()
    before._failed_assets.add("fiber_D_A_0")
    after = before.clone()
    after.add_lightpath(Lightpath("x", RIGHT, "100G", GRID.freq(3)))
    assert alloc(before, after) == [Rule.FORBIDDEN_ASSET]


def test_allocation_with_overlapping_paths():
    demand = {**DEMAND, "protected": True}
    placement = AllocationPlacement("d", "", (), (run(*LEFT),), (), (run(*LEFT, slot=2),))
    m = ring()
    assert alloc(m, m.clone(), placement, demands=[demand]) == [Rule.PATHS_SHARE]


# ------------------------------------------------------------- flat routing of one demand

def test_flat_paths():
    def paths(*oms, **kw):
        return broken(self_check_ip.path_rules,
                      RoutingResult(SOLUTION, (OmsPath((), oms),)), ring(),
                      src="A", dst="C", constraints=None, **kw)
    assert paths(*LEFT) == []
    assert paths("oms_A_B") == [Rule.BROKEN_ROUTE]


def test_flat_pair():
    def pair(a, b, disjoint, best_effort):
        return broken(
            self_check_ip.path_rules,
            DisjointnessResult(SOLUTION, disjoint, "physical", "link", OmsPath((), a),
                               OmsPath((), b)),
            ring(), src="A", dst="C", constraints=None, basis="physical", level="link",
            best_effort=best_effort)
    assert pair(LEFT, RIGHT, True, False) == []
    assert pair(LEFT, LEFT, True, False) == [Rule.PATHS_SHARE]
    assert pair(LEFT, LEFT, False, True) == []


def test_flat_answer_without_a_pair():
    nothing = DisjointnessResult(SolverStatus.NO_SOLUTION, False, "physical", "link")
    assert broken(self_check_ip.path_rules, nothing, ring(), src="A", dst="C",
                  constraints=None, basis="physical", level="link", best_effort=False) == []


# ---------------------------------------------------------- the real solvers are connected

INVENTORY = dict.fromkeys("ABCD", 9)
BUILD = dict(seed=0, max_iters=6, settle=lambda work: None)
SOLVERS = {
    "route_service": lambda m, qot: route_service(m, qot, "s"),
    "compute_restoration": lambda m, qot: compute_restoration(m, qot, "s"),
    "solve_rsa": lambda m, qot: solve_rsa(m, qot, [DEMAND]),
    "solve_allocation": lambda m, qot: solve_allocation(
        m, qot, [{**DEMAND, "demand_gbps": 100.0}], INVENTORY),
    "solve_allocation_model": lambda m, qot: solve_allocation_model(
        m, qot, [{**DEMAND, "demand_gbps": 100.0}], INVENTORY),
    "build_operating_network": lambda m, qot: build_operating_network(m, qot=qot, **BUILD),
    "compute_paths": lambda m, qot: compute_paths(m, "A", "C", 2),
    "compute_disjoint_paths": lambda m, qot: compute_disjoint_paths(
        m, "A", "C", "physical", "link"),
}


@pytest.mark.parametrize("name", SOLVERS)
def test_solver_that_changes_its_input_is_caught(name, monkeypatch):
    m = ring()

    def spoil():
        m._srlgs["left behind"] = SRLG("left behind", ())

    def qot(**_):
        spoil()
        return ConstQot()(oms_sequence=(), direction=None, mode_id="", loading=None)

    def forbidden(*args):
        spoil()
        return frozenset()
    if name.startswith("compute_") and "paths" in name:
        monkeypatch.setattr(solvers, "forbidden_oms", forbidden)
    with pytest.raises(SelfCheckError) as err:
        SOLVERS[name](m, qot)
    assert [(r.rule, r.asset_id) for r in err.value.broken] == [(Rule.MODEL_DIFFERS,
                                                                 "_srlgs")]


@pytest.mark.parametrize("name", SOLVERS)
def test_solver_runs_unchecked_when_switched_off(name, monkeypatch):
    m = ring()
    calls = Counter()
    monkeypatch.setattr(self_check, "stop_if_broken",
                        lambda after, broken: calls.update([after]))
    with self_check.switched(False):
        SOLVERS[name](m, ConstQot())
    assert not calls
    with self_check.switched(True):
        SOLVERS[name](m, ConstQot())
    assert calls


def test_real_solver_choosing_a_used_wavelength_is_caught(monkeypatch):
    m = ring()
    monkeypatch.setattr(allocation, "first_fit_slot", lambda *a, **k: 0)
    with pytest.raises(SelfCheckError) as err:
        solve_rsa(m, ConstQot(), [{"id": "d", "src": "A", "dst": "B"}])
    assert {r.rule for r in err.value.broken} == {Rule.WAVELENGTH_CLASH}


def test_two_ip_links_on_one_lightpath_are_judged_one_by_one():
    """Supported by the model: each link reports the full rate of the lightpath."""
    m = loads(("A", "B", 100.0, "working"))
    m.add_ip_link(IPLink("ip-2", "router_A", "router_B", "lp-ab"))
    serve(m, "t", "A", "B", gbps=100.0, working=("ip-2",))
    assert over(m) == []
