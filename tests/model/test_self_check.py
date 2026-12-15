"""The self-check must recognise each broken state, and only that one.

Each test breaks one rule behind the model's back (through the private registries, since
the public functions refuse or repair it) and expects exactly that rule to be reported."""
import inspect
from dataclasses import replace

import pytest

from multilayer_optical_network.model import self_check
from multilayer_optical_network.model.assets import (
    Amplifier, Fiber, FiberType, Lightpath, OMS, RiskGroup, ROADM, SRLG, Transceiver,
)
from multilayer_optical_network.model.ip_assets import IPLink, Router, Service
from multilayer_optical_network.model.network import NetworkModel
from multilayer_optical_network.model.optical_network import OpticalNetworkModel
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.self_check import Rule, SelfCheckError, broken_rules

from tests.model.small_networks import GRID, light, network, serve


@pytest.fixture(autouse=True)
def checking():
    """Switch the check on, and forget the errors these tests provoke on purpose."""
    with self_check.switched(True):
        yield
    self_check.raised.clear()


def rules(records):
    return [(r.rule, r.asset_id) for r in records]


def two_hops():
    """A-B-C with one lightpath per span and a service from A to C over both."""
    m = network("AB", "BC")
    light(m, "ab", "oms_A_B")
    light(m, "bc", "oms_B_C")
    serve(m, "s", "A", "C", working=("ip-ab", "ip-bc"))
    return m


# ------------------------------------------------------- after every change to a model

def test_a_sound_network_breaks_no_rule():
    assert broken_rules(two_hops()) == ()


def test_oms_lookup_out_of_step_with_the_oms_list():
    m = two_hops()
    m._oms_by_ends[("A", "B")] = ()
    assert rules(broken_rules(m)) == [(Rule.OMS_LOOKUP, "A->B")]


def test_signal_quality_of_a_lightpath_that_does_not_exist():
    m = two_hops()
    m._qot_state["gone"] = m._qot_state["lp-ab"]
    assert rules(broken_rules(m)) == [(Rule.QOT_WITHOUT_LIGHTPATH, "gone")]


def test_ip_link_on_a_lightpath_that_does_not_exist():
    m = two_hops()
    m._ip_links["ip-ab"] = replace(m._ip_links["ip-ab"], lightpath_id="gone")
    assert rules(broken_rules(m)) == [(Rule.IP_LINK_WITHOUT_LIGHTPATH, "ip-ab")]


def test_ip_link_between_other_sites_than_its_lightpath():
    m = two_hops()
    m._ip_links["ip-ab"] = replace(m._ip_links["ip-ab"], lightpath_id="lp-bc")
    assert rules(broken_rules(m)) == [(Rule.IP_LINK_SITES, "ip-ab")]


def test_ip_link_may_be_written_from_either_end():
    m = two_hops()
    link = m._ip_links["ip-ab"]
    m._ip_links["ip-ab"] = replace(link, a_router=link.z_router, z_router=link.a_router)
    assert broken_rules(m) == ()


@pytest.mark.parametrize("freq", [GRID.freq(GRID.num_slots), GRID.freq(0) - 1e12])
def test_lightpath_outside_the_models_own_grid(freq):
    m = two_hops()
    m._grid = GRID
    m._lightpaths["lp-ab"] = replace(m._lightpaths["lp-ab"], center_freq_hz=freq)
    assert rules(broken_rules(m)) == [(Rule.OFF_GRID, "lp-ab")]


def test_lightpath_between_two_grid_slots():
    m = two_hops()
    m._grid = GRID
    m._lightpaths["lp-ab"] = replace(
        m._lightpaths["lp-ab"], center_freq_hz=GRID.freq(0) + 0.3 * GRID.spacing_hz)
    assert rules(broken_rules(m)) == [(Rule.OFF_GRID, "lp-ab")]


def test_a_model_without_a_grid_has_no_grid_rule():
    m = two_hops()
    m._grid = None
    m._lightpaths["lp-ab"] = replace(m._lightpaths["lp-ab"], center_freq_hz=1e12)
    assert broken_rules(m) == ()


@pytest.mark.parametrize("which", ["working_path", "protection_path"])
def test_service_path_that_does_not_reach_the_destination(which):
    m = two_hops()
    m._services["s"] = replace(m._services["s"], **{which: ("ip-ab",)})
    assert rules(broken_rules(m)) == [(Rule.SERVICE_PATH, "s")]


def test_service_path_naming_a_removed_link_is_legal():
    m = two_hops()
    m.remove_ip_link("ip-ab")
    m.remove_lightpath("lp-bc")
    assert broken_rules(m) == ()


def test_missing_signal_quality_is_legal():
    m = two_hops()
    m._qot_state.clear()
    assert broken_rules(m) == ()


# ---------------------------------------------------------------- where the check runs

MODES = network("AB").modes
CHANGES = {
    "register_fiber_type": lambda m: m.register_fiber_type(FiberType("X", 0.2)),
    "add_fiber": lambda m: m.add_fiber(Fiber("f", "A", "B", 1.0, next(iter(m._fiber_types)))),
    "add_amplifier": lambda m: m.add_amplifier(Amplifier("a", "X", 1.0, 5.0)),
    "add_roadm": lambda m: m.add_roadm(ROADM("r")),
    "add_transceiver": lambda m: m.add_transceiver(Transceiver("t", "A")),
    "add_oms": lambda m: m.add_oms(OMS("o", "A", "C", ())),
    "add_lightpath": lambda m: m.add_lightpath(
        Lightpath("lp", ("oms_A_B",), "100G", GRID.freq(7))),
    "remove_lightpath": lambda m: m.remove_lightpath("lp-bc"),
    "add_srlg": lambda m: m.add_srlg(SRLG("g", ())),
    "add_risk_group": lambda m: m.add_risk_group(RiskGroup("g", ())),
    "define_risk_group": lambda m: m.define_risk_group("g", ()),
    "set_qot_state": lambda m: m.set_qot_state("lp-ab", QoTState(9.0, 9.0, 3.5)),
    "set_lightpath_mode": lambda m: m.set_lightpath_mode("lp-ab", "400G"),
    "apply_nf_delta": lambda m: m.apply_nf_delta(next(iter(m._amplifiers)), 1.0),
    "apply_loss_delta": lambda m: m.apply_loss_delta(next(iter(m._fibers)), 1.0),
    "mark_failed": lambda m: m.mark_failed(("roadm_A",)),
    "clear_failed": lambda m: m.clear_failed(),
    "add_router": lambda m: m.add_router(Router("r", "A")),
    "add_ip_link": lambda m: m.add_ip_link(IPLink("ip", "router_A", "router_B", "lp-ab")),
    "remove_ip_link": lambda m: m.remove_ip_link("ip-ab"),
    "add_service": lambda m: m.add_service(Service("t", "router_A", "router_B", 1.0)),
    "set_service_working_path":
        lambda m: m.set_service_working_path("s", ("ip-ab", "ip-bc")),
    "set_service_protection_path":
        lambda m: m.set_service_protection_path("s", ("ip-ab", "ip-bc")),
}


def test_every_function_that_changes_the_model_is_listed_above():
    changing = {name for cls in (OpticalNetworkModel, NetworkModel)
                for name, f in vars(cls).items()
                if inspect.isfunction(f) and "self._check_mutable()" in inspect.getsource(f)}
    assert changing == set(CHANGES)


@pytest.mark.parametrize("change", CHANGES)
def test_every_change_is_checked(change):
    m = two_hops()
    m._qot_state["gone"] = m._qot_state["lp-ab"]
    with pytest.raises(SelfCheckError) as err:
        CHANGES[change](m)
    assert (Rule.QOT_WITHOUT_LIGHTPATH, "gone") in rules(err.value.broken)
    assert self_check.raised == [err.value]


@pytest.mark.parametrize("change", CHANGES)
def test_no_change_is_checked_when_switched_off(change):
    m = two_hops()
    m._qot_state["gone"] = m._qot_state["lp-ab"]
    with self_check.switched(False):
        CHANGES[change](m)
    assert self_check.raised == []


def test_the_optical_model_alone_is_checked_too():
    m = OpticalNetworkModel(modes=MODES)
    m._oms_by_ends[("A", "B")] = ("gone",)
    with pytest.raises(SelfCheckError):
        m.add_roadm(ROADM("r"))


def test_a_swallowed_error_is_still_recorded():
    m = two_hops()
    m._oms_by_ends.clear()
    try:
        m.add_roadm(ROADM("r"))
    except Exception:
        pass
    assert len(self_check.raised) == 1


def test_switching_restores_the_previous_setting():
    with self_check.switched(False):
        with self_check.switched(True):
            assert self_check.ENABLED
        assert not self_check.ENABLED
