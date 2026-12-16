"""GNPy run directly, for checking the adapter against it.

Takes the same description of a network as our importer does, writes GNPy's own equipment and
topology files for it, and lets GNPy design the network, propagate and report at the
receiver. Nothing here comes from the adapter; names and amplifier type differ on purpose.
"""
import json
import tempfile
from pathlib import Path

from gnpy.core.info import Carrier
from gnpy.tools.json_io import load_equipment, network_from_json
from gnpy.tools.worker_utils import designed_network
from gnpy.topology.request import propagate

BAUD_HZ, SPACING_HZ = 87.5e9, 100e9
TX_OSNR_DB = 35            # what the adapter assumes for every transmitter


def freq(slot):
    return 191.4e12 + slot * 100e9


class DirectGnpy:
    """*graph*: nodes and edges as for `model_from_abstract_graph`. The other arguments
    replace single values: amplifiers and fibres by (from, to, position on the line, or
    "booster"), ROADMs by site, fibre parameters by GNPy's names."""

    def __init__(self, graph, *, nf=None, tilt=None, gain=None, loss=None, target=None,
                 add_drop=None, fiber=None):
        self.nf, self.tilt, self.gain, self.loss = nf or {}, tilt or {}, gain or {}, loss or {}
        self.elements, self.connections, self.line = [], [], {}
        sites = [str(node["id"]) for node in graph["nodes"]]
        for s in sites:
            self.elements += [
                {"uid": f"terminal {s}", "type": "Transceiver"},
                {"uid": f"site {s}", "type": "Roadm", "params": {
                    "target_pch_out_db": (target or {}).get(s, -20),
                    "add_drop_osnr": (add_drop or {}).get(s, 33)}}]
            self.connections += [(f"terminal {s}", f"site {s}"), (f"site {s}", f"terminal {s}")]
        for edge in graph["edges"]:
            noise = edge.get("amplifier_nf_db") or [5.5] * len(edge["span_lengths_km"])
            ends = str(edge["src"]), str(edge["dst"])
            for a, b in (ends, ends[::-1]):
                self._line(a, b, edge["span_lengths_km"], noise)

        folder = Path(tempfile.mkdtemp())
        (folder / "eqpt.json").write_text(json.dumps(self._equipment(fiber or {})))
        self.equipment = load_equipment(folder / "eqpt.json")
        network = network_from_json({"elements": self.elements, "connections": [
            {"from_node": a, "to_node": b} for a, b in self.connections]}, self.equipment)
        self.network, self.request, _ = designed_network(
            self.equipment, network, source=f"terminal {sites[0]}",
            destination=f"terminal {sites[-1]}", no_insert_edfas=True)
        self.by_name = {n.uid: n for n in self.network.nodes}
        self.designed_gain = {n.uid: n.effective_gain for n in self.network.nodes
                              if hasattr(n, "effective_gain")}

    def _amplifier(self, a, b, i, gain, nf):
        name = f"amplifier {a}>{b} {i}"
        self.elements.append({
            "uid": name, "type": "Edfa", "type_variety": f"nf {self.nf.get((a, b, i), nf)}",
            "operational": {"gain_target": self.gain.get((a, b, i), gain),
                            "tilt_target": self.tilt.get((a, b, i), 0)}})
        return name

    def _line(self, a, b, spans_km, noise):
        chain = [self._amplifier(a, b, "booster", 20, 5.5)]
        for i, (km, nf) in enumerate(zip(spans_km, noise)):
            name = f"span {a}>{b} {i}"
            self.elements.append({
                "uid": name, "type": "Fiber", "type_variety": "line", "params": {
                    "length": km, "length_units": "km", "loss_coef": 0.2,
                    "att_in": self.loss.get((a, b, i), 0), "con_in": 0, "con_out": 0}})
            chain += [name, self._amplifier(a, b, i, 0.2 * km, nf)]
        self.line[a, b] = chain
        whole = [f"site {a}", *chain, f"site {b}"]
        self.connections += zip(whole, whole[1:])

    def _equipment(self, fiber):
        amplifiers = {e["type_variety"] for e in self.elements if e["type"] == "Edfa"}
        return {
            "Edfa": [{"type_variety": name, "type_def": "fixed_gain",
                      "nf0": float(name.split()[1]), "gain_flatmax": 25, "gain_min": 0,
                      "p_max": 23, "allowed_for_design": True,
                      # Wide enough for the outermost channels of the grid.
                      "f_min": 191.25e12, "f_max": 196.15e12} for name in sorted(amplifiers)],
            "Fiber": [{"type_variety": "line", "dispersion": 1.67e-05,
                       "effective_area": 83e-12, "pmd_coef": 1.265e-15, **fiber}],
            "Span": [{"power_mode": True, "delta_power_range_db": [0, 0, 0.5],
                      "max_fiber_lineic_loss_for_raman": 0.25, "target_extended_gain": 2.5,
                      "max_length": 150, "length_units": "km", "max_loss": 28, "padding": 10,
                      "EOL": 0, "con_in": 0, "con_out": 0}],
            "Roadm": [{"target_pch_out_db": -20, "add_drop_osnr": 33, "pmd": 0, "pdl": 0,
                       "restrictions": {"preamp_variety_list": [],
                                        "booster_variety_list": []}}],
            "SI": [{"f_min": 191.3e12, "f_max": 196.1e12, "baud_rate": BAUD_HZ,
                    "spacing": SPACING_HZ, "power_dbm": 0, "power_range_db": [0, 0, 1],
                    "roll_off": 0.15, "tx_osnr": TX_OSNR_DB, "sys_margins": 0}],
            "Transceiver": [{"type_variety": "any", "mode": [], "frequency": {
                "min": 191.35e12, "max": 196.1e12}}]}

    def run(self, path, slots, *, baud=None, power_dbm=None):
        """Send one channel per slot along the sites of *path*. Returns {slot: (GSNR, OSNR)}
        at the receiver, in dB in the channel's own bandwidth."""
        slots = sorted(slots)
        baud, power_dbm = baud or {}, power_dbm or {}
        route = [f"terminal {path[0]}", f"site {path[0]}"]
        for a, b in zip(path, path[1:]):
            route += [*self.line[a, b], f"site {b}"]
        route = [self.by_name[name] for name in (*route, f"terminal {path[-1]}")]
        for name, gain in self.designed_gain.items():      # a run may lower a gain for good
            self.by_name[name].effective_gain = gain
        self.request.initial_spectrum = {freq(s): Carrier(
            delta_pdb=0, baud_rate=baud.get(s, BAUD_HZ), slot_width=SPACING_HZ, roll_off=0.15,
            tx_osnr=TX_OSNR_DB, tx_power=1e-3 * 10 ** (power_dbm.get(s, 0) / 10), label="any")
            for s in slots}
        propagate(route, self.request, self.equipment)
        receiver = route[-1]
        assert len(receiver.snr) == len(slots), "GNPy dropped a channel"
        return {s: (float(receiver.snr[i]), float(receiver.osnr_ase[i]))
                for i, s in enumerate(slots)}
