"""The self-check must recognise each broken state, and only that one.

Each test breaks one rule behind the model's back (through the private registries, since
the public functions refuse or repair it) and expects exactly that rule to be reported."""
import inspect
import json
from dataclasses import replace
from pathlib import Path

import pytest

import multilayer_optical_network
from multilayer_optical_network.gnpy_adapter import adapter
from multilayer_optical_network.gnpy_adapter.adapter import recompute_qot_under_loading
from multilayer_optical_network.model import self_check
from multilayer_optical_network.model.assets import (
    Amplifier, Fiber, FiberType, Lightpath, OMS, RiskGroup, ROADM, SRLG, Transceiver,
)
from multilayer_optical_network.model.ip_assets import IPLink, Router, Service
from multilayer_optical_network.model.modes import default_modes
from multilayer_optical_network.model.network import NetworkModel
from multilayer_optical_network.model.optical_network import OpticalNetworkModel
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.self_check import Rule, SelfCheckError, broken_rules
from multilayer_optical_network.model.whatif import inject_failure, loading_from_model
from multilayer_optical_network.state_file import load_model_from_state_file

from tests.model.small_networks import GRID, light, network, serve

DATA = Path(multilayer_optical_network.__file__).parent / "data"
GERMAN, GERMAN_STATE = DATA / "german_17.json", DATA / "german_17_state.json"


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


# ------------------------------------------------------------ after a complete operation

DOWN = QoTState(float("-inf"), float("-inf"), float("-inf"))


@pytest.mark.parametrize("asset", [
    "lp-ab", "ip-ab", "oms_A_B", "fiber_A_B_0",       # itself, its link, its own line
    "oms_B_A", "fiber_B_A_0",                         # the return line
    "roadm_A", "roadm_B",                             # both end ROADMs
])
def test_lightpath_still_up_on_a_failed_asset(asset):
    m = two_hops()
    m._failed_assets.add(asset)
    found = rules(self_check.up_despite_failure(m, {asset}))
    assert (Rule.UP_DESPITE_FAILURE, "lp-ab") in found
    assert ((Rule.UP_DESPITE_FAILURE, "lp-bc") in found) == (asset == "roadm_B")


def test_lightpath_taken_down_by_a_failed_asset_is_fine():
    m = two_hops()
    m._failed_assets.add("oms_A_B")
    m._qot_state["lp-ab"] = DOWN
    assert list(self_check.up_despite_failure(m, {"oms_A_B"})) == []
    assert list(self_check.down_without_failure(m)) == []


def test_parallel_lines_leave_the_return_line_undecided():
    """With two lines between A and B nobody knows which return line belongs to which."""
    m = two_hops()
    m.add_oms(OMS("second_A_B", "A", "B", ()))
    assert list(self_check.up_despite_failure(m, {"oms_B_A"})) == []
    assert len(list(self_check.up_despite_failure(m, {"oms_A_B"}))) == 1


def test_lightpath_marked_down_without_a_failure():
    m = two_hops()
    m._qot_state["lp-ab"] = DOWN
    assert rules(self_check.down_without_failure(m)) == [(Rule.DOWN_WITHOUT_FAILURE, "lp-ab")]


@pytest.mark.parametrize("off_by, broken", [(0.0, False), (1e-9, False), (0.01, True)])
def test_margin_is_gsnr_minus_requirement_minus_design_margin(off_by, broken):
    m = two_hops()
    q = m._qot_state["lp-ab"]
    m._qot_state["lp-ab"] = replace(q, margin_db=q.margin_db + off_by)
    found = rules(self_check.margins_not_derived(m, ["lp-ab", "lp-bc"]))
    assert found == ([(Rule.MARGIN, "lp-ab")] if broken else [])


def test_margin_of_a_lightpath_that_is_down_is_fine():
    m = two_hops()
    m._qot_state["lp-ab"] = DOWN
    assert list(self_check.margins_not_derived(m, ["lp-ab"])) == []


def test_copy_that_lost_something():
    m = two_hops()
    copy = m.clone()
    assert list(self_check.differences(m, copy)) == []
    copy._services.clear()
    copy.design_margin_db = 0.0
    assert set(rules(self_check.differences(m, copy))) == {
        (Rule.MODEL_DIFFERS, "_services"), (Rule.MODEL_DIFFERS, "design_margin_db")}


def test_failure_that_does_not_take_its_lightpath_down_is_caught(monkeypatch):
    m = two_hops()
    monkeypatch.setattr(NetworkModel, "lightpath_assets", lambda self, lp: frozenset())
    with pytest.raises(SelfCheckError) as err:
        inject_failure(m, ("fiber_A_B_0",))
    assert rules(err.value.broken) == [(Rule.UP_DESPITE_FAILURE, "lp-ab")]


def test_failure_is_judged_on_the_assets_it_names():
    """mark_failed alone records a failure without taking anything down; that is its
    contract, and not the fault of the next injected failure."""
    m = two_hops()
    m.mark_failed(("fiber_A_B_0",))
    inject_failure(m, ("fiber_B_C_0",))


def test_repair_that_leaves_a_lightpath_down_is_caught(monkeypatch):
    m = two_hops()
    inject_failure(m, ("fiber_A_B_0",))
    monkeypatch.setattr(NetworkModel, "lightpath_assets",
                        lambda self, lp: frozenset(("fiber_A_B_0", "fiber_B_C_0")))
    m._failed_assets.add("fiber_B_C_0")
    m._qot_state["lp-bc"] = DOWN
    with pytest.raises(SelfCheckError) as err:
        m.clear_failed(("fiber_A_B_0",))
    assert rules(err.value.broken) == [(Rule.DOWN_WITHOUT_FAILURE, "lp-ab")]


def recompute(m, **kw):
    return recompute_qot_under_loading(model=m, store=QoTResultStore(),
                                       loading=loading_from_model(m), **kw)


def test_recompute_that_revives_a_failed_lightpath_is_caught(monkeypatch):
    m = two_hops()
    inject_failure(m, ("fiber_A_B_0",))
    monkeypatch.setattr(NetworkModel, "lightpath_assets", lambda self, lp: frozenset())
    monkeypatch.setattr(adapter, "gated_qot",
                        lambda **_: (QoTState(16.0, 16.0, 10.5), "result"))
    with pytest.raises(SelfCheckError) as err:
        recompute(m)
    assert rules(err.value.broken) == [(Rule.UP_DESPITE_FAILURE, "lp-ab")]


def test_recompute_that_invents_a_margin_is_caught(monkeypatch):
    m = two_hops()
    monkeypatch.setattr(adapter, "gated_qot",
                        lambda **_: (QoTState(16.0, 16.0, 11.0), "result"))
    with pytest.raises(SelfCheckError) as err:
        recompute(m)
    assert rules(err.value.broken) == [(Rule.MARGIN, "lp-ab"), (Rule.MARGIN, "lp-bc")]


def test_recompute_answers_only_for_what_it_computed(monkeypatch):
    m = two_hops()
    m._qot_state["lp-ab"] = QoTState(16.0, 16.0, 1.0)         # made up, left alone
    del m._qot_state["lp-bc"]
    monkeypatch.setattr(adapter, "gated_qot",
                        lambda **_: (QoTState(16.0, 16.0, 10.5), "result"))
    assert set(recompute(m, only_missing=True)) == {"lp-bc"}


def test_clone_that_forgets_a_registry_is_caught(monkeypatch):
    m = two_hops()
    monkeypatch.setattr(NetworkModel, "_copy_state_into",
                        OpticalNetworkModel._copy_state_into)
    with pytest.raises(SelfCheckError) as err:
        m.clone()
    assert set(rules(err.value.broken)) == {
        (Rule.MODEL_DIFFERS, name) for name in ("_routers", "_ip_links", "_services")}


def test_clone_that_shares_a_registry_is_caught(monkeypatch):
    m = two_hops()

    def share(self, copy):
        NetworkModel_copy(self, copy)
        copy._services = self._services
    NetworkModel_copy = NetworkModel._copy_state_into
    monkeypatch.setattr(NetworkModel, "_copy_state_into", share)
    with pytest.raises(SelfCheckError) as err:
        m.clone()
    assert rules(err.value.broken) == [(Rule.SHARED_REGISTRY, "_services")]


def test_state_file_with_a_margin_that_does_not_add_up_is_caught(tmp_path):
    state = json.loads(GERMAN_STATE.read_text(encoding="utf-8"))
    state["lightpaths"][3]["qot"]["margin_db"] += 0.5
    changed = tmp_path / "state.json"
    changed.write_text(json.dumps(state), encoding="utf-8")
    load_model_from_state_file(GERMAN, GERMAN_STATE, modes=default_modes())
    with pytest.raises(SelfCheckError) as err:
        load_model_from_state_file(GERMAN, changed, modes=default_modes())
    assert rules(err.value.broken) == [(Rule.MARGIN, state["lightpaths"][3]["id"])]
