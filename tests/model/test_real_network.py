"""The sealed real network: what can be measured, what stays hidden, what reaches the model."""
from dataclasses import fields

import pytest

from multilayer_optical_network.model.assets import Lightpath
from multilayer_optical_network.model.ip_assets import Service
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.real_network import (
    FailureSync, Measurement, RealNetwork, UnknownName, sync_failures,
)
from multilayer_optical_network.model.validate import recompute_if_possible
from multilayer_optical_network.model.whatif import inject_failure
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


@pytest.mark.parametrize("bad", [-0.1, float("nan"), float("inf"), "1", True])
def test_a_wrong_design_margin_is_refused(model, bad):
    with pytest.raises(ValueError):
        RealNetwork(model, design_margin_db=bad)


@pytest.mark.parametrize("bad", [
    {F: 3.0, "typo": 1.0}, {F: 3.0, G: -1.0}, {F: 3.0, G: float("nan")},
    {F: 3.0, G: float("inf")}, {F: 3.0, G: "1"},
])
def test_one_wrong_entry_changes_nothing(model, bad):
    real = RealNetwork(model)
    healthy = gsnr(real)
    with pytest.raises((UnknownName, ValueError)):
        real.set_extra_loss(bad)
    assert gsnr(real) == healthy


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
    """GNPy warns about an amplifier that has to make up for a high loss, by its name.
    Once per network it has not seen, so this loss is used in no other test."""
    real = RealNetwork(model, extra_loss_db={F: 21.7})
    gsnr(real)
    assert "edfa" not in caplog.text and "gain" not in caplog.text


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
