"""The adapter against GNPy run directly (see `gnpy_by_hand.py`): the same GSNR and OSNR for
the same network, whatever is changed in it."""
import json
from dataclasses import replace

import pytest

from multilayer_optical_network.data import reference_state, reference_topology
from multilayer_optical_network.gnpy_adapter.adapter import compute_qot, harvest_qot
from multilayer_optical_network.gnpy_adapter.loading import Channel, LoadingState
from multilayer_optical_network.model.assets import Direction, TransceiverMode
from multilayer_optical_network.model.modes import ModeRegistry, default_modes
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.topology_import import model_from_abstract_graph
from multilayer_optical_network.state_file import load_model_from_state_file
from tests.gnpy_adapter.gnpy_by_hand import BAUD_HZ, SPACING_HZ, DirectGnpy, freq

SAME_DB = 1e-4
FULL = tuple(range(48))
HALF_RATE = BAUD_HZ / 2


def _line(**spans):
    """`_line(AB=[80, 80])`: sites A and B joined by two 80 km spans."""
    return {"nodes": [{"id": s} for s in sorted(set("".join(spans)))],
            "edges": [{"src": a, "dst": b, "length_km": sum(km), "span_lengths_km": km}
                      for (a, b), km in spans.items()]}


THREE_LINKS = _line(AB=[80.0, 80.0], BC=[60.0, 100.0, 70.0], CD=[40.0])


def _model(graph, *, baud_hz=BAUD_HZ, nf=None, tilt=None, gain=None, loss=None, target=None,
           add_drop=None, fiber=None):
    m = model_from_abstract_graph(graph, modes=ModeRegistry([TransceiverMode(
        id="mode", bitrate_gbps=400.0, required_gsnr_db=7.1, symbol_rate_baud=baud_hz,
        channel_spacing_hz=SPACING_HZ)]))

    def change(registry, name, **values):
        registry[name] = replace(registry[name], **values)
    for field, changes in (("nf_db", nf), ("tilt_db", tilt), ("gain_db", gain)):
        for (a, b, i), x in (changes or {}).items():
            change(m._amplifiers, f"amp_{a}_{b}_{i}", **{field: x})
    for (a, b, i), x in (loss or {}).items():
        change(m._fibers, f"fiber_{a}_{b}_{i}", extra_loss_db=x)
    for field, changes in (("target_pch_out_db", target), ("add_drop_osnr_db", add_drop)):
        for site, x in (changes or {}).items():
            change(m._roadms, f"roadm_{site}", **{field: x})
    if fiber:
        change(m._fiber_types, "SSMF", **fiber)
    return m


def _lines(path):
    return tuple(f"oms_{a}_{b}" for a, b in zip(path, path[1:]))


def _ours(m, path, slots, probe, *, baud=None, power_dbm=None, direction=Direction.FORWARD):
    loading = LoadingState(tuple(
        Channel(freq(s), SPACING_HZ, (power_dbm or {}).get(s), "mode", (baud or {}).get(s))
        for s in slots))
    state, _ = compute_qot(model=m, store=QoTResultStore(), oms_sequence=_lines(path),
                           direction=direction, mode_id="mode", loading=loading,
                           center_freq_hz=freq(probe))
    return state.gsnr_db, state.osnr_db


@pytest.mark.parametrize("changes, slots, probe", [
    pytest.param({}, FULL, 20, id="full fibre"),
    pytest.param({}, FULL, 0, id="lowest channel"),
    pytest.param({}, FULL, 47, id="highest channel"),
    pytest.param({}, (3, 20, 21, 40), 20, id="four channels"),
    pytest.param({"nf": {("B", "C", 1): 9.0}}, FULL, 20, id="noisy amplifier"),
    pytest.param({"nf": {("C", "B", 1): 9.0}}, FULL, 20, id="noisy in the other direction"),
    pytest.param({"loss": {("B", "C", 1): 12.0}}, FULL, 20, id="12 dB extra loss"),
    pytest.param({"gain": {("B", "C", 1): 12.0}}, FULL, 20, id="other gain"),
    pytest.param({"tilt": {("B", "C", 1): -2.0}}, FULL, 3, id="tilted amplifier"),
    pytest.param({"target": {"B": -17.0}}, FULL, 20, id="ROADM on the way at -17 dBm"),
    pytest.param({"target": {"A": -17.0}}, FULL, 20, id="sending ROADM at -17 dBm"),
    pytest.param({"target": {"A": -24.0}}, FULL, 20, id="sending ROADM at -24 dBm"),
    pytest.param({"add_drop": {"A": 25.0, "B": 28.0}}, FULL, 20, id="add/drop noise"),
    pytest.param({"fiber": {"dispersion": 4e-6, "effective_area": 72e-12}}, FULL, 20,
                 id="other fibre"),
])
def test_one_path(changes, slots, probe):
    direct = DirectGnpy(THREE_LINKS, **changes)
    m = _model(THREE_LINKS, **changes)
    assert _ours(m, "ABCD", slots, probe) == pytest.approx(
        direct.run("ABCD", slots)[probe], abs=SAME_DB)
    assert _ours(m, "DCBA", slots, probe) == pytest.approx(
        direct.run("DCBA", slots)[probe], abs=SAME_DB)
    assert _ours(m, "ABCD", slots, probe, direction=Direction.BACKWARD) == pytest.approx(
        direct.run("DCBA", slots)[probe], abs=SAME_DB)


@pytest.mark.parametrize("baud, power_dbm", [
    pytest.param({s: HALF_RATE for s in FULL if s != 20}, {}, id="slower neighbours"),
    pytest.param({20: HALF_RATE}, {}, id="slower channel"),
    pytest.param({}, {20: -24.0}, id="weak transmitter"),
    pytest.param({}, {20: 3.0}, id="strong transmitter"),
])
def test_channels_that_differ(baud, power_dbm):
    direct = DirectGnpy(THREE_LINKS).run("ABCD", FULL, baud=baud, power_dbm=power_dbm)
    ours = _ours(_model(THREE_LINKS), "ABCD", FULL, 20, baud=baud, power_dbm=power_dbm)
    assert ours == pytest.approx(direct[20], abs=SAME_DB)


def test_a_mode_with_another_symbol_rate():
    direct = DirectGnpy(THREE_LINKS).run("ABCD", FULL, baud={s: HALF_RATE for s in FULL})
    ours = _ours(_model(THREE_LINKS, baud_hz=HALF_RATE), "ABCD", FULL, 20)
    assert ours == pytest.approx(direct[20], abs=SAME_DB)


def test_a_single_channel_is_not_changed_by_its_helper():
    """GNPy cannot run one channel alone, so the adapter adds a second one. Compared with
    a second channel that is both far away and too weak to matter."""
    direct = DirectGnpy(THREE_LINKS)
    for probe, other in ((2, 45), (20, 40), (47, 3)):
        alone = direct.run("ABCD", (probe, other), power_dbm={other: -60.0})[probe]
        assert _ours(_model(THREE_LINKS), "ABCD", (probe,), probe) == pytest.approx(
            alone, abs=1e-3)


def test_all_channels_at_once():
    """What the solvers use: the quality of every slot from one propagation."""
    changes = {"nf": {("B", "C", 1): 9.0}, "target": {"A": -18.0}}
    direct = DirectGnpy(THREE_LINKS, **changes).run("ABCD", FULL)
    loading = LoadingState(tuple(Channel(freq(s), SPACING_HZ, None, "mode") for s in FULL))
    ours = harvest_qot(_model(THREE_LINKS, **changes), _lines("ABCD"), Direction.FORWARD,
                       "mode", loading)
    assert set(ours) == set(FULL)
    for s in FULL:
        assert (ours[s].gsnr_db, ours[s].osnr_db) == pytest.approx(direct[s], abs=SAME_DB)


def test_the_stored_quality_of_german_17():
    """Each lightpath of the packaged network, under the channels really lit on its way: the
    stored GSNR is GNPy's for the worse of the two directions."""
    topology = reference_topology("german_17")
    direct = DirectGnpy(json.loads(topology.read_text(encoding="utf-8"))["graph"])
    m = load_model_from_state_file(topology, reference_state("german_17"),
                                   modes=default_modes())
    grid = m._grid
    lit = {}
    for lp in m.list_lightpaths():
        for line in lp.oms_sequence:
            a, b = m.get_oms(line).src_node_id, m.get_oms(line).dst_node_id
            for hop in ((a, b), (b, a)):
                lit.setdefault(hop, set()).add(grid.slot_of(lp.center_freq_hz))
    for lp in m.list_lightpaths():
        path = [m.get_oms(line).src_node_id for line in lp.oms_sequence]
        path.append(m.get_oms(lp.oms_sequence[-1]).dst_node_id)
        slots = set().union(*(lit[hop] for hop in zip(path, path[1:])))
        own = grid.slot_of(lp.center_freq_hz)
        if len(slots) == 1:                    # GNPy needs a second channel
            slots.add(0 if own > 23 else 47)
        worse = min(direct.run(p, slots)[own][0] for p in (path, path[::-1]))
        assert m.get_qot_state(lp.id).gsnr_db == pytest.approx(worse, abs=SAME_DB), lp.id
