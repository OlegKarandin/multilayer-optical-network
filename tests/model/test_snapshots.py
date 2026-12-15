import time
import pytest
from multilayer_optical_network.model.assets import ROADM
from multilayer_optical_network.model.assets import (
    FiberType, Fiber, Amplifier, OMS, Lightpath, TransceiverMode, Transceiver,
)
from multilayer_optical_network.model.modes import ModeRegistry
from multilayer_optical_network.model.network import NetworkModel
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.snapshots import SnapshotStore


def _seed() -> NetworkModel:
    n = NetworkModel(modes=ModeRegistry([
        TransceiverMode(id="100G-QPSK", bitrate_gbps=100.0,
                        required_gsnr_db=12.0, symbol_rate_baud=32e9,
                        channel_spacing_hz=50e9),
    ]))
    n.register_fiber_type(FiberType(type_variety="SSMF", loss_coef_db_per_km=0.2))
    n.add_amplifier(Amplifier(id="amp1", type_variety="advanced_toy",
                              gain_db=20.0, nf_db=5.5))
    n.add_fiber(Fiber(id="f1", a_end="amp1", z_end="amp2",
                      length_km=80.0, type_variety="SSMF"))
    n.add_amplifier(Amplifier(id="amp2", type_variety="advanced_toy",
                              gain_db=20.0, nf_db=5.5))
    for node in ("A", "B"):
        n.add_roadm(ROADM(id=f"roadm_{node}"))
    n.add_oms(OMS(id="oms1", src_node_id="A", dst_node_id="B",
                  elements=("roadm_A", "amp1", "f1", "amp2")))
    n.add_lightpath(Lightpath(id="lp1", oms_sequence=("oms1",),
                              mode_id="100G-QPSK", center_freq_hz=193.4e12))
    return n


def test_snapshot_create_returns_id():
    store = SnapshotStore(initial=_seed())
    assert isinstance(store.create(), str)


def test_branch_is_isolated_from_parent():
    store = SnapshotStore(initial=_seed())
    parent = store.create()
    branch = store.branch(parent)
    # A branch's working copy is mutated through current(). Task 12 fix:
    # branch() clones AGAIN before storing (like create/restore/put already
    # do), so the branch's own stored point-in-time snapshot does NOT change
    # retroactively when current() is mutated afterward -- only current()
    # itself reflects the live mutation.
    store.current().add_amplifier(Amplifier(id="amp-new",
        type_variety="advanced_toy", gain_db=20.0, nf_db=5.5))
    with pytest.raises(KeyError):
        store.get(parent).get_amplifier("amp-new")
    assert store.current().get_amplifier("amp-new").id == "amp-new"
    with pytest.raises(KeyError):
        store.get(branch).get_amplifier("amp-new")


def test_qot_state_is_carried_into_clone():
    store = SnapshotStore(initial=_seed())
    store.current().set_qot_state("lp1",
        QoTState(gsnr_db=20.0, osnr_db=22.0, margin_db=2.5,
                 limiting_element_id="f1"))
    sid = store.create()
    cloned = store.get(sid).get_qot_state("lp1")
    assert cloned.margin_db == 2.5
    assert cloned.limiting_element_id == "f1"


def test_restore_replaces_current():
    store = SnapshotStore(initial=_seed())
    sid = store.create()
    store.current().add_amplifier(Amplifier(id="amp-extra",
        type_variety="advanced_toy", gain_db=20.0, nf_db=5.5))
    store.restore(sid)
    with pytest.raises(KeyError):
        store.current().get_amplifier("amp-extra")


def test_unknown_id_raises():
    store = SnapshotStore(initial=_seed())
    with pytest.raises(KeyError):
        store.get("nope")


# -- Task 6 diff tests (appended here) --------------------------------------

def test_diff_added_oms():
    store = SnapshotStore(initial=_seed())
    a = store.create()
    cur = store.current()
    for node in ("X", "Y"):
        cur.add_roadm(ROADM(id=f"roadm_{node}"))
    cur.add_oms(OMS(id="oms2", src_node_id="X", dst_node_id="Y",
                    elements=("roadm_X", "amp1", "f1", "amp2")))
    b = store.create()
    diff = store.diff(a, b)
    assert "oms2" in diff["oms"]["added"]


def test_diff_modified_qot_state():
    store = SnapshotStore(initial=_seed())
    store.current().set_qot_state("lp1",
        QoTState(gsnr_db=20.0, osnr_db=22.0, margin_db=2.5))
    a = store.create()
    store.current().set_qot_state("lp1",
        QoTState(gsnr_db=18.0, osnr_db=20.0, margin_db=0.5))
    b = store.create()
    diff = store.diff(a, b)
    assert "lp1" in diff["qot_state"]["modified"]


def test_diff_modified_lightpath_mode():
    store = SnapshotStore(initial=_seed())
    a = store.create()
    store.current().modes._by_id["50G-BPSK"] = TransceiverMode(
        id="50G-BPSK", bitrate_gbps=50.0, required_gsnr_db=8.0,
        symbol_rate_baud=32e9, channel_spacing_hz=50e9,
    )
    store.current().set_lightpath_mode("lp1", "50G-BPSK")
    b = store.create()
    diff = store.diff(a, b)
    assert "lp1" in diff["lightpaths"]["modified"]


# --- Phase 7 Task 1: clone() (already landed C3), diff_models, SnapshotStore.put ---
from multilayer_optical_network.model.snapshots import diff_models


def _empty_model():
    return NetworkModel(modes=ModeRegistry([TransceiverMode(
        id="400G@7.1dB", bitrate_gbps=400.0, required_gsnr_db=7.1,
        symbol_rate_baud=87.5e9, channel_spacing_hz=100e9)]))


def test_clone_is_independent():
    m = _empty_model()
    c = m.clone()
    c.define_risk_group("rg1", ("x",))
    assert "rg1" not in m._risk_groups       # parent untouched
    assert "rg1" in c._risk_groups


def test_diff_models_matches_store_diff():
    a = _empty_model()
    b = a.clone()
    b.define_risk_group("rg1", ("x",))
    d = diff_models(a, b)
    assert d["risk_groups"]["added"] == ("rg1",)


def test_diff_models_registry_set_matches_model_state():
    """Guard for finding #6: diff_models' 14 hand-written registry lines must
    track every dict/set state container NetworkModel actually carries, so a
    newly added registry can't silently drift out of diff/reconcile the way
    _roadms/_transceivers once did (commit 490e3f4 had to add them after they
    existed on the model but were missing from diff_models -- meaning a
    branch that changed a ROADM would have silently diffed as unchanged).
    Derives the expected set from the model's own __dict__ instead of
    hand-listing it a second time, so this test can't drift the same way."""
    model = _empty_model()
    actual_registries = {
        name.lstrip("_") for name, value in vars(model).items()
        if name.startswith("_") and isinstance(value, (dict, set))
    } - {"oms_by_ends"}       # an index derived from _oms, not state of its own
    diffed = diff_models(model, model)
    assert actual_registries == set(diffed)


def test_put_registers_external_model():
    base = _empty_model()
    store = SnapshotStore(base)
    other = base.clone()
    other.define_risk_group("rg9", ("y",))
    sid = store.put(other)
    assert store.get(sid) is not other          # stored a clone, not the live object
    assert "rg9" in store.get(sid)._risk_groups


def test_get_returns_the_same_frozen_object_on_repeat_calls():
    """#1 fix: get() must stop cloning on every call -- the object identity
    returned is stable across repeat get()s of the same id (it's the one
    frozen object stored at write time, not a fresh clone each time)."""
    store = SnapshotStore(initial=_seed())
    sid = store.create()
    first = store.get(sid)
    second = store.get(sid)
    assert first is second
    assert first._frozen is True


def test_create_is_put_of_current():
    """#3 fix: create() has no behavior of its own beyond put(current())."""
    store = SnapshotStore(initial=_seed())
    store.current().set_qot_state("lp1",
        QoTState(gsnr_db=20.0, osnr_db=22.0, margin_db=3.0))
    sid = store.create()
    assert store.get(sid).get_qot_state("lp1").margin_db == 3.0


def test_reap_returns_none():
    """#4 fix: every call site discards reap()'s return value; make the
    contract explicit instead of building a tuple nobody reads."""
    store = SnapshotStore(initial=_seed(), ttl_seconds=10.0)
    assert store.reap() is None


# --- Task 3: TTL reap wiring + ROADM/Transceiver diff keys -----------------

def test_create_reaps_expired_snapshots(monkeypatch):
    """SnapshotStore.reap() must be called lazily on create() so an expired
    entry is gone by the time a caller looks for it -- not just reachable by
    calling reap() directly (which already had its own passing unit test)."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    store = SnapshotStore(initial=_seed(), ttl_seconds=10.0)
    old = store.create()

    now[0] += 20.0  # advance past the TTL
    store.create()  # a later mutating call should trigger reap()

    with pytest.raises(KeyError):
        store.get(old)


def test_branch_reaps_expired_snapshots(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    store = SnapshotStore(initial=_seed(), ttl_seconds=10.0)
    old = store.create()

    now[0] += 5.0
    keep = store.create()   # still fresh when `old` expires below

    now[0] += 8.0            # `old` (age 13) now past TTL=10; `keep` (age 8) is not
    store.branch(keep)       # a later mutating call should trigger reap()

    with pytest.raises(KeyError):
        store.get(old)
    assert store.get(keep) is not None


def test_put_reaps_expired_snapshots(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    store = SnapshotStore(initial=_seed(), ttl_seconds=10.0)
    old = store.create()

    now[0] += 20.0
    store.put(_seed())

    with pytest.raises(KeyError):
        store.get(old)


def test_diff_models_reports_roadm_change():
    base = _seed()
    modified = base.clone()
    modified._roadms["roadm_A"] = ROADM(id="roadm_A", target_pch_out_db=-18.0)
    diff = diff_models(base, modified)
    assert "roadm_A" in diff["roadms"]["modified"]


def test_diff_models_reports_transceiver_add():
    base = _seed()
    modified = base.clone()
    modified.add_transceiver(Transceiver(id="tx1", site="A"))
    diff = diff_models(base, modified)
    assert "tx1" in diff["transceivers"]["added"]


def test_branch_clones_before_storing_so_restore_reaches_the_branch_point():
    """Regression for the audit's Important branch()-aliasing finding:
    branch() must clone before storing, like create()/restore()/put() already
    do, so snapshot_restore(branch_id) rolls back to the BRANCH POINT, not
    whatever current() has since been mutated into."""
    store = SnapshotStore(initial=_seed())
    store.current().set_qot_state("lp1",
        QoTState(gsnr_db=20.0, osnr_db=22.0, margin_db=1.0))
    parent = store.create()
    bid = store.branch(parent)

    # Mutate current() AFTER branching.
    store.current().set_qot_state("lp1",
        QoTState(gsnr_db=1.0, osnr_db=1.0, margin_db=-99.0))

    # The branch snapshot must still read the value AT the branch point.
    assert store.get(bid).get_qot_state("lp1").margin_db == 1.0

    store.restore(bid)
    assert store.current().get_qot_state("lp1").margin_db == 1.0
