"""Guards and diagnostics around one QoT computation.

- GNPy cannot run a single channel, so a helper is added at the far end of the band,
  inside it, with the channels kept ascending in frequency.
- The limiting element is chosen among finite GSNR deltas only. The first noisy element
  goes from +inf to a finite GSNR, a delta of -inf that would always win the ``min``.
- A Transceiver predecessor of the first path element must exist for both the synthesized
  and the file-loaded toy topologies, else ``si`` enters the chain without tx_power
  initialisation.
"""
import math

import pytest
from gnpy.core.elements import Transceiver as GnpyTrx

from multilayer_optical_network.gnpy_adapter.adapter import (
    _ensure_min_two_channels,
    _find_launch_transceiver,
    compute_qot,
)
from multilayer_optical_network.gnpy_adapter.loading import Channel, LoadingState
from multilayer_optical_network.gnpy_adapter.synthesize import build_gnpy_network
from multilayer_optical_network.gnpy_adapter.translate import (
    load_toy,
    resolve_oms_path_to_uids,
)
from multilayer_optical_network.model.assets import Direction, TransceiverMode
from multilayer_optical_network.model.modes import ModeRegistry
from multilayer_optical_network.model.network import NetworkModel  # noqa: F401
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.topology_import import model_from_abstract_graph

from tests.gnpy_adapter.test_ground_truth_bridge import EQPT, TOY

MODE = "400G@7.1dB"


def _line_ab_model() -> "NetworkModel":
    """Importer-built A→B path with two 80 km spans (real amp chain + drop ROADM)."""
    mode = TransceiverMode(id=MODE, bitrate_gbps=400.0, required_gsnr_db=7.1,
                           symbol_rate_baud=87.5e9, channel_spacing_hz=100e9)
    graph = {"nodes": [{"id": "A"}, {"id": "B"}],
             "edges": [{"src": "A", "dst": "B", "length_km": 160.0,
                        "span_lengths_km": [80.0, 80.0]}]}
    return model_from_abstract_graph(graph, modes=ModeRegistry([mode]))


# ------------------------------------------------- the helper of a single channel
@pytest.mark.parametrize("probe_freq, helper_freq", [
    (193.4e12, 196.0e12), (191.4e12, 196.0e12), (196.1e12, 191.5e12)])
def test_the_helper_of_a_single_channel_is_at_the_far_end(probe_freq, helper_freq):
    probe = Channel(probe_freq, 100e9, None, MODE)
    result = _ensure_min_two_channels(LoadingState((probe,)), probe_freq)
    assert probe in result.channels
    assert [c.center_freq_hz for c in result.channels] == pytest.approx(
        sorted((probe_freq, helper_freq)))


# ------------------------------------------------- limiting element
def test_limiting_element_is_the_worst_finite_degradation():
    """The limiting element must be the largest real (finite→finite) degradation, not the
    first amplifier, whose ``inf → finite`` delta is ``-inf``."""
    model = _line_ab_model()
    store = QoTResultStore()
    loading = LoadingState((Channel(193.4e12, 100e9, None, MODE),))
    state, rid = compute_qot(model=model, store=store, oms_sequence=("oms_A_B",),
                             direction=Direction.FORWARD, mode_id=MODE, loading=loading)
    bd = store.get(rid)
    assert state.limiting_element_id is not None
    chosen = next(s for s in bd.snapshots
                  if s.element_id == state.limiting_element_id)
    finite = [s.gsnr_delta_db for s in bd.snapshots if math.isfinite(s.gsnr_delta_db)]
    assert chosen.gsnr_delta_db == min(finite)
    assert finite.index(min(finite)) > 0, "the worst must not simply be the first"


# ------------------------------------------------- launch transceiver
def test_launch_transceiver_found_on_synthesized_topology():
    model = _line_ab_model()
    _eqpt, network = build_gnpy_network(model)
    uids = list(resolve_oms_path_to_uids(model, ("oms_A_B",)))
    by_uid = {n.uid: n for n in network.nodes}
    trx = _find_launch_transceiver(network, uids, by_uid)
    assert isinstance(trx, GnpyTrx), "synthesized path must have a launch Transceiver"


def test_launch_transceiver_found_on_toy_json_topology():
    _eqpt, network = load_toy(eqpt_path=EQPT, topo_path=TOY)
    by_uid = {n.uid: n for n in network.nodes}
    # The toy path's first element is the add ROADM; its Transceiver predecessor
    # is the launch transponder ("trx A" in toy_2span.json).
    trx = _find_launch_transceiver(network, ["ROADM A"], by_uid)
    assert isinstance(trx, GnpyTrx), "toy path must have a launch Transceiver"
    assert trx.uid == "trx A"
