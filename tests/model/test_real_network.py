"""The sealed real network: what can be measured, what stays hidden, what reaches the model."""
from dataclasses import fields

import pytest

from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.real_network import (
    Measurement, RealNetwork, UnknownName,
)
from multilayer_optical_network.model.validate import recompute_if_possible
from multilayer_optical_network.testing import _model_with_lightpath

F = "east fiber A to ILA"
G = "east fiber ILA to Z"


@pytest.fixture
def store():
    return QoTResultStore()


@pytest.fixture
def model(store):
    m = _model_with_lightpath()
    recompute_if_possible(m, store)
    return m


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
    """GNPy warns about an amplifier that has to make up for a high loss, by its name."""
    real = RealNetwork(model, extra_loss_db={F: 20.0})
    gsnr(real)
    assert "edfa" not in caplog.text and "gain" not in caplog.text


def test_its_repr_tells_nothing(model):
    real = RealNetwork(model, extra_loss_db={F: 3.0})
    assert F not in repr(real) and "3.0" not in repr(real)
