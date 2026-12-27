from __future__ import annotations

import json
import tempfile
from collections import namedtuple, OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from ..model.optical_network import OpticalNetworkModel
from .bands import AMP_BAND, SI_BAND, TRANSCEIVER_BAND

ROADM_TARGET_PCH_OUT_DB = -20.0
# Equipment-library default, which gnpy's Roadm equipment entry requires. Each ROADM's
# own add_drop_osnr_db overrides it; keep this equal to that field's default.
ROADM_ADD_DROP_OSNR = 33.0
# Transponder launch power (dBm) — the TX-OSNR noise-floor reference. Distinct
# from the design reference channel power (pch) and the ROADM target_pch_out.
TX_LAUNCH_POWER_DBM = 0.0
# Equipment SI block's tx_osnr (dB, at gnpy's 12.5 GHz reference bandwidth).
# Feeds gnpy's OWN path_request_run computation path only -- NOT this adapter's
# direct-element-propagation path, whose SI is built by translate.py's
# build_si_for_loading, carrying its own independent tx_osnr default (35 dB;
# _propagate_loading never overrides it). Named/exported (rather than left as
# a bare literal) so `gnpy_adapter/composition.py` -- which needs the ACTUAL
# per-carrier tx_osnr from a propagated SI's `si.tx_osnr`, not this value --
# can still surface this one for any caller that specifically wants the
# equipment-block figure (see composition.py's re-export docstring).
SI_TX_OSNR_DB = 40

# A single EDFA gain/power envelope shared by EVERY synthesized advanced_model
# amplifier. Per-amp state (NF via nf_fit_coeff, tilt) varies; the envelope does
# not. This assumes a homogeneous C-band EDFA line — adequate for the toy and
# reference topologies, whose amps all operate well inside 0..25 dB gain and below
# 23 dBm output. Not derived from the model's amps on purpose: per-amp
# gain_flatmax/p_max would move GSNR (propagation clamps effective_gain to
# p_max - pin_db), while no reference amp comes near the envelope. A topology
# whose amps exceed 0..25 dB / 23 dBm
# would need per-amp envelopes derived here instead.
_EDFA_GAIN_FLATMAX_DB = 25
_EDFA_GAIN_MIN_DB = 0
_EDFA_P_MAX_DBM = 23


def _physical_fingerprint(model: OpticalNetworkModel) -> tuple:
    """Order-independent hashable key over exactly the model state that feeds
    model_to_gnpy_equipment / model_to_gnpy_topology.

    EXCLUDES _qot_state, lightpaths, the IP layer, services, risk groups, and
    failed assets — none of those touch the synthesized GNPy network, and
    set_qot_state is called inside recompute_qot_under_loading's own loop, so
    including it would invalidate the cache mid-recompute.
    """
    fiber_types = tuple(sorted(
        (ft.type_variety, ft.loss_coef_db_per_km, ft.dispersion,
         ft.effective_area, ft.pmd_coef)
        for ft in model.list_fiber_types()))
    amps = tuple(sorted(
        (a.id, a.type_variety, a.gain_db, a.nf_db, a.tilt_db)
        for a in model._amplifiers.values()))
    roadms = tuple(sorted(
        (r.id, r.target_pch_out_db, r.add_drop_osnr_db) for r in model._roadms.values()))
    transceivers = tuple(sorted(
        (t.id, t.site) for t in model._transceivers.values()))
    fibers = tuple(sorted(
        (f.id, f.type_variety, f.length_km, f.extra_loss_db, f.a_end, f.z_end)
        for f in model._fibers.values()))
    oms = tuple(sorted(
        (o.id, o.src_node_id, o.dst_node_id, tuple(o.elements))
        for o in model.list_oms()))
    return (fiber_types, amps, roadms, transceivers, fibers, oms)


# Cache of the synthesized GNPy network, keyed by the model's PHYSICAL
# FINGERPRINT (a hashable tuple), not by object identity. validate_plan, commit_plan and
# branch exploration all clone the model before mutating, and a plan that only touches
# lightpaths, services or QoT leaves the clone's fingerprint equal to its parent's, so
# the clone reuses the network already built. Building it is the dominant cost of a real
# GNPy call. Bounded LRU (not weak-keyed), since a fingerprint, unlike a model object,
# isn't reclaimed when a dropped clone goes out of scope. Not guarded for concurrent
# access; the server is single-threaded.
_CacheEntry = namedtuple("_CacheEntry", "equipment network design_gains")


class NetworkCache:
    """The last *maxsize* networks that GNPy built, by physical fingerprint."""

    def __init__(self, maxsize: int) -> None:
        self._entries: "OrderedDict[tuple, _CacheEntry]" = OrderedDict()
        self._maxsize = maxsize

    def get(self, fingerprint: tuple) -> Optional[_CacheEntry]:
        entry = self._entries.get(fingerprint)
        if entry is not None:
            self._entries.move_to_end(fingerprint)   # LRU
        return entry

    def put(self, fingerprint: tuple, entry: _CacheEntry) -> None:
        self._entries[fingerprint] = entry
        self._entries.move_to_end(fingerprint)
        while len(self._entries) > self._maxsize:
            self._entries.popitem(last=False)

    def clear(self) -> None:
        self._entries.clear()


_NETWORK_CACHE = NetworkCache(maxsize=32)       # the shared one
_cache_in_use: "ContextVar[NetworkCache]" = ContextVar(
    "gnpy_network_cache", default=_NETWORK_CACHE)


@contextmanager
def use_network_cache(cache: NetworkCache) -> Iterator[None]:
    """Inside this block ``build_gnpy_network`` looks in *cache* and stores in it, and does
    not touch the shared one. For a network whose content must stay hidden: whoever finds a
    network already built learns that somebody has computed exactly the same fibres."""
    token = _cache_in_use.set(cache)
    try:
        yield
    finally:
        _cache_in_use.reset(token)


def clear_network_cache() -> None:
    """Reset the shared GNPy-network cache. Two unrelated callers whose models have
    the same physical layer share a cache entry, so a test that must see a fresh
    synthesis (counting temp dirs or synthesis calls) calls this first. Production code
    never needs it for correctness."""
    _NETWORK_CACHE.clear()


def _snapshot_design_gains(network) -> Dict[str, float]:
    """Capture each EDFA's design-time effective_gain (set by design_network)."""
    from gnpy.core.elements import Edfa
    return {n.uid: n.effective_gain
            for n in network.nodes if isinstance(n, Edfa)}


def _restore_design_gains(network, gains: Dict[str, float]) -> None:
    """Reset each EDFA's effective_gain to its design value.

    Propagation ratchets effective_gain DOWN in place
    (``self.effective_gain = min(self.effective_gain, p_max - pin_db)`` in
    ``Edfa.interpol_params``); this restore undoes the ratchet so a reused
    network propagates as if freshly designed. Verified GSNR-identical (|Δ|=0.0 dB)
    on GNPy 2.14.0.
    """
    from gnpy.core.elements import Edfa
    for n in network.nodes:
        if isinstance(n, Edfa) and n.uid in gains:
            n.effective_gain = gains[n.uid]


def nf_type_variety(nf_db: float) -> str:
    """Stable name for the advanced-model Edfa type_variety carrying flat NF=nf_db."""
    return f"adv_nf_{nf_db:g}"


def _adv_config_path(nf: float, tmpdir: Path) -> str:
    """Write an advanced_model NF config file and return its path string."""
    from gnpy.core.parameters import DEFAULT_EDFA_CONFIG

    cfg = {
        # A flat (degree-0) polynomial: NF is constant across gain, a simplification
        # versus a real EDFA, whose NF depends on gain. nf_fit_coeff must exist for
        # inject_degradation's NF delta to take effect (CLAUDE.md, advanced amplifier
        # model).
        "nf_fit_coeff": [0.0, 0.0, 0.0, float(nf)],
        # The amp NF-fit band is one guard band wider than the SI channel
        # band on each edge (see bands.py). Derived, not a bare literal.
        "f_min": AMP_BAND.f_min_hz,
        "f_max": AMP_BAND.f_max_hz,
        "nf_ripple": [0.0],
        # How a tilt spreads over the band: GNPy's own default curve. It divides by the
        # slope of this curve, so a flat one gives nonsense for a tilted amplifier.
        "dgt": list(DEFAULT_EDFA_CONFIG["dgt"]),
        "gain_ripple": [0.0],
    }
    p = tmpdir / f"adv_nf_{nf:g}.json"
    p.write_text(json.dumps(cfg))
    return str(p)


def model_to_gnpy_equipment(model: OpticalNetworkModel,
                             _tmpdir: "Path | None" = None) -> Dict[str, Any]:
    """Build the GNPy equipment dict with one advanced_model Edfa per distinct NF.

    ``advanced_config_from_json`` is set to a file-path string (gnpy 2.14.0 reads
    it as a path, not an inline dict).  A temporary directory is created once per
    call; pass ``_tmpdir`` to control the location (tests may do this).
    """
    if _tmpdir is None:
        _tmpdir = Path(tempfile.mkdtemp())
    nfs = sorted({amp.nf_db for amp in model._amplifiers.values()})
    edfa = [
        {
            "type_variety": nf_type_variety(nf),
            "type_def": "advanced_model",
            # One shared envelope for all amps (see the constants above).
            "gain_flatmax": _EDFA_GAIN_FLATMAX_DB,
            "gain_min": _EDFA_GAIN_MIN_DB,
            "p_max": _EDFA_P_MAX_DBM,
            "advanced_config_from_json": _adv_config_path(nf, _tmpdir),
            "out_voa_auto": False,
            "allowed_for_design": True,
        }
        for nf in nfs
    ]
    # One equipment Fiber entry per registered FiberType, carrying the model's
    # dispersion/effective_area/pmd: network_from_json raises KeyError on a variety
    # without an entry, and a custom-parameter SSMF would silently run on library
    # defaults. Fall back to SSMF when the model registered no fiber types at all
    # (bare hand-built test models).
    fiber_types = list(model.list_fiber_types())
    if not fiber_types:
        from ..model.assets import FiberType
        fiber_types = [FiberType(type_variety="SSMF", loss_coef_db_per_km=0.2)]
    fiber_eqpt = [
        {"type_variety": ft.type_variety, "dispersion": ft.dispersion,
         "effective_area": ft.effective_area, "pmd_coef": ft.pmd_coef}
        for ft in fiber_types
    ]
    return {
        "Edfa": edfa,
        "Fiber": fiber_eqpt,
        "Span": [{"power_mode": True, "delta_power_range_db": [0, 0, 0.5],
                  "max_fiber_lineic_loss_for_raman": 0.25, "target_extended_gain": 2.5,
                  "max_length": 150, "length_units": "km", "max_loss": 28,
                  "padding": 10, "EOL": 0, "con_in": 0, "con_out": 0}],
        "Roadm": [{"target_pch_out_db": ROADM_TARGET_PCH_OUT_DB,
                   "add_drop_osnr": ROADM_ADD_DROP_OSNR, "pmd": 0, "pdl": 0,
                   "restrictions": {"preamp_variety_list": [], "booster_variety_list": []}}],
        "SI": [{"f_min": SI_BAND.f_min_hz, "baud_rate": 87.5e9,
                "f_max": SI_BAND.f_max_hz,
                "spacing": 100e9, "power_dbm": 0, "power_range_db": [0, 0, 1],
                "roll_off": 0.15, "tx_osnr": SI_TX_OSNR_DB, "sys_margins": 2}],
        "Transceiver": [{"type_variety": "vendor-A",
                         "frequency": {"min": TRANSCEIVER_BAND.f_min_hz,
                                       "max": TRANSCEIVER_BAND.f_max_hz},
                         "mode": []}],
    }


def model_to_gnpy_topology(model: OpticalNetworkModel) -> Dict[str, Any]:
    """Build the GNPy {elements, connections} dict from the model."""
    elements: List[Dict[str, Any]] = []
    for r in model._roadms.values():
        # Per-instance values, so that a ROADM with a non-default per-channel output
        # power or add/drop OSNR is not silently overridden by the global equipment
        # Roadm entry.
        elements.append({"uid": r.id, "type": "Roadm",
                         "params": {"target_pch_out_db": r.target_pch_out_db,
                                    "add_drop_osnr": r.add_drop_osnr_db}})
    for t in model._transceivers.values():
        elements.append({"uid": t.id, "type": "Transceiver"})
    for a in model._amplifiers.values():
        elements.append({"uid": a.id, "type": "Edfa",
                         "type_variety": nf_type_variety(a.nf_db),
                         "operational": {"gain_target": a.gain_db,
                                         "tilt_target": a.tilt_db}})
    for f in model._fibers.values():
        loss = model.get_fiber_type(f.type_variety).loss_coef_db_per_km
        elements.append({"uid": f.id, "type": "Fiber", "type_variety": f.type_variety,
                         "params": {"length": f.length_km, "length_units": "km",
                                    "loss_coef": loss, "att_in": f.extra_loss_db,
                                    "con_in": 0, "con_out": 0}})

    connections: List[Dict[str, str]] = []
    seen: set = set()

    def connect(a: str, b: str) -> None:
        if (a, b) not in seen:
            seen.add((a, b))
            connections.append({"from_node": a, "to_node": b})

    def _resolve_endpoint(node_id: str) -> str:
        """Return the GNPy UID for an OMS endpoint (src or dst).

        An endpoint must be either a ``roadm_<node_id>`` ROADM or an
        explicitly registered transceiver. Anything else — a mistyped ROADM
        site — is a modelling error and raises, rather than being
        silently demoted to a penalty-free synthetic Transceiver that would drop
        the site's add/drop OSNR. A transceiver hanging off the line with no
        ROADM is not a real optical terminal.
        """
        roadm_uid = f"roadm_{node_id}"
        if roadm_uid in model._roadms:
            return roadm_uid
        if node_id in model._transceivers:
            return node_id
        raise ValueError(
            f"OMS endpoint {node_id!r} resolves to neither a registered ROADM "
            f"({roadm_uid!r}) nor a registered transceiver; register one or fix "
            f"the OMS endpoint id"
        )

    for t in model._transceivers.values():
        connect(t.id, f"roadm_{t.site}")
        connect(f"roadm_{t.site}", t.id)

    for oms in model.list_oms():
        chain = list(oms.elements)
        for a, b in zip(chain, chain[1:]):
            connect(a, b)

        # Wire src → first element (so the first ROADM/element has a predecessor).
        # Skip when src resolves to the same UID as chain[0] (importer models embed
        # the ROADM as the first OMS element, so the src IS chain[0]).
        src_uid = _resolve_endpoint(oms.src_node_id)
        if src_uid != chain[0]:
            connect(src_uid, chain[0])

        # Wire last element → dst.
        dst_uid = _resolve_endpoint(oms.dst_node_id)
        connect(chain[-1], dst_uid)

    return {"elements": elements, "connections": connections}


def build_gnpy_network(model: OpticalNetworkModel):
    """Return (equipment, network) built from the model, ready to propagate.

    Cached by the model's physical fingerprint (fiber/amp/ROADM/transceiver/OMS
    content — NOT lightpaths, services, or QoT): any model whose physical layer
    fingerprints identically reuses the same built objects, whether it's the
    same object called repeatedly (a bulk recompute over K lightpaths synthesizes
    the network exactly once) or a DIFFERENT model that only diverges in
    lightpaths/services/QoT -- e.g. `validate_plan`/`commit_plan`'s clone-then-
    mutate-lightpaths pattern, which never touches the physical layer for the
    common single-op case. Reuse resets every EDFA to its design-time operating
    point first (undoing the propagation effective_gain ratchet). Any physical
    mutation changes the fingerprint and triggers a fresh build. Single-threaded;
    not guarded for concurrent access.

    The equipment config files (adv_nf_*.json, eqpt.json) are consumed at
    load_equipment time and never reopened, so the temp directory is deleted
    immediately after equipment construction.
    """
    import shutil
    from gnpy.tools.json_io import network_from_json

    fingerprint = _physical_fingerprint(model)
    cache = _cache_in_use.get()
    entry = cache.get(fingerprint)
    if entry is not None:
        _restore_design_gains(entry.network, entry.design_gains)
        return entry.equipment, entry.network

    tmpdir = Path(tempfile.mkdtemp())
    try:
        equipment = _equipment_from_dict(model_to_gnpy_equipment(model, _tmpdir=tmpdir))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    network = network_from_json(model_to_gnpy_topology(model), equipment)
    gnpy_design_network(network, equipment)

    entry = _CacheEntry(equipment=equipment, network=network,
                        design_gains=_snapshot_design_gains(network))
    cache.put(fingerprint, entry)
    return equipment, network


def gnpy_design_network(network, equipment) -> None:
    """Call gnpy design_network with a reference channel derived from equipment SI.

    gnpy 2.14+ replaced build_network(pref_ch_db, pref_total_db) with
    design_network(reference_channel, ...) where reference_channel is a
    PathRequest built from the equipment's SI parameters.
    """
    from gnpy.core.network import design_network
    from gnpy.core.utils import automatic_nch, dbm2watt
    from gnpy.topology.request import PathRequest

    si = equipment['SI']['default']
    nb_ch = automatic_nch(si.f_min, si.f_max, si.spacing)
    # power = design reference channel power (pch); tx_power = transponder launch
    # power that feeds the TX-OSNR noise floor. Kept distinct even though
    # both default to 0 dBm, so the design ref and per-direction propagation agree.
    ref_ch = PathRequest(
        request_id='reference', power=dbm2watt(si.power_dbm),
        tx_power=dbm2watt(TX_LAUNCH_POWER_DBM),
        nb_channel=nb_ch, spacing=si.spacing,
        f_min=si.f_min, f_max=si.f_max,
    )
    design_network(ref_ch, network, equipment)


def _equipment_from_dict(eqpt_dict: Dict[str, Any]):
    """Turn the equipment dict into gnpy Equipment objects.

    gnpy 2.14+ expects ``extra_configs`` passed explicitly to ``load_equipment``;
    the keys must match the ``advanced_config_from_json`` field values verbatim
    (full absolute path strings).  Build that dict by reading each config file
    and keying it by its absolute path string before calling load_equipment.
    """
    from gnpy.tools.json_io import load_equipment

    # Build extra_configs: full-path-string → parsed JSON dict for every
    # advanced_model NF config referenced in the equipment dict.
    extra_configs: Dict[str, Any] = {}
    parent: "Path | None" = None
    for entry in eqpt_dict.get("Edfa", []):
        cfg_path = entry.get("advanced_config_from_json")
        if isinstance(cfg_path, str):
            p = Path(cfg_path)
            if parent is None:
                parent = p.parent
            extra_configs[cfg_path] = json.loads(p.read_text())
    if parent is None:
        parent = Path(tempfile.mkdtemp())

    eqpt_file = parent / "eqpt.json"
    eqpt_file.write_text(json.dumps(eqpt_dict))
    return load_equipment(eqpt_file, extra_configs)
