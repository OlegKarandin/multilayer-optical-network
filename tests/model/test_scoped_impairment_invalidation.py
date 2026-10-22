"""apply_nf_delta / apply_loss_delta invalidate only the lightpaths whose QoT
can depend on the changed asset, and inject_degradation re-propagates only
those -- with results identical to a full recompute.

A lightpath's QoT (adapter.gated_qot) is the worse of a FORWARD propagation over
its own OMS chain and a BACKWARD propagation over the paired reverse chain, each
with an interferer comb taken from its own OMS occupancy. So an amp or fiber can
only move the QoT of a lightpath with a leg on that asset's span, in EITHER
direction. Every other lightpath gets identical inputs, hence identical output.
"""
import pytest

from multilayer_optical_network.gnpy_adapter import adapter as adapter_module
from multilayer_optical_network.gnpy_adapter.adapter import recompute_qot_under_loading
from multilayer_optical_network.model.assets import Lightpath
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.model.whatif import inject_degradation, loading_from_model
from multilayer_optical_network.testing import MODE, ROUTE1, ROUTE2, _diamond_model

LEG_AM = ("oms_A_M",)


def _model():
    """lp1 A-M-Z, lp2 A-N-Z (node-disjoint from lp1), lp3 A-M (shares lp1's first leg)."""
    m = _diamond_model()
    for lp_id, seq, f in (("lp1", ROUTE1, 193.4e12), ("lp2", ROUTE2, 193.7e12),
                          ("lp3", LEG_AM, 194.0e12)):
        m.add_lightpath(Lightpath(id=lp_id, oms_sequence=seq, mode_id=MODE, center_freq_hz=f))
    store = QoTResultStore()
    recompute_qot_under_loading(model=m, store=store, loading=loading_from_model(m))
    return m, store


def _first(m, oms_id, kind):
    pool = m._amplifiers if kind == "amp" else m._fibers
    return next(e for e in m.get_oms(oms_id).elements if e in pool)


# (OMS the asset sits on, asset kind, lightpaths that must be re-propagated)
CASES = [
    ("oms_A_M", "amp", {"lp1", "lp3"}),     # forward chain of lp1/lp3's first leg
    ("oms_M_A", "amp", {"lp1", "lp3"}),     # REVERSE chain: reached by the backward pass only
    ("oms_N_Z", "fiber", {"lp2"}),
    ("oms_Z_M", "fiber", {"lp1"}),          # reverse of lp1's second leg; lp3 never goes there
]


def _kw(kind):
    return {"nf_delta": 3.0} if kind == "amp" else {"loss_delta": 2.0}


@pytest.mark.parametrize("oms_id, kind, affected", CASES)
def test_scoped_inject_matches_a_full_recompute(oms_id, kind, affected):
    scoped, store = _model()
    full = scoped.clone()
    asset = _first(scoped, oms_id, kind)

    report = inject_degradation(scoped, store=store, asset_id=asset, **_kw(kind))

    if kind == "amp":
        full.apply_nf_delta(asset, 3.0)
    else:
        full.apply_loss_delta(asset, 2.0)
    full._qot_state.clear()
    recompute_qot_under_loading(model=full, store=QoTResultStore(),
                                loading=loading_from_model(full))

    for lp in ("lp1", "lp2", "lp3"):
        assert scoped.get_qot_state(lp) == full.get_qot_state(lp), lp
    moved = {r.lightpath_id for r in report.rows if r.margin_after != r.margin_before}
    assert moved == affected


@pytest.mark.parametrize("oms_id, kind, affected", CASES)
def test_inject_propagates_only_the_affected_lightpaths(monkeypatch, oms_id, kind, affected):
    m, store = _model()
    by_seq = {lp.oms_sequence: lp.id for lp in m.list_lightpaths()}
    calls = []
    real = adapter_module.gated_qot

    def spy(**kwargs):
        calls.append(by_seq[kwargs["oms_sequence"]])
        return real(**kwargs)
    monkeypatch.setattr(adapter_module, "gated_qot", spy)

    inject_degradation(m, store=store, asset_id=_first(m, oms_id, kind), **_kw(kind))
    assert sorted(calls) == sorted(affected)


@pytest.mark.parametrize("oms_id, kind, affected", CASES)
def test_the_mutators_drop_only_the_affected_qot(oms_id, kind, affected):
    m, _ = _model()
    before = {lp: m.get_qot_state(lp) for lp in ("lp1", "lp2", "lp3")}
    asset = _first(m, oms_id, kind)
    if kind == "amp":
        m.apply_nf_delta(asset, 3.0)
    else:
        m.apply_loss_delta(asset, 2.0)
    for lp in ("lp1", "lp2", "lp3"):
        if lp in affected:
            with pytest.raises(LookupError):
                m.get_qot_state(lp)
        else:
            assert m.get_qot_state(lp) is before[lp]
