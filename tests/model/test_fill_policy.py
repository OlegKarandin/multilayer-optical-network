"""FillPolicy: the acceptance-probe reference-loading policy.

ACTUAL probes against the channels lit at probe time — order-dependent,
optimistic. FULL (default) probes against a fully-loaded comb so the delivered
mode is chosen to stay feasible as the network fills: order-independent and
margin-stable. FULL is acceptance-time only; the operating recompute uses the
channels really lit.
"""
import pytest

from multilayer_optical_network.model.assets import FiberType, Fiber, Amplifier, OMS, ROADM, TransceiverMode
from multilayer_optical_network.model.ip_assets import Router
from multilayer_optical_network.model.modes import ModeRegistry
from multilayer_optical_network.model.network import NetworkModel
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.solvers import SolverStatus
from multilayer_optical_network.model.spectrum import SpectrumGrid, FillPolicy
from multilayer_optical_network.model.allocation import (
    _build_loading, solve_rsa, solve_allocation,
)


# --------------------------------------------------------------- _build_loading unit

def test_build_loading_actual_includes_only_occupied_neighbors():
    """ACTUAL: probe + exactly the slots already lit on the path's OMS."""
    grid = SpectrumGrid.default()
    state = {"oms1": (1 << 5) | (1 << 7)}          # slots 5 and 7 lit
    ls = _build_loading(grid, state, ("oms1",), probe_slot=10, ref_mode_id="ref",
                        fill_policy=FillPolicy.ACTUAL)
    slots = sorted(grid.slot_of(c.center_freq_hz) for c in ls.channels)
    assert slots == [5, 7, 10]                     # probe + 2 occupied neighbors


def test_build_loading_full_fills_all_non_probe_slots():
    """FULL: probe + every other grid slot, regardless of occupancy."""
    grid = SpectrumGrid.default()
    state = {"oms1": (1 << 5)}                      # occupancy is ignored under FULL
    ls = _build_loading(grid, state, ("oms1",), probe_slot=10, ref_mode_id="ref",
                        fill_policy=FillPolicy.FULL)
    slots = sorted(grid.slot_of(c.center_freq_hz) for c in ls.channels)
    assert slots == list(range(grid.num_slots))    # every slot, probe included
    assert ls.channels[0].center_freq_hz == grid.freq(10)  # probe still first


# --------------------------------------------------------------- behavior via solvers

class ChannelCountQot:
    """GSNR falls as the interferer count rises: 20 dB with one carrier, minus
    0.2 dB per extra channel. Lets FULL (dense comb) select a lower mode than
    ACTUAL (sparse comb) on the very same route."""
    def __call__(self, *, oms_sequence, direction, mode_id, loading):
        n = len(loading.channels)
        return QoTState(gsnr_db=20.0 - 0.2 * (n - 1), osnr_db=30.0, margin_db=0.0)


def _modes() -> ModeRegistry:
    # 400G needs 15 dB, 100G needs 5 dB.
    return ModeRegistry([
        TransceiverMode(id="100G", bitrate_gbps=100.0, required_gsnr_db=5.0,
                        symbol_rate_baud=87.5e9, channel_spacing_hz=100e9),
        TransceiverMode(id="400G", bitrate_gbps=400.0, required_gsnr_db=15.0,
                        symbol_rate_baud=87.5e9, channel_spacing_hz=100e9),
    ])


def _one_route() -> NetworkModel:
    n = NetworkModel(modes=_modes())
    n.register_fiber_type(FiberType("SSMF", 0.2))
    for a in ("a1", "a2"):
        n.add_amplifier(Amplifier(id=a, type_variety="advanced_toy", gain_db=20.0, nf_db=5.5))
    n.add_fiber(Fiber("f1", "a1", "a2", 80.0, "SSMF"))
    for node in ("A", "Z"):
        n.add_roadm(ROADM(id=f"roadm_{node}"))
    n.add_oms(OMS("oms1", "A", "Z", ("roadm_A", "a1", "f1", "a2")))
    n.add_router(Router(id="r_A", site="A"))
    n.add_router(Router(id="r_Z", site="Z"))
    return n


def test_solve_rsa_full_downshifts_relative_to_actual():
    """Same greenfield route: ACTUAL sees one carrier (400G feasible); FULL sees
    the full comb (only 100G feasible) — the margin-stability behavior."""
    qot = ChannelCountQot()
    demand = [{"id": "d1", "src": "A", "dst": "Z"}]

    actual = solve_rsa(_one_route(), qot, demand,
                      fill_policy=FillPolicy.ACTUAL)          # pinned: ACTUAL-specific
    full = solve_rsa(_one_route(), qot, demand, fill_policy=FillPolicy.FULL)

    assert actual.placements[0].working.mode_id == "400G"
    assert full.placements[0].working.mode_id == "100G"


def test_solve_rsa_defaults_to_full_downshift():
    """solve_rsa without a fill_policy behaves as FULL: the dense comb forces the
    margin-stable lower mode, matching an explicit FULL."""
    qot = ChannelCountQot()
    demand = [{"id": "d1", "src": "A", "dst": "Z"}]
    default = solve_rsa(_one_route(), qot, demand)                       # no policy arg
    explicit_full = solve_rsa(_one_route(), qot, demand, fill_policy=FillPolicy.FULL)
    assert default.placements[0].working.mode_id == explicit_full.placements[0].working.mode_id
    assert default.placements[0].working.mode_id == "100G"


def test_solve_allocation_full_is_order_independent():
    """FULL's canonical loading makes the delivered mode independent of placement
    order: every demand probes against the same full comb."""
    qot = ChannelCountQot()
    ds = [{"id": "d1", "src": "A", "dst": "Z", "demand_gbps": 100.0},
          {"id": "d2", "src": "A", "dst": "Z", "demand_gbps": 100.0}]

    def modes_by_demand(weights):
        res = solve_allocation(_one_route(), qot, ds, spare_inventory={"A": 9, "Z": 9},
                               weights=weights, fill_policy=FillPolicy.FULL)
        assert res.status is SolverStatus.SOLUTION
        return {p.demand_id: r.mode_id for p in res.placements for r in p.new_lightpaths}

    order1 = modes_by_demand({"d1": 10.0, "d2": 1.0})
    order2 = modes_by_demand({"d1": 1.0, "d2": 10.0})
    assert order1 == order2                                     # order-independent
    assert set(order1.values()) == {"100G"}                    # FULL comb -> 100G


# ----------------------------------------------- co-located new runs (real adapter)
#
# Two new-lightpath runs of ONE placement can share a physical span at different
# wavelengths (the WLIN/WLOUT split + EXPRESS let a later run re-enter it). Neither is
# committed, so under FillPolicy.ACTUAL place_demands must add each run's channel to the
# other's probe. Without that, a run was rated ~0.03 dB too high on an 800 km/10-span
# shared OMS (measured with the real GNPy adapter).

from multilayer_optical_network.model.assets import Lightpath
from multilayer_optical_network.model.topology_import import model_from_abstract_graph
from multilayer_optical_network.model.multilayer_graph import build_layered_graph, place_demands
from multilayer_optical_network.model.allocation import make_adapter_evaluator, _best_feasible_mode
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.gnpy_adapter.loading import Channel, LoadingState

_S710_MODE = "400G@7.1dB"


def _s710_modes() -> ModeRegistry:
    return ModeRegistry([
        TransceiverMode(id=_S710_MODE, bitrate_gbps=400.0, required_gsnr_db=7.1,
                        symbol_rate_baud=87.5e9, channel_spacing_hz=100e9, roll_off=0.15),
    ])


def _shared_oms_mesh_model():
    """C -> M -> Z is the direct route; C -> M -> D -> C -> M -> Z is a
    detour that legitimately re-enters oms_C_M a second time (via EXPRESS at
    C, on a different wavelength) after grooming through D -- the mechanism
    that lets two new-lightpath runs in ONE placement share a physical OMS.
    oms_C_M is 800 km/10 spans (NLI-sensitive: ~0.03-0.08 dB per extra
    co-propagating channel, measured with the real adapter; a single
    80 km span showed next to none). J-K-L is disconnected from the rest.

    The two same-direction traversals of oms_C_M need TWO DIFFERENT wavelength layers:
    on one layer both would use the same (WLout,C,c)/(WLin,M,c) vertices, which a
    simple-path search can't revisit. A layer exists only for a free-slot signature that
    is not contained in another, so the grid must have NO fully-free slot, or that one
    signature would swallow the rest. Every slot
    here is lit on either span J-K or span K-L (never both, never neither, and
    never on C-M), producing exactly two pairwise-INCOMPARABLE
    signatures (all but J-K, all but K-L), both of which still contain
    oms_C_M free -- so the C->M hop is enumerable on either layer, and the two
    runs land on different ones. lp-bg-CM separately gives a
    non-empty ACTUAL occupancy on oms_C_M itself, needed so the GSNR
    comparison below isn't masked by the helper channel compute_qot adds to a
    single one."""
    graph = {
        "nodes": [{"id": x} for x in ("C", "M", "D", "Z", "J", "K", "L")],
        "edges": [
            {"src": "C", "dst": "M", "length_km": 800.0},
            {"src": "M", "dst": "D", "length_km": 80.0},
            {"src": "D", "dst": "C", "length_km": 80.0},
            {"src": "M", "dst": "Z", "length_km": 80.0},
            {"src": "J", "dst": "K", "length_km": 80.0},
            {"src": "K", "dst": "L", "length_km": 80.0},
        ],
    }
    n = model_from_abstract_graph(graph, modes=_s710_modes())
    grid = SpectrumGrid(anchor_hz=191.4e12, spacing_hz=100e9, num_slots=8)
    for slot in range(0, 4):
        n.add_lightpath(Lightpath(f"lp-junk-jk-{slot}", ("oms_J_K",), _S710_MODE, grid.freq(slot)))
        n.set_qot_state(f"lp-junk-jk-{slot}", QoTState(gsnr_db=15.0, osnr_db=30.0, margin_db=3.0))
    for slot in range(4, 8):
        n.add_lightpath(Lightpath(f"lp-junk-kl-{slot}", ("oms_K_L",), _S710_MODE, grid.freq(slot)))
        n.set_qot_state(f"lp-junk-kl-{slot}", QoTState(gsnr_db=15.0, osnr_db=30.0, margin_db=3.0))
    n.add_lightpath(Lightpath("lp-bg-CM", ("oms_C_M",), _S710_MODE, grid.freq(6)))
    n.set_qot_state("lp-bg-CM", QoTState(gsnr_db=15.0, osnr_db=30.0, margin_db=3.0))
    return n, grid


def _runs_using(placement, oms_id):
    return [r for r in placement.new_lightpaths if oms_id in r.oms_sequence]


def test_place_demands_finds_two_new_runs_sharing_an_oms():
    """First confirm that place_demands' own path search produces a
    placement with two DISTINCT new-lightpath runs both touching oms_C_M."""
    n, grid = _shared_oms_mesh_model()
    qot = make_adapter_evaluator(n, QoTResultStore())
    g = build_layered_graph(n, grid=grid)
    res = place_demands(n, g, qot, src="C", dst="Z", demand_gbps=100.0,
                        policy="new_only", k=20, grid=grid,
                        fill_policy=FillPolicy.ACTUAL)
    assert any(len(_runs_using(p, "oms_C_M")) == 2 for p in res), (
        "expected a placement with two new runs sharing oms_C_M")


def test_actual_colocated_runs_include_each_others_channel():
    """Each co-located run's loading must include its sibling's
    channel on the shared OMS before either is QoT'd under ACTUAL. Asserts
    the GSNR place_demands actually delivers matches a reference computed
    with both channels present in the loading from the start, and that this
    is not a vacuous check -- the value without the sibling ("alone") is measurably
    higher (optimistic)."""
    n, grid = _shared_oms_mesh_model()
    store = QoTResultStore()
    qot = make_adapter_evaluator(n, store)
    g = build_layered_graph(n, grid=grid)
    res = place_demands(n, g, qot, src="C", dst="Z", demand_gbps=100.0,
                        policy="new_only", k=20, grid=grid,
                        fill_policy=FillPolicy.ACTUAL)

    target = next((p for p in res if len(_runs_using(p, "oms_C_M")) == 2), None)
    assert target is not None, "expected a placement with two new runs sharing oms_C_M"
    run_a, run_b = _runs_using(target, "oms_C_M")

    ref_mode = n.modes.list()[0].id
    from multilayer_optical_network.model.spectrum import build_spectrum_state
    spectrum = build_spectrum_state(n, grid)
    # run_a against the committed spectrum alone, without its sibling: optimistic.
    loading_alone = _build_loading(grid, spectrum, run_a.oms_sequence, run_a.lam,
                                   ref_mode, FillPolicy.ACTUAL)
    # The correct comb: run_a's own loading plus run_b's channel on the shared
    # OMS, reflecting that both genuinely co-propagate on oms_C_M once this
    # placement is accepted as a whole.
    sibling_channel = Channel(grid.freq(run_b.lam), grid.spacing_hz, None, ref_mode)
    loading_correct = LoadingState(loading_alone.channels + (sibling_channel,))

    _, gsnr_alone, _ = _best_feasible_mode(n, qot, run_a.oms_sequence, loading_alone)
    _, gsnr_correct, _ = _best_feasible_mode(n, qot, run_a.oms_sequence, loading_correct)

    # place_demands delivers the correct (sibling-inclusive) GSNR.
    assert run_a.gsnr_db == pytest.approx(gsnr_correct, abs=1e-9)
    # Not vacuous: the "alone" value is measurably optimistic.
    assert gsnr_alone > gsnr_correct + 0.01
