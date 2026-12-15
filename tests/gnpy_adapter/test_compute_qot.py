# GROUND TRUTH (gnpy==2.14.0, symmetric toy_2span.json, 400G@7.1dB @ 193.4 THz):
# Topology: trx A → ROADM A → booster → fiber(80km) → ILA → fiber(80km) → preamp → ROADM Z → trx Z
# Both ends terminate at a ROADM (S3-11 Option B). Each is a TERMINAL ROADM (one
# add or one drop, never both), so per _apply_penalties' half-budget-corrected
# formula each incurs add_drop_osnr + 10*log10(2) = 33 + 3.01 = 36.01 dB (plus
# tx_osnr=35 dB, OpenROADM v4/v5).
# GSNR: fwd ~18.85 dB, bwd ~18.85 dB (symmetric; was ~17.81 dB pre-Task-2, when
# every propagated ROADM was over-charged the bare combined add_drop_osnr).
# Updates on intentional gnpy bumps only.

import math
from dataclasses import replace

import pytest

from multilayer_optical_network.gnpy_adapter.adapter import compute_qot
from multilayer_optical_network.gnpy_adapter.loading import Channel, LoadingState
from multilayer_optical_network.model.assets import (
    Direction,
    TransceiverMode,
)
from multilayer_optical_network.model.modes import ModeRegistry
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.testing import _toy_model


def test_compute_qot_returns_state_and_result_id():
    n = _toy_model()
    store = QoTResultStore()
    loading = LoadingState(channels=(Channel(193.4e12, 100e9, None, "400G@7.1dB"),))
    state, rid = compute_qot(
        model=n,
        store=store,
        oms_sequence=("oms-AZ",),
        direction=Direction.FORWARD,
        mode_id="400G@7.1dB",
        loading=loading,
    )
    assert math.isfinite(state.gsnr_db)
    assert math.isfinite(state.osnr_db)
    assert isinstance(state.mode_feasible, bool)
    assert isinstance(rid, str) and rid


def test_breakdown_cached_in_store_with_one_snapshot_per_element():
    n = _toy_model()
    store = QoTResultStore()
    loading = LoadingState(channels=(Channel(193.4e12, 100e9, None, "400G@7.1dB"),))
    _, rid = compute_qot(
        model=n,
        store=store,
        oms_sequence=("oms-AZ",),
        direction=Direction.FORWARD,
        mode_id="400G@7.1dB",
        loading=loading,
    )
    bd = store.get(rid)
    # Six OMS elements + the terminal drop ROADM appended by C2 Step B -> seven.
    assert len(bd.snapshots) == 7
    # Snapshots are labeled with the resolved model uids in order.
    assert bd.snapshots[0].element_id == "roadm_A"
    assert bd.snapshots[-1].element_id == "roadm_Z"


def test_limiting_element_id_is_stable_uid_not_human_string():
    n = _toy_model()
    store = QoTResultStore()
    loading = LoadingState(channels=(Channel(193.4e12, 100e9, None, "400G@7.1dB"),))
    state, rid = compute_qot(
        model=n,
        store=store,
        oms_sequence=("oms-AZ",),
        direction=Direction.FORWARD,
        mode_id="400G@7.1dB",
        loading=loading,
    )
    bd = store.get(rid)
    assert state.limiting_element_id == bd.limiting_element_id
    if state.limiting_element_id is not None:
        valid = {
            "roadm_A",
            "booster A",
            "east fiber A to ILA",
            "east edfa in ILA",
            "east fiber ILA to Z",
            "east edfa at Z",
            "roadm_Z",
        }
        assert state.limiting_element_id in valid


def test_arbitrary_loading_superset_is_evaluated_without_provisioning():
    """Contract: loading may include channels that are never committed.

    A two-channel superset (make-before-break overlap) must propagate cleanly
    and return a finite GSNR for the probe channel.
    """
    n = _toy_model()
    store = QoTResultStore()
    loading = LoadingState(channels=(
        Channel(193.4e12, 100e9, None, "400G@7.1dB"),
        Channel(193.5e12, 100e9, None, "800G@15.1dB"),
    ))
    state, _ = compute_qot(
        model=n,
        store=store,
        oms_sequence=("oms-AZ",),
        direction=Direction.FORWARD,
        mode_id="400G@7.1dB",
        loading=loading,
    )
    assert math.isfinite(state.gsnr_db)


def test_mode_feasible_flips_when_gsnr_below_required():
    """A mode with required_gsnr_db=100 is always infeasible on a real span."""
    n = _toy_model()
    store = QoTResultStore()
    loading = LoadingState(channels=(Channel(193.4e12, 100e9, None, "impossible"),))
    state, _ = compute_qot(
        model=n,
        store=store,
        oms_sequence=("oms-AZ",),
        direction=Direction.FORWARD,
        mode_id="impossible",
        loading=loading,
    )
    assert state.mode_feasible is False
    assert state.margin_db < 0


def test_probe_roll_off_is_sourced_from_mode_not_hardcoded(monkeypatch):
    """S2-4 follow-up: build_si_for_loading's roll_off scalar must come from the
    probed mode's own TransceiverMode.roll_off, not a bare 0.15 literal that
    ignores which mode is being evaluated."""
    from multilayer_optical_network.gnpy_adapter import adapter as _adapter
    from multilayer_optical_network.gnpy_adapter.translate import build_si_for_loading as _real

    captured = {}

    def _spy(loading, *, baud_rate, roll_off, **kw):
        captured["roll_off"] = roll_off
        return _real(loading, baud_rate=baud_rate, roll_off=roll_off, **kw)

    monkeypatch.setattr(_adapter, "build_si_for_loading", _spy)

    n = _toy_model(roll_off=0.3)
    store = QoTResultStore()
    loading = LoadingState(channels=(
        Channel(center_freq_hz=193.4e12, slot_width_hz=100e9,
                power_dbm=None, mode_id="400G@7.1dB"),
    ))
    compute_qot(model=n, store=store, oms_sequence=("oms-AZ",),
               direction=Direction.FORWARD, mode_id="400G@7.1dB", loading=loading)

    assert captured["roll_off"] == 0.3


def test_compute_qot_is_order_independent_in_loading_channels():
    """Regression for the audit's wrong-carrier-GSNR Critical finding:
    compute_qot must return the SAME GSNR for the probe channel regardless of
    where it sits in loading.channels, since gnpy's SpectralInformation sorts
    by frequency internally and _find_probe_index must track that sort."""
    n = _toy_model(roll_off=0.15)
    store = QoTResultStore()
    probe = Channel(193.4e12, 100e9, None, "400G@7.1dB")
    neighbor_low = Channel(193.2e12, 100e9, None, "400G@7.1dB")
    neighbor_high = Channel(193.6e12, 100e9, None, "400G@7.1dB")

    # Ascending order (already correct today).
    ascending = LoadingState(channels=(neighbor_low, probe, neighbor_high))
    state_ascending, _ = compute_qot(
        model=n, store=store, oms_sequence=("oms-AZ",), direction=Direction.FORWARD,
        mode_id="400G@7.1dB", loading=ascending, center_freq_hz=probe.center_freq_hz)

    # Probe-first order (allocation.py's actual convention -- this is what
    # broke before the fix).
    probe_first = LoadingState(channels=(probe, neighbor_low, neighbor_high))
    state_probe_first, _ = compute_qot(
        model=n, store=store, oms_sequence=("oms-AZ",), direction=Direction.FORWARD,
        mode_id="400G@7.1dB", loading=probe_first, center_freq_hz=probe.center_freq_hz)

    assert state_ascending.gsnr_db == pytest.approx(state_probe_first.gsnr_db, abs=1e-6)


MODE = "400G@7.1dB"


def _mode() -> TransceiverMode:
    return TransceiverMode(
        id=MODE,
        bitrate_gbps=400.0,
        required_gsnr_db=7.1,
        symbol_rate_baud=87.5e9,
        channel_spacing_hz=100e9,
        roll_off=0.15,
    )


def test_only_the_add_and_drop_roadms_are_penalised():
    """On A-M-B the add/drop penalty belongs to A and B. M is passed through, so making
    its add/drop stage worse must change nothing."""
    from multilayer_optical_network.model.topology_import import model_from_abstract_graph

    def gsnr(worse=None):
        n = model_from_abstract_graph(
            {"nodes": [{"id": x} for x in "AMB"],
             "edges": [{"src": a, "dst": b, "length_km": 80.0} for a, b in ("AM", "MB")]},
            modes=ModeRegistry([_mode()]))
        if worse is not None:
            n._roadms[worse] = replace(n._roadms[worse], add_drop_osnr_db=23.0)
        loading = LoadingState(channels=(Channel(193.4e12, 100e9, None, MODE),
                                         Channel(193.5e12, 100e9, None, MODE)))
        return compute_qot(model=n, store=QoTResultStore(),
                           oms_sequence=("oms_A_M", "oms_M_B"),
                           direction=Direction.FORWARD, mode_id=MODE, loading=loading,
                           center_freq_hz=193.4e12)[0].gsnr_db

    nominal = gsnr()
    assert gsnr(worse="roadm_M") == pytest.approx(nominal, abs=1e-9)
    for end in ("roadm_A", "roadm_B"):
        assert gsnr(worse=end) < nominal - 0.5
