"""`only_missing=True` makes recompute_qot_under_loading skip the GNPy call for any
lightpath that already has a stored QoTState, which keeps checking a single change cheap.
It relies on the model's mutators clearing exactly what went stale. Two properties matter
most: (1) it must not skip work that is needed, and (2) it must never skip the check for
failed assets, which has to run on every call.
"""
from multilayer_optical_network.gnpy_adapter import adapter as adapter_module
from multilayer_optical_network.model.assets import Lightpath
from multilayer_optical_network.model.qot_results import QoTResultStore
from multilayer_optical_network.gnpy_adapter.adapter import recompute_qot_under_loading
from multilayer_optical_network.model.whatif import loading_from_model
from tests.gnpy_adapter.test_per_path_comb import _diamond_model, ROUTE1, ROUTE2, MODE


def _two_disjoint_lightpaths():
    model = _diamond_model()
    model.add_lightpath(Lightpath(id="lp1", oms_sequence=ROUTE1,
                                  mode_id=MODE, center_freq_hz=193.4e12))
    model.add_lightpath(Lightpath(id="lp2", oms_sequence=ROUTE2,
                                  mode_id=MODE, center_freq_hz=193.7e12))
    store = QoTResultStore()
    recompute_qot_under_loading(model=model, store=store,
                                loading=loading_from_model(model))
    return model, store


def _count_gated_qot_calls(monkeypatch):
    calls = []
    real = adapter_module.gated_qot

    def spy(**kwargs):
        calls.append(kwargs["oms_sequence"])
        return real(**kwargs)
    monkeypatch.setattr(adapter_module, "gated_qot", spy)
    return calls


def test_only_missing_skips_lightpaths_with_a_stored_qot_state(monkeypatch):
    model, store = _two_disjoint_lightpaths()
    # Simulate what _invalidate_qot_sharing_oms does after a real mutation
    # touching only lp1's neighborhood: clear ONLY lp1's entry.
    model._qot_state.pop("lp1", None)
    lp2_state_before = model.get_qot_state("lp2")

    calls = _count_gated_qot_calls(monkeypatch)
    recompute_qot_under_loading(model=model, store=store,
                                loading=loading_from_model(model),
                                only_missing=True)

    assert calls == [ROUTE1], (
        f"expected exactly one real GNPy call, for lp1's route only; got {calls}")
    assert model.get_qot_state("lp1") is not None  # recomputed
    assert model.get_qot_state("lp2") == lp2_state_before  # untouched, not just unchanged


def test_only_missing_false_still_recomputes_everything(monkeypatch):
    """By default nothing is skipped, whatever is already stored."""
    model, store = _two_disjoint_lightpaths()
    calls = _count_gated_qot_calls(monkeypatch)
    recompute_qot_under_loading(model=model, store=store,
                                loading=loading_from_model(model))
    assert sorted(calls) == sorted([ROUTE1, ROUTE2])


def test_only_missing_still_reapplies_failed_sentinel_over_a_stale_entry():
    """mark_failed leaves the stored QoT as it is, so a lightpath that has just lost an
    asset still has its old feasible value. only_missing must not trust it."""
    model, store = _two_disjoint_lightpaths()
    feasible_lp1 = model.get_qot_state("lp1")
    assert feasible_lp1.margin_db > float("-inf")  # sanity: a real, finite value

    # lp1 crosses oms_A_M; fail one of its member fibers.
    fiber_id = next(iter(model.get_oms("oms_A_M").elements))
    model.mark_failed((fiber_id,))

    # lp1's entry is still the stale FEASIBLE value -- mark_failed
    # did not touch _qot_state. only_missing=True must still overwrite it.
    assert model.get_qot_state("lp1") == feasible_lp1

    recompute_qot_under_loading(model=model, store=store,
                                loading=loading_from_model(model),
                                only_missing=True)

    st = model.get_qot_state("lp1")
    assert st.margin_db == float("-inf"), (
        "only_missing must not suppress the failed-asset sentinel re-derivation "
        "for a lightpath whose stored QoT predates the new failure")
