"""Input that must be refused instead of being taken as something else: a typo read as
"nothing to avoid" or "nothing to do", a lightpath without a route, a physically
impossible change."""
import pytest

from multilayer_optical_network.gnpy_adapter import adapter
from multilayer_optical_network.model import self_check
from multilayer_optical_network.model.allocation import solve_allocation, solve_rsa
from multilayer_optical_network.model.assets import Lightpath, RiskGroup, SRLG
from multilayer_optical_network.model.ip_routing import simulate_ip_routing
from multilayer_optical_network.model.plan import PlanError, plan_from_dict
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.restoration import compute_restoration
from multilayer_optical_network.model.route_service import route_service
from multilayer_optical_network.model.solvers import (
    check_disjointness, compute_disjoint_paths, compute_paths)
from multilayer_optical_network.model.whatif import inject_degradation, inject_failure
from tests.model.small_networks import GRID, ConstQot, light, network, serve


def _triangle():
    m = network("AB", "BC", "CA")
    light(m, "ab", "oms_A_B")
    serve(m, "s", "A", "B", working=("ip-ab",))
    return m


# ---------------------------------------------------------------- what to avoid

BAD_AVOID = [
    pytest.param({"asset": ["oms_A_B"]}, "'asset'", id="misspelt key"),
    pytest.param({"assets": "oms_A_B"}, "list", id="one name instead of a list"),
    pytest.param(["oms_A_B"], "avoid", id="a list instead of the three kinds"),
    pytest.param({"srlgs": ["dukt"]}, "SRLG.*'dukt'", id="unknown SRLG"),
    pytest.param({"risk_groups": ["strom"]}, "risk group.*'strom'", id="unknown risk group"),
    pytest.param({"srlgs": ["storm"]}, "SRLG.*'storm'", id="a risk group given as SRLG"),
]


@pytest.mark.parametrize("avoid, message", BAD_AVOID)
def test_every_solver_refuses_an_avoid_it_cannot_read(avoid, message):
    m, qot, rules = _triangle(), ConstQot(), {"avoid": avoid}
    m.add_risk_group(RiskGroup("storm", ("oms_A_B",)))
    demand = {"id": "d", "src": "A", "dst": "B", "demand_gbps": 50.0, "constraints": rules}
    for solve in (
        lambda: compute_paths(m, "A", "B", 1, rules),
        lambda: compute_disjoint_paths(m, "A", "B", "physical", "link", constraints=rules),
        lambda: route_service(m, qot, "s", avoid=avoid),
        lambda: route_service(m, qot, "s", avoid=avoid, protected=True),
        lambda: compute_restoration(m, qot, "s", avoid),
        lambda: solve_rsa(m, qot, [demand]),
        lambda: solve_rsa(m, qot, [{**demand, "protected": True}]),
        lambda: solve_allocation(m, qot, [demand], {}),
        lambda: solve_allocation(m, qot, [{**demand, "protected": True}], {}),
    ):
        with pytest.raises(ValueError, match=message):
            solve()


@pytest.mark.parametrize("rules, message", [
    ({"avoid_assets": ["oms_A_B"]}, "'avoid_assets'"),
    ({"level": "lnk"}, "'lnk'"),
    ({"basis": "fysical"}, "'fysical'")])
def test_unknown_constraints_are_refused(rules, message):
    m = _triangle()
    demand = {"id": "d", "src": "A", "dst": "B", "demand_gbps": 50.0, "constraints": rules}
    for solve in (lambda: compute_paths(m, "A", "B", 1, rules),
                  lambda: solve_rsa(m, ConstQot(), [demand]),
                  lambda: solve_allocation(m, ConstQot(), [demand], {})):
        with pytest.raises(ValueError, match=message):
            solve()


def test_an_unknown_level_is_refused():
    m = _triangle()
    for basis in ("physical", "srlg"):
        with pytest.raises(ValueError, match="'lnk'"):
            check_disjointness(m, ("oms_A_B",), ("oms_A_C", "oms_C_B"), basis, "lnk")


def test_known_constraints_still_work():
    m = _triangle()
    m.add_srlg(SRLG("duct", ("oms_A_B",)))
    m.add_risk_group(RiskGroup("storm", ("oms_A_B",)))
    for avoid in ({"assets": ("oms_A_B",)}, {"srlgs": ["duct"]}, {"risk_groups": {"storm"}}):
        rules = {"avoid": avoid, "basis": "union", "level": "node", "best_effort": True}
        assert compute_paths(m, "A", "B", 1, rules).paths[0].node_sequence == ("A", "C", "B")
    for nothing in (None, {}, {"avoid": None}, {"avoid": {}}, {"avoid": {"assets": None}}):
        assert len(compute_paths(m, "A", "B", 1, nothing).paths[0].oms_sequence) == 1


# ---------------------------------------------------------------- plans

TEAR = {"op": "teardown_lightpath", "lightpath_id": "lp"}
LIGHT = {"id": "lp", "oms_sequence": ["oms_A_B"], "mode_id": "100G",
         "center_freq_hz": GRID.freq(0)}


@pytest.mark.parametrize("plan, message", [
    ({"operations": [TEAR]}, "ops"), ({}, "ops"), ({"ops": None}, "ops"), ({"ops": "abc"}, "ops"),
    ([TEAR], "ops"), ({"ops": ["teardown"]}, "op 0"),
    ({"ops": [TEAR, {**TEAR, "force": True}]}, "op 1.*'force'"),
    ({"ops": [{"op": "reroute_service", "service_id": "s", "ip_path": ["x"],
               "wich": "protection"}]}, "'wich'"),
    ({"ops": [{"op": "reroute_service", "service_id": "s", "ip_path": "ip-ab"}]}, "ip_path"),
    ({"ops": [{"op": "provision_lightpath", "lightpath": LIGHT, "iplink": {}}]}, "'iplink'"),
    ({"ops": [{"op": "provision_lightpath", "lightpath": {**LIGHT, "slot": 3}}]}, "'slot'"),
    ({"ops": [{"op": "provision_lightpath", "lightpath": None}]}, "op 0"),
])
def test_a_plan_that_cannot_be_read_is_refused(plan, message):
    with pytest.raises(PlanError, match=message):
        plan_from_dict(plan)


def test_an_empty_list_of_steps_is_a_plan():
    assert plan_from_dict({"ops": []}).ops == ()


# ---------------------------------------------------------------- impossible networks

def test_a_lightpath_needs_a_route():
    m = network("AB")
    with pytest.raises(ValueError, match="no OMS"):
        m.add_lightpath(Lightpath("lp", (), "100G", GRID.freq(0)))
    assert m.list_lightpaths() == ()


def _amplifier(m):
    return next(a for a in m.get_oms("oms_A_B").elements if a in m._amplifiers)


def _fiber(m):
    return next(f for f in m.get_oms("oms_A_B").elements if f in m._fibers)


def test_noise_figure_and_loss_cannot_go_below_zero():
    m = _triangle()
    for asset, change in ((_amplifier(m), {"nf_delta": -20.0}), (_fiber(m), {"loss_delta": -1.0})):
        before = m.clone()
        with pytest.raises(ValueError, match="below 0"):
            inject_degradation(m, store=QoTResultStore(), asset_id=asset, **change)
        assert not list(self_check.differences(before, m))


def test_a_degradation_can_be_taken_back():
    m = _triangle()
    for delta in (0.1, 0.2, -0.3):                     # ends a rounding error from 0
        m.apply_loss_delta(_fiber(m), delta)
    assert 0 <= m.get_fiber(_fiber(m)).extra_loss_db < 1e-9
    m.apply_loss_delta(_fiber(m), 0.3)
    m.apply_loss_delta(_fiber(m), -0.1)
    m.apply_loss_delta(_fiber(m), -0.2)
    assert 0 <= m.get_fiber(_fiber(m)).extra_loss_db < 1e-9


def test_a_degradation_whose_recompute_fails_is_taken_back(monkeypatch):
    def broken(**kwargs):
        raise RuntimeError("GNPy failed")
    monkeypatch.setattr(adapter, "gated_qot", broken)
    m = _triangle()
    before = m.clone()
    for asset, change in ((_amplifier(m), {"nf_delta": 2.0}), (_fiber(m), {"loss_delta": 2.0})):
        with pytest.raises(RuntimeError):
            inject_degradation(m, store=QoTResultStore(), asset_id=asset, **change)
        assert not list(self_check.differences(before, m))


# ---------------------------------------------------------------- failures are not forgotten

@pytest.mark.parametrize("change", [
    pytest.param(lambda m: m.set_lightpath_mode("lp-ab", "400G"), id="its mode changes"),
    pytest.param(lambda m: light(m, "new", "oms_A_B", slot=5), id="a neighbour is lit"),
    pytest.param(lambda m: m.remove_lightpath("lp-near"), id="a neighbour is torn down"),
    pytest.param(lambda m: m.apply_nf_delta(_amplifier(m), 1.0), id="an amplifier degrades"),
    pytest.param(lambda m: m.apply_loss_delta(_fiber(m), 1.0), id="a fibre degrades"),
])
def test_a_failed_lightpath_stays_down_when(change):
    m = network("AB", "BC", "CA")
    light(m, "near", "oms_A_B", slot=3)
    light(m, "ab", "oms_A_B")
    serve(m, "s", "A", "B", working=("ip-ab",))
    inject_failure(m, ("oms_B_A",))
    change(m)
    assert [d.service_id for d in simulate_ip_routing(m).dropped_services] == ["s"]
    m.clear_failed()
    assert "lp-ab" not in m._qot_state                 # repaired: to be computed again


# ---------------------------------------------------------------- restoration

def test_restoration_says_whether_protection_is_still_missing():
    m = _triangle()
    light(m, "acb", "oms_A_C", "oms_C_B")
    serve(m, "protected", "A", "B", working=("ip-ab",), protection=("ip-acb",))
    assert compute_restoration(m, ConstQot(), "protected").protection_pending is True
    assert compute_restoration(m, ConstQot(), "s").protection_pending is False
