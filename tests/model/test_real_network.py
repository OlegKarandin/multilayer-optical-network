"""The sealed real network: what can be measured, what stays hidden, what reaches the model."""
import json
from dataclasses import fields, replace

import pytest

from multilayer_optical_network.gnpy_adapter import adapter, synthesize
from multilayer_optical_network.model.assets import Lightpath
from multilayer_optical_network.model.commit import commit_plan
from multilayer_optical_network.model.ip_assets import IPLink, Service
from multilayer_optical_network.model.optical_network import FrozenModelError
from multilayer_optical_network.model.plan import (
    Plan, PlanError, ProvisionLightpath, RerouteService, SetModulationFormat, TeardownLightpath,
)
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.real_network import (
    MAX_EXTRA_LOSS_DB, BadLoss, FailureSync, Measurement, RealNetwork, UnknownName,
    both_networks, load_real_network, sync_failures,
)
from multilayer_optical_network.model.snapshots import SnapshotStore
from multilayer_optical_network.model.validate import recompute_if_possible
from multilayer_optical_network.model.whatif import inject_degradation, inject_failure
from multilayer_optical_network.state_file import StateFileError
from multilayer_optical_network.testing import _model_with_lightpath

F = "east fiber A to ILA"
G = "east fiber ILA to Z"


@pytest.fixture
def store():
    return QoTResultStore()


@pytest.fixture
def model(store):
    m = _model_with_lightpath()
    m.add_service(Service("svc", "R1", "R2", 100.0, working_path=("ip1",)))
    recompute_if_possible(m, store)
    return m


@pytest.fixture
def real(model):
    return RealNetwork(model)


def gsnr(real):
    return real.measure()[0].gsnr_db


# ------------------------------------------------------------------ measuring

def test_without_differences_it_reads_like_the_model(model):
    assert gsnr(RealNetwork(model)) == pytest.approx(model.get_qot_state("lp1").gsnr_db, abs=1e-9)


def test_hidden_loss_lowers_the_reading_and_not_the_model(model):
    before = model.get_qot_state("lp1")
    real = RealNetwork(model, extra_loss_db={F: 3.0})
    assert gsnr(real) == pytest.approx(18.377, abs=0.01)
    assert model.get_qot_state("lp1") == before and model._fibers[F].extra_loss_db == 0.0


def test_the_loss_is_a_total_not_a_change(model):
    real = RealNetwork(model)
    healthy = gsnr(real)
    real.set_extra_loss({F: 3.0})
    once = gsnr(real)
    real.set_extra_loss({F: 3.0})
    assert gsnr(real) == once
    real.set_extra_loss({F: 0.0})
    assert gsnr(real) == pytest.approx(healthy, abs=1e-9)


def test_a_loss_reached_in_steps_reads_like_one_set_at_once(model):
    in_steps = RealNetwork(model, extra_loss_db={F: 3.0})
    in_steps.set_extra_loss({F: 0.1})
    assert gsnr(in_steps) == gsnr(RealNetwork(model, extra_loss_db={F: 0.1}))


def test_a_signal_too_weak_for_its_speed_is_not_working(model):
    assert RealNetwork(model, extra_loss_db={F: 30.0}).measure()[0].working is False


def test_its_own_design_margin_decides_what_works(model):
    # 20 dB more loss leaves 0.101 dB at the model's margin of 0.5 dB.
    assert RealNetwork(model, extra_loss_db={F: 20.0}).measure()[0].working is True
    assert RealNetwork(model, extra_loss_db={F: 20.0},
                       design_margin_db=1.0).measure()[0].working is False


def test_its_own_design_margin_also_holds_for_signals_already_computed(model):
    # 11.76 dB above what the mode needs: works up to a margin of 11.7 dB, not at 11.8 dB.
    assert RealNetwork(model, design_margin_db=11.7).measure()[0].working is True
    assert RealNetwork(model, design_margin_db=11.8).measure()[0].working is False
    assert model.design_margin_db == 0.5


@pytest.mark.parametrize("bad", [-0.1, float("nan"), float("inf"), "1", True,
                                 pytest.param(10**400, id="huge")])
def test_a_wrong_design_margin_is_refused(model, bad):
    with pytest.raises(ValueError):
        RealNetwork(model, design_margin_db=bad)


@pytest.mark.parametrize("bad", [
    {F: 3.0, "typo": 1.0}, {F: 3.0, G: -1.0}, {F: 3.0, G: float("nan")},
    {F: 3.0, G: float("inf")}, {F: 3.0, G: "1"}, {F: 3.0, G: 40.1},
    {F: 3.0, G: 10**400},
])
def test_one_wrong_entry_changes_nothing(model, bad):
    real = RealNetwork(model)
    healthy = gsnr(real)
    with pytest.raises((UnknownName, ValueError)):
        real.set_extra_loss(bad)
    assert gsnr(real) == healthy


def test_a_wrong_loss_is_named(real):
    with pytest.raises(BadLoss) as e:
        real.set_extra_loss({F: 3.0, G: -1.0})
    assert e.value.names == (G,) and isinstance(e.value, ValueError)
    assert G in str(e.value) and F not in str(e.value)


def test_a_loss_like_a_break_is_refused_and_the_message_says_what_to_do(real):
    with pytest.raises(BadLoss, match="failure"):
        real.set_extra_loss({F: MAX_EXTRA_LOSS_DB + 0.1})


@pytest.mark.parametrize("fibres", [[F], [G], [F, G]])
def test_the_highest_loss_still_gives_a_result(model, fibres):
    """Above about 50 dB GNPy stops with an error on a line with several spans."""
    real = RealNetwork(model, extra_loss_db=dict.fromkeys(fibres, MAX_EXTRA_LOSS_DB))
    m = real.measure()[0]
    assert m.gsnr_db < 0 and m.working is False
    assert (real.status().down_lightpaths, real.status().unread_lightpaths) == (("lp1",), ())


def test_an_unknown_fibre_is_named(model):
    with pytest.raises(UnknownName) as e:
        RealNetwork(model, extra_loss_db={F: 3.0, "typo": 1.0})
    assert (e.value.kind, e.value.names) == ("fiber", ("typo",))
    assert "typo" in str(e.value) and F not in str(e.value)


def test_it_can_start_with_failed_assets(model):
    m = RealNetwork(model, failed_assets=[F]).measure()[0]
    assert (m.gsnr_db, m.working) == (None, False)
    assert model.failed_assets() == frozenset()


def test_a_measurement_names_no_element(model):
    assert {f.name for f in fields(Measurement)} == {"lightpath_id", "mode_id", "gsnr_db", "working"}


def test_an_unknown_lightpath_is_named(model):
    with pytest.raises(UnknownName) as e:
        RealNetwork(model).measure(["lp1", "typo"])
    assert (e.value.kind, e.value.names) == ("lightpath", ("typo",))


def test_no_log_line_tells_where_the_loss_is(model, caplog):
    """GNPy warns about an amplifier that has to make up for a high loss, by its name."""
    real = RealNetwork(model, extra_loss_db={F: 21.7})
    gsnr(real)
    assert "edfa" not in caplog.text and "gain" not in caplog.text


@pytest.fixture
def designs(monkeypatch):
    """Grows by one with every network that GNPy builds instead of taking it from a cache.
    Whoever finds the network built sees no log line from GNPy and waits less."""
    made, design = [], synthesize.gnpy_design_network

    def counted(*args):
        made.append(1)
        return design(*args)
    monkeypatch.setattr(synthesize, "gnpy_design_network", counted)
    synthesize.clear_network_cache()
    return made


def test_a_guess_of_the_hidden_loss_costs_the_model_as_much_as_any_other(model, store, designs):
    gsnr(RealNetwork(model, extra_loss_db={F: 3.0}))
    for fibre in (F, G):
        designs.clear()
        inject_degradation(model.clone(), store=store, asset_id=fibre, loss_delta=3.0)
        assert len(designs) == 1


def test_a_computation_that_fails_leaves_no_network_to_the_model(
        model, store, designs, monkeypatch):
    def fails(**_):
        synthesize.build_gnpy_network(real._net)
        raise ValueError("math domain error")
    real = RealNetwork(model, extra_loss_db={F: 3.0})
    with monkeypatch.context() as m:
        m.setattr(adapter, "gated_qot", fails)
        assert gsnr(real) is None
    for _ in range(2):                  # the second finds what the first built
        inject_degradation(model.clone(), store=store, asset_id=F, loss_delta=3.0)
    assert len(designs) == 2


def test_the_real_network_does_not_use_what_the_model_built(model, store, designs):
    inject_degradation(model.clone(), store=store, asset_id=F, loss_delta=3.0)
    designs.clear()
    gsnr(RealNetwork(model, extra_loss_db={F: 3.0}))
    assert len(designs) == 1


def test_many_differences_cost_one_computation(model, designs):
    real = RealNetwork(model, extra_loss_db={F: 3.0})
    real.set_extra_loss({F: 1.0, G: 2.0})
    real.set_extra_loss({F: 4.0})
    gsnr(real)
    real.apply(new_lp(193.5e12))
    gsnr(real)                          # the same fibres, so the same network
    assert len(designs) == 1


def test_its_repr_tells_nothing(model):
    real = RealNetwork(model, extra_loss_db={F: 3.0})
    assert F not in repr(real) and "3.0" not in repr(real)


# ------------------------------------------------------------------ cuts, repairs, status

def test_a_cut_takes_the_connection_down_and_is_visible(real):
    assert real.fail([F]) == (F,)
    s = real.status()
    assert (s.failed_assets, s.down_lightpaths) == ((F,), ("lp1",))
    assert [d.service_id for d in s.routing.dropped_services] == ["svc"]
    assert (real.measure()[0].gsnr_db, real.measure()[0].working) == (None, False)


def test_a_healthy_network_has_nothing_down(real):
    s = real.status()
    assert (s.failed_assets, s.down_lightpaths, s.routing.dropped_services) == ((), (), ())


def test_hidden_loss_shows_as_a_down_connection_only(real):
    real.set_extra_loss({F: 30.0})
    s = real.status()
    assert (s.failed_assets, s.down_lightpaths) == ((), ("lp1",))
    assert [d.service_id for d in s.routing.dropped_services] == ["svc"]
    assert F not in repr(s) and "edfa" not in repr(s)


def test_a_mended_cut_leaves_the_hidden_loss(real):
    real.set_extra_loss({F: 3.0})
    weak = gsnr(real)
    real.fail([F])
    assert real.repair([F]) == (F,)
    assert gsnr(real) == pytest.approx(weak, abs=1e-9)


@pytest.fixture
def off(model):
    """The model with a stored signal that a computation does not give, as in a file."""
    state = model.get_qot_state("lp1")
    model.set_qot_state("lp1", replace(
        state, gsnr_db=state.gsnr_db + 0.06, margin_db=state.margin_db + 0.06))
    return model


def test_a_mended_cut_reads_as_before_when_the_stored_signal_was_off(off):
    real = RealNetwork(off)
    before = real.measure()
    real.fail([F])
    real.measure()
    real.repair([F])
    assert real.measure() == before


def test_a_loss_taken_away_reads_as_before_when_the_stored_signal_was_off(off):
    real = RealNetwork(off)
    before = real.measure()
    real.set_extra_loss({F: 3.0})
    real.measure()
    real.set_extra_loss({F: 0.0})
    assert real.measure() == before


def test_what_is_down_in_the_model_stays_down(off):
    inject_failure(off, (F,))
    real = RealNetwork(off)
    assert real.status().down_lightpaths == ("lp1",) and gsnr(real) is None


def test_a_loss_set_during_a_cut_is_there_after_the_repair(real, model):
    real.fail([F])
    real.set_extra_loss({F: 3.0})
    assert gsnr(real) is None
    real.repair([F])
    assert gsnr(real) == pytest.approx(gsnr(RealNetwork(model, extra_loss_db={F: 3.0})), abs=1e-9)


def test_failing_an_unknown_asset_changes_nothing(real):
    with pytest.raises(UnknownName) as e:
        real.fail([F, "typo"])
    assert (e.value.kind, e.value.names) == ("asset", ("typo",))
    assert real.status().failed_assets == ()


def test_repairing_what_is_not_failed_changes_nothing(real):
    real.fail([F])
    assert real.repair([G]) == () and real.status().failed_assets == (F,)


def test_repairing_nothing_changes_nothing(real):
    real.fail([F])
    assert real.repair([]) == () and real.status().failed_assets == (F,)


def test_repairing_an_unknown_asset_changes_nothing(real):
    real.fail([F])
    with pytest.raises(UnknownName) as e:
        real.repair([F, "typo"])
    assert (e.value.kind, e.value.names) == ("asset", ("typo",))
    assert real.status().failed_assets == (F,)


def test_a_site_is_failed_and_repaired_as_its_roadm(real):
    assert real.fail(["A"]) == ("roadm_A",)
    assert real.repair(["A"]) == ("roadm_A",) and real.status().failed_assets == ()


def test_a_signal_without_a_result_is_listed_as_unread(real, monkeypatch):
    def fails(**_):
        raise ValueError("math domain error")
    real.apply(new_lp(193.5e12))
    monkeypatch.setattr(adapter, "gated_qot", fails)
    s = real.status()
    assert (s.unread_lightpaths, s.down_lightpaths) == (("lp1", "lp2"), ())
    assert [(m.gsnr_db, m.working) for m in real.measure()] == [(None, None)] * 2


def test_a_cut_lightpath_counts_as_down_not_as_unread(real):
    real.fail([F])
    assert real.status().unread_lightpaths == ()


# ------------------------------------------------------------------ telling the model

def test_sync_copies_cuts_and_repairs_but_no_loss(model, real, store):
    real.set_extra_loss({G: 3.0})
    real.fail([F])
    assert sync_failures(model, real, store=store) == FailureSync((F,), (), ())
    assert model.failed_assets() == {F} and model._fibers[G].extra_loss_db == 0.0
    assert model.ip_link_capacity_gbps("ip1") == 0.0
    real.repair([F])
    assert sync_failures(model, real, store=store).cleared == (F,)
    assert model.failed_assets() == frozenset()
    assert model.get_qot_state("lp1").gsnr_db == pytest.approx(18.858, abs=0.01)


def test_sync_with_nothing_new_keeps_a_shared_old_failure(model, store):
    inject_failure(model, (F,))
    real = RealNetwork(model)
    assert sync_failures(model, real, store=store) == FailureSync((), (), ())
    assert model.failed_assets() == {F}


def test_sync_clears_one_failure_and_adds_another(model, store):
    inject_failure(model, (F,))
    real = RealNetwork(model)
    real.repair([F])
    real.fail([G])
    assert sync_failures(model, real, store=store) == FailureSync((G,), (F,), ())
    assert model.failed_assets() == {G}


def test_sync_skips_what_the_model_does_not_have(model, store):
    larger = model.clone()
    larger.add_lightpath(Lightpath("lp2", ("oms-AZ",), "400G@7.1dB", 193.5e12))
    real = RealNetwork(larger)
    real.fail(["lp2", F])
    assert sync_failures(model, real, store=store) == FailureSync((F,), (), ("lp2",))
    assert model.failed_assets() == {F}


# ------------------------------------------------------------------ changes to both networks

def new_lp(freq, lp_id="lp2", oms="oms-AZ", ip_link=None):
    return ProvisionLightpath(Lightpath(lp_id, (oms,), "400G@7.1dB", freq), ip_link)


def commit(model, store, real, *ops, **options):
    return commit_plan(SnapshotStore(initial=model), Plan(ops), store_results=store,
                       dry_run=False, confirm=True, actuator=both_networks(real), **options)


def test_a_connection_lit_after_the_fault_reads_the_faulty_signal(real):
    real.set_extra_loss({F: 10.0})
    real.apply(new_lp(193.5e12))
    assert real.measure(["lp2"])[0].gsnr_db < 17.0          # healthy: 18.9


def test_a_connection_lit_over_a_cut_is_down(real):
    real.fail([F])
    real.apply(new_lp(193.5e12))
    assert real.status().down_lightpaths == ("lp1", "lp2")


# The return line too: a lightpath is two signals, one each way.
@pytest.mark.parametrize("oms", ["oms-AZ", "oms-ZA"])
def test_a_channel_in_use_is_refused(real, oms):
    before = real.measure()
    with pytest.raises(PlanError):
        real.apply(new_lp(193.4e12, oms=oms))
    assert real.measure() == before and [m.lightpath_id for m in before] == ["lp1"]


def test_a_channel_outside_the_grid_is_refused(real):
    """It could not be computed, and every lightpath after it would lose its reading."""
    with pytest.raises(PlanError):
        real.apply(new_lp(250e12))
    assert [m.lightpath_id for m in real.measure()] == ["lp1"]


def test_every_kind_of_step_reaches_the_real_network(real):
    real.apply(SetModulationFormat("lp1", "800G@15.1dB"))
    assert real.measure()[0].mode_id == "800G@15.1dB"
    real.apply(new_lp(193.5e12, ip_link=IPLink("ip2", "R1", "R2", "lp2")))
    real.apply(RerouteService("svc", ("ip2",)))
    real.apply(TeardownLightpath("lp1"))
    s = real.status()
    assert ([u.ip_link_id for u in s.routing.utilizations], s.routing.dropped_services) == (["ip2"], ())


def test_a_refused_step_changes_nothing_and_tells_no_loss(real):
    real.set_extra_loss({F: 3.0})
    before = real.measure()
    for op in (TeardownLightpath("typo"), SetModulationFormat("lp1", "typo"),
               RerouteService("svc", ("typo",)), new_lp(193.5e12, oms="typo"),
               new_lp(193.5e12, ip_link=IPLink("ip1", "R1", "R2", "lp2"))):
        with pytest.raises(PlanError) as e:
            real.apply(op)
        assert F not in str(e.value) and "edfa" not in str(e.value)
    assert real.measure() == before


def test_a_committed_plan_reaches_both(model, real, store):
    r = commit(model, store, real, new_lp(193.5e12))
    assert r.status == "committed" and "lp2" in model._lightpaths and len(real.measure()) == 2


def test_a_step_the_real_network_refuses_is_in_neither(model, real, store):
    real.apply(new_lp(193.5e12, "other"))
    r = commit(model, store, real, new_lp(193.5e12))
    assert r.status == "committed_with_failures" and "lp2" not in model._lightpaths
    assert {m.lightpath_id for m in real.measure()} == {"lp1", "other"}


def test_a_step_the_model_refuses_is_in_neither(model, real, store):
    """The real network no longer has lp1, so it refuses the first step; the model then
    still has lp1 and refuses the second, which the real network would accept."""
    real.apply(TeardownLightpath("lp1"))
    r = commit(model, store, real, TeardownLightpath("lp1"), new_lp(193.5e12, "lp1"),
               dropped_tolerance_gbps=100.0)
    assert (r.status, r.failed_ops) == ("committed_with_failures", 2)
    assert real.measure() == ()
    assert model.get_lightpath("lp1").center_freq_hz == 193.4e12


def test_a_frozen_model_leaves_the_step_in_neither(model, real):
    with pytest.raises(FrozenModelError):
        both_networks(real)(model.freeze(), new_lp(193.5e12))
    assert [m.lightpath_id for m in real.measure()] == ["lp1"]


# ------------------------------------------------------------------ start file

def test_the_start_file(model, tmp_path):
    path = tmp_path / "real.json"
    path.write_text(json.dumps(
        {"extra_loss_db": {F: 3.0}, "failed_assets": [], "design_margin_db": 0.5}))
    assert gsnr(load_real_network(model, path)) == pytest.approx(18.377, abs=0.01)


def test_the_start_file_can_hold_failures_and_a_margin(model, tmp_path):
    path = tmp_path / "real.json"
    path.write_text(json.dumps({"failed_assets": [F]}))
    assert load_real_network(model, path).status().failed_assets == (F,)
    path.write_text(json.dumps({"design_margin_db": 11.8}))
    assert load_real_network(model, path).measure()[0].working is False


def test_an_empty_start_file_changes_nothing(model, tmp_path):
    path = tmp_path / "real.json"
    path.write_text("{}")
    real = load_real_network(model, path)
    assert gsnr(real) == pytest.approx(model.get_qot_state("lp1").gsnr_db, abs=1e-9)
    assert real.status().failed_assets == ()


@pytest.mark.parametrize("bad", [
    '{"extra_los_db": {}}', '{"extra_loss_db": {"typo": 1}}', '{"extra_loss_db": {"%s": -1}}' % F,
    '[]', '{"extra_loss_db": []}', '{"extra_loss_db": {"%s": NaN}}' % F,
    '{"failed_assets": ["typo"]}', '{"failed_assets": "A"}', '{"failed_assets": [["A"]]}',
    '{"extra_loss_db": {"%s": 60}}' % F,
    pytest.param('{"extra_loss_db": {"%s": 1%s}}' % (F, "0" * 400), id="huge loss"),
    pytest.param('{"design_margin_db": 1%s}' % ("0" * 400), id="huge margin"),
    '{"design_margin_db": "1"}', '{"extra_loss_db": ',
])
def test_a_wrong_start_file_is_refused(model, tmp_path, bad):
    path = tmp_path / "real.json"
    path.write_text(bad)
    with pytest.raises(StateFileError) as e:
        load_real_network(model, path)
    assert str(path) in str(e.value)
