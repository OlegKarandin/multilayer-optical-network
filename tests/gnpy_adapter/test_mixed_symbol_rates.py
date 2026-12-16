"""Networks whose lightpaths have different symbol rates. With equal power per channel a
slower signal packs it more densely and disturbs its neighbours more."""
from dataclasses import replace

import pytest

from multilayer_optical_network.gnpy_adapter.adapter import recompute_qot_under_loading
from multilayer_optical_network.gnpy_adapter.loading import Channel, LoadingState
from multilayer_optical_network.model.allocation import make_adapter_evaluator, solve_rsa
from multilayer_optical_network.model.assets import Lightpath, TransceiverMode
from multilayer_optical_network.model.modes import ModeRegistry
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.qot_results import (
    HarvestCache, IncrementCache, QoTCache, QoTResultStore)
from multilayer_optical_network.model.topology_import import model_from_abstract_graph
from multilayer_optical_network.model.validate import _mode_infeasible_detail
from multilayer_optical_network.model.whatif import (
    loading_from_model, max_feasible_mode_view)
from tests.gnpy_adapter.gnpy_by_hand import DirectGnpy, freq
from tests.gnpy_adapter.test_against_gnpy import SAME_DB, THREE_LINKS

PATH = ("oms_A_B", "oms_B_C", "oms_C_D")
SLOTS = range(48)


def _mode(name, gbaud, *, gbps=400.0, needs_db=7.0):
    return TransceiverMode(id=name, bitrate_gbps=gbps, required_gsnr_db=needs_db,
                           symbol_rate_baud=gbaud * 1e9, channel_spacing_hz=100e9)


FAST, SLOW = _mode("fast", 87.5), _mode("slow", 43.75, gbps=200.0)


def _network(*modes):
    return model_from_abstract_graph(THREE_LINKS, modes=ModeRegistry(modes))


def _light(m, slot, mode, lines=PATH):
    m.add_lightpath(Lightpath(f"lp{slot}", lines, mode, freq(slot)))


def _recompute(m, **kwargs):
    recompute_qot_under_loading(model=m, store=QoTResultStore(), loading=loading_from_model(m),
                                **kwargs)


def test_every_neighbour_counts_with_its_own_symbol_rate():
    m = _network(FAST, SLOW)
    for s in SLOTS:
        _light(m, s, "slow" if s % 3 else "fast")
    _recompute(m)
    direct = DirectGnpy(THREE_LINKS).run(
        "ABCD", SLOTS, baud={s: 43.75e9 for s in SLOTS if s % 3})
    back = DirectGnpy(THREE_LINKS).run(
        "DCBA", SLOTS, baud={s: 43.75e9 for s in SLOTS if s % 3})
    for s in (0, 1, 20, 21, 47):
        assert m.get_qot_state(f"lp{s}").gsnr_db == pytest.approx(
            min(direct[s][0], back[s][0]), abs=SAME_DB)


def test_a_wavelength_used_by_two_neighbours_counts_as_the_slower():
    """Slot 21 is a fast lightpath on A-B and a slow one on B-C."""
    m = _network(FAST, SLOW)
    _light(m, 20, "fast")
    m.add_lightpath(Lightpath("ab", PATH[:1], "fast", freq(21)))
    m.add_lightpath(Lightpath("bc", PATH[1:2], "slow", freq(21)))
    _recompute(m)
    worst = min(DirectGnpy(THREE_LINKS).run(p, (20, 21), baud={21: 43.75e9})[20][0]
                for p in ("ABCD", "DCBA"))
    assert m.get_qot_state("lp20").gsnr_db == pytest.approx(worst, abs=SAME_DB)


def test_a_planned_channel_counts_with_its_symbol_rate():
    """A loading may hold channels that are not lit yet."""
    m = _network(FAST, SLOW)
    _light(m, 20, "fast")
    planned = Channel(freq(21), 100e9, None, "slow")
    recompute_qot_under_loading(model=m, store=QoTResultStore(), loading=LoadingState(
        (*loading_from_model(m).channels, planned)))
    worst = min(DirectGnpy(THREE_LINKS).run(p, (20, 21), baud={21: 43.75e9})[20][0]
                for p in ("ABCD", "DCBA"))
    assert m.get_qot_state("lp20").gsnr_db == pytest.approx(worst, abs=SAME_DB)


def test_another_symbol_rate_outdates_the_neighbours():
    m = _network(FAST, replace(FAST, id="fast too"), SLOW)
    for s in (20, 21):
        _light(m, s, "fast")
    _recompute(m)
    m.set_lightpath_mode("lp20", "fast too")                 # the same signal on the line
    assert set(m._qot_state) == {"lp21"}
    _recompute(m, only_missing=True)
    m.set_lightpath_mode("lp20", "slow")
    assert set(m._qot_state) == set()


# ---------------------------------------------------------------- solvers

class _Evaluator:
    """GSNR falls by 1 dB when the neighbours are slow, and is 3 dB better for a slow
    signal."""
    def __init__(self, gsnr_db):
        self.gsnr_db, self.asked = gsnr_db, []

    def __call__(self, *, oms_sequence, direction, mode_id, loading):
        neighbours = {c.mode_id for c in loading.channels[1:]}
        assert loading.channels[0].mode_id == mode_id
        self.asked.append((mode_id, neighbours))
        g = self.gsnr_db + 3 * (mode_id == "slow") - (neighbours == {"slow"})
        return QoTState(g, g, 0.0)


def _rsa_mode(m, qot):
    answer = solve_rsa(m, qot, [{"id": "d", "src": "A", "dst": "B"}])
    return answer.placements[0].working.mode_id if answer.placements else None


@pytest.mark.parametrize("gsnr_db, mode", [
    (9.0, "fast"),            # 8 dB among slow neighbours: enough for 7 + 0.5
    (8.0, "slow"),            # 7 dB is not, though 8 dB among fast ones would have been
    (4.0, None)])
def test_a_mode_must_work_among_the_slowest_neighbours(gsnr_db, mode):
    qot = _Evaluator(gsnr_db)
    assert _rsa_mode(_network(FAST, SLOW), qot) == mode
    assert {n for _, names in qot.asked for n in names} == {"slow"}


def test_modes_with_one_symbol_rate_are_still_tested_together():
    qot = _Evaluator(9.0)
    _rsa_mode(_network(SLOW, replace(SLOW, id="slow too", bitrate_gbps=100.0)), qot)
    assert {mode for mode, _ in qot.asked} == {"slow"}


def test_caches_do_not_change_an_answer():
    m = _network(replace(FAST, required_gsnr_db=14.0), SLOW)
    caches = dict(cache=QoTCache(), harvest_cache=HarvestCache(),
                  increment_cache=IncrementCache())
    demands = [{"id": d, "src": a, "dst": z} for d, a, z in (
        ("1", "A", "B"), ("2", "A", "D"), ("3", "B", "D"), ("4", "D", "A"))]
    plain = solve_rsa(m, make_adapter_evaluator(m, QoTResultStore()), demands)
    for _ in range(2):                                        # cold, then warm
        cached = solve_rsa(m, make_adapter_evaluator(m, QoTResultStore(), **caches), demands)
        assert [p.working.mode_id for p in cached.placements] == [
            p.working.mode_id for p in plain.placements]
        assert [p.working.gsnr_db for p in cached.placements] == pytest.approx(
            [p.working.gsnr_db for p in plain.placements], abs=0.23)   # composed, see there


# ---------------------------------------------------------------- what a measured GSNR says

def test_a_gsnr_says_nothing_about_faster_modes():
    """A slow signal has a higher GSNR than a fast one would have on the same path."""
    faster = _mode("faster", 87.5, gbps=800.0, needs_db=8.0)
    m = _network(faster, SLOW, _mode("slowest", 32.0, gbps=100.0, needs_db=5.0))
    _light(m, 20, "slow")
    m.set_qot_state("lp20", QoTState(12.0, 12.0, 4.5))
    assert max_feasible_mode_view(m)[0].max_feasible_mode == "slow"
    m.set_qot_state("lp20", QoTState(6.0, 6.0, -1.5))
    detail = _mode_infeasible_detail(m, m.get_lightpath("lp20"))
    assert detail["feasible_downshift_modes"] == ["slowest"]


def test_a_slower_signal_has_the_higher_gsnr():
    """What the two lists above rest on, also where nonlinear noise is strong."""
    for fiber in ({}, {"dispersion": 2.5e-6, "effective_area": 55e-12}):
        direct = DirectGnpy(THREE_LINKS, fiber=fiber)
        for neighbour in (87.5e9, 32e9):
            others = {s: neighbour for s in SLOTS if s != 20}
            gsnr = [direct.run("ABCD", SLOTS, baud={**others, 20: own})[20][0]
                    for own in (87.5e9, 64e9, 43.75e9, 32e9)]
            assert gsnr == sorted(gsnr)


def test_a_signal_wider_than_its_channel_is_refused():
    with pytest.raises(ValueError, match="wide"):
        _network(FAST, _mode("wide", 140.0))
