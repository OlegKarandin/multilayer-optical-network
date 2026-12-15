"""Small importer-built networks for the routing tests: 80 km spans, one router per
site, two modes (100G needs 5 dB, 400G needs 15 dB), and a constant-GSNR evaluator."""
from multilayer_optical_network.model.assets import Lightpath, TransceiverMode
from multilayer_optical_network.model.ip_assets import IPLink, Service
from multilayer_optical_network.model.modes import ModeRegistry
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.spectrum import SpectrumGrid
from multilayer_optical_network.model.topology_import import model_from_abstract_graph

GRID = SpectrumGrid.default()
ONLY_100G = 6.0     # GSNR at which 100G is feasible and 400G is not
ALL_MODES = 16.0


class ConstQot:
    def __init__(self, gsnr_db=ALL_MODES):
        self.gsnr_db = gsnr_db

    def __call__(self, *, oms_sequence, direction, mode_id, loading):
        return QoTState(gsnr_db=self.gsnr_db, osnr_db=30.0, margin_db=0.0)


def network(*spans):
    """`network("AB", "BC")`: sites A, B, C and bidirectional spans A-B and B-C."""
    modes = ModeRegistry([
        TransceiverMode(id=mode_id, bitrate_gbps=rate, required_gsnr_db=required,
                        symbol_rate_baud=87.5e9, channel_spacing_hz=100e9)
        for mode_id, rate, required in (("100G", 100.0, 5.0), ("400G", 400.0, 15.0))])
    return model_from_abstract_graph(
        {"nodes": [{"id": n} for n in sorted(set("".join(spans)))],
         "edges": [{"src": a, "dst": b, "length_km": 80.0} for a, b in spans]},
        modes=modes)


def light(model, name, *oms, slot=0, mode="100G", gsnr_db=ALL_MODES):
    """Light lightpath `lp-<name>` over *oms* and bind IP link `ip-<name>` to it."""
    model.add_lightpath(Lightpath(id=f"lp-{name}", oms_sequence=oms, mode_id=mode,
                                  center_freq_hz=GRID.freq(slot)))
    required = model.modes.get(mode).required_gsnr_db
    model.set_qot_state(f"lp-{name}", QoTState(
        gsnr_db=gsnr_db, osnr_db=gsnr_db,
        margin_db=gsnr_db - required - model.design_margin_db))
    model.add_ip_link(IPLink(
        id=f"ip-{name}", a_router=f"router_{model.get_oms(oms[0]).src_node_id}",
        z_router=f"router_{model.get_oms(oms[-1]).dst_node_id}",
        lightpath_id=f"lp-{name}"))


def fill_span(model, oms, *, first_slot=0):
    """Occupy every wavelength of *oms* from *first_slot* with dark lightpaths."""
    for slot in range(first_slot, GRID.num_slots):
        light(model, f"fill-{oms}-{slot}", oms, slot=slot, gsnr_db=0.0)


def serve(model, sid, src, dst, *, gbps=100.0, working=(), protection=()):
    model.add_service(Service(id=sid, src_router=f"router_{src}",
                              dst_router=f"router_{dst}", demand_gbps=gbps,
                              working_path=working, protection_path=protection))


def new_routes(candidate):
    return [run.oms_sequence for run in candidate.new_lightpaths]
