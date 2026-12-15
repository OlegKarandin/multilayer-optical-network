"""Operating-state file: fingerprint, dump, load, and the composed loader."""
import json
from pathlib import Path

import pytest

from multilayer_optical_network.model.assets import Lightpath
from multilayer_optical_network.model.ip_assets import IPLink, Service
from multilayer_optical_network.model.ip_routing import simulate_ip_routing
from multilayer_optical_network.model.modes import default_modes
from multilayer_optical_network.model.objective import evaluate_objective
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.snapshots import diff_models
from multilayer_optical_network.model.topology_import import model_from_abstract_graph
from multilayer_optical_network.model.whatif import inject_failure
from multilayer_optical_network.state_file import (
    FORMAT_VERSION,
    StateFileError,
    dump_state,
    load_state,
    topology_fingerprint,
)
from multilayer_optical_network.testing import TOPOLOGY, _bare, _built


def _round_trip_model(*, design_margin_db: float = 0.0):
    """`_bare()`'s 3-node ring, with `design_margin_db` set the way Task A1
    threads it through the model constructor -- reused by the design-margin
    persistence tests below, which don't need lightpaths/services, only the
    attribute and a topology `_write_pair` can fingerprint against."""
    m = _bare()
    m.design_margin_db = design_margin_db
    return m


def _write_pair(tmp_path: Path, model, *, meta: dict | None = None):
    """Write a `(topology, state)` file pair for `model` against `TOPOLOGY`,
    the way `topo_and_state` below builds one inline for `_built()` -- lifted
    here so other tests can build a pair for a differently-configured model."""
    topo = tmp_path / "topo.json"
    topo.write_text(json.dumps(TOPOLOGY), encoding="utf-8")
    state = tmp_path / "state.json"
    doc = dump_state(model, fingerprint=topology_fingerprint(TOPOLOGY),
                     meta=meta or {})
    state.write_text(json.dumps(doc), encoding="utf-8")
    return topo, state


def test_fingerprint_is_stable_and_prefixed():
    fp = topology_fingerprint(TOPOLOGY)
    assert fp.startswith("sha256:")
    assert fp == topology_fingerprint(json.loads(json.dumps(TOPOLOGY)))


def test_fingerprint_ignores_key_order():
    reordered = {"srlgs": TOPOLOGY["srlgs"], "graph": TOPOLOGY["graph"]}
    assert topology_fingerprint(reordered) == topology_fingerprint(TOPOLOGY)


def test_fingerprint_ignores_keys_outside_graph_and_srlgs():
    extra = dict(TOPOLOGY, comment="hand-authored 2026-08-07")
    assert topology_fingerprint(extra) == topology_fingerprint(TOPOLOGY)


def test_fingerprint_changes_when_an_edge_changes():
    changed = json.loads(json.dumps(TOPOLOGY))
    changed["graph"]["edges"][0]["length_km"] = 81.0
    assert topology_fingerprint(changed) != topology_fingerprint(TOPOLOGY)


def test_fingerprint_changes_when_an_srlg_changes():
    changed = json.loads(json.dumps(TOPOLOGY))
    changed["srlgs"][0]["asset_ids"].append("roadm_c")
    assert topology_fingerprint(changed) != topology_fingerprint(TOPOLOGY)


def test_format_version_is_one():
    assert FORMAT_VERSION == 1


def _model():
    """Bare 3-node ring, then one lightpath + IP link + service laid on by hand.

    Hand-built rather than driven through build_operating_network: this task
    tests the SERIALIZER, so the fixture must pin exact ids and field values
    the assertions can name. Task 3 adds the realistic packer-built round-trip.
    """
    modes = default_modes()
    m = model_from_abstract_graph(TOPOLOGY["graph"], modes=modes)
    mode_id = m.modes.list()[0].id       # ModeRegistry.list(), not list_modes()
    m.add_lightpath(Lightpath(id="lp_1", oms_sequence=("oms_a_b",),
                              mode_id=mode_id, center_freq_hz=193.1e12))
    m.set_qot_state("lp_1", QoTState(gsnr_db=16.5, osnr_db=30.25, margin_db=1.7,
                                     limiting_element_id="amp_a_b_0"))
    m.add_ip_link(IPLink(id="ipl_1", a_router="router_a", z_router="router_b",
                         lightpath_id="lp_1"))
    m.add_service(Service(id="svc_1", src_router="router_a", dst_router="router_b",
                          demand_gbps=300.0, working_path=("ipl_1",)))
    return m


def test_dump_state_emits_the_four_build_registries():
    doc = dump_state(_model(), fingerprint="sha256:abc", meta={"seed": 0})

    assert doc["format_version"] == FORMAT_VERSION
    assert doc["meta"]["topology_fingerprint"] == "sha256:abc"
    assert doc["meta"]["seed"] == 0
    assert [lp["id"] for lp in doc["lightpaths"]] == ["lp_1"]
    assert doc["lightpaths"][0]["oms_sequence"] == ["oms_a_b"]
    assert doc["ip_links"][0]["lightpath_id"] == "lp_1"
    assert doc["services"][0]["working_path"] == ["ipl_1"]
    assert doc["services"][0]["protection_path"] == []


def test_dump_state_round_trips_every_qot_field():
    # limiting_element_id is the 4th QoTState field and the easy one to drop;
    # diff_models compares whole QoTState objects, so dropping it fails Task 3.
    q = dump_state(_model(), fingerprint="f", meta={})["lightpaths"][0]["qot"]
    assert q == {"gsnr_db": 16.5, "osnr_db": 30.25, "margin_db": 1.7,
                 "limiting_element_id": "amp_a_b_0"}


def test_dump_state_tolerates_a_lightpath_with_no_recorded_qot():
    m = _model()
    mode_id = m.modes.list()[0].id       # ModeRegistry.list(), not list_modes()
    m.add_lightpath(Lightpath(id="lp_2", oms_sequence=("oms_b_c",),
                              mode_id=mode_id, center_freq_hz=193.2e12))
    doc = dump_state(m, fingerprint="f", meta={})
    assert doc["lightpaths"][1]["qot"] is None


def test_dump_state_is_deterministic_for_the_same_model_and_meta():
    m = _model()
    meta = {"seed": 0, "built_at": "2026-08-07T20:00:00Z"}
    first = json.dumps(dump_state(m, fingerprint="f", meta=meta))
    second = json.dumps(dump_state(m, fingerprint="f", meta=meta))
    assert first == second


def test_dump_state_sorts_collections_but_not_paths():
    m = _model()
    mode_id = m.modes.list()[0].id       # ModeRegistry.list(), not list_modes()
    # Insert a lightpath whose id sorts BEFORE the existing one.
    m.add_lightpath(Lightpath(id="lp_0", oms_sequence=("oms_b_c", "oms_c_a"),
                              mode_id=mode_id, center_freq_hz=193.2e12))
    doc = dump_state(m, fingerprint="f", meta={})
    assert [lp["id"] for lp in doc["lightpaths"]] == ["lp_0", "lp_1"]
    # ...but the OMS sequence keeps its physical order, unsorted.
    assert doc["lightpaths"][0]["oms_sequence"] == ["oms_b_c", "oms_c_a"]


def _reload(built):
    doc = dump_state(built, fingerprint="f", meta={})
    fresh = _bare()
    load_state(fresh, doc)
    return fresh


def test_round_trip_is_identical_across_every_registry():
    built = _built()
    delta = diff_models(built, _reload(built))
    empty = {"added": (), "removed": (), "modified": ()}
    assert delta == {name: empty for name in delta}, delta


def test_round_trip_preserves_ip_routing_and_objective():
    # Structural equality can still hide a derived-capacity change; assert the
    # two behavioral read paths agree too.
    built = _built()
    reloaded = _reload(built)
    assert simulate_ip_routing(reloaded) == simulate_ip_routing(built)
    assert evaluate_objective(reloaded) == evaluate_objective(built)


def test_load_state_rejects_an_unknown_format_version():
    doc = dump_state(_built(), fingerprint="f", meta={})
    doc["format_version"] = 99
    with pytest.raises(StateFileError) as exc:
        load_state(_bare(), doc)
    assert "99" in str(exc.value)


def test_load_state_rejects_a_lightpath_on_an_unknown_oms():
    doc = dump_state(_built(), fingerprint="f", meta={})
    doc["lightpaths"][0]["oms_sequence"] = ["oms_nope_nope"]
    with pytest.raises(StateFileError) as exc:
        load_state(_bare(), doc)
    assert "oms_nope_nope" in str(exc.value)


def test_load_state_rejects_a_service_on_an_unknown_ip_link():
    doc = dump_state(_built(), fingerprint="f", meta={})
    doc["services"][0]["working_path"] = ["ipl_nope"]
    with pytest.raises(StateFileError) as exc:
        load_state(_bare(), doc)
    assert "ipl_nope" in str(exc.value)


def test_load_state_rejects_a_malformed_record():
    doc = dump_state(_built(), fingerprint="f", meta={})
    del doc["lightpaths"][0]["mode_id"]
    with pytest.raises(StateFileError):
        load_state(_bare(), doc)


from multilayer_optical_network.state_file import load_model_from_state_file


@pytest.fixture
def topo_and_state(tmp_path: Path):
    return _write_pair(tmp_path, _built())


def test_load_model_from_state_file_restores_the_services(topo_and_state):
    topo, state = topo_and_state
    modes = default_modes()
    model = load_model_from_state_file(topo, state, modes=modes)
    assert model.list_services()
    assert model.list_ip_links()
    assert model.get_srlg("srlg_ab") is not None      # topology half still loads


def test_load_model_from_state_file_rejects_a_mismatched_topology(topo_and_state, tmp_path):
    _topo, state = topo_and_state
    other = tmp_path / "other.json"
    changed = json.loads(json.dumps(TOPOLOGY))
    changed["graph"]["edges"][0]["length_km"] = 999.0
    other.write_text(json.dumps(changed), encoding="utf-8")
    modes = default_modes()
    with pytest.raises(StateFileError) as exc:
        load_model_from_state_file(other, state, modes=modes)
    assert "sha256:" in str(exc.value)


def test_load_model_from_state_file_tolerates_utf8_bom(topo_and_state):
    topo, state = topo_and_state
    state.write_bytes(b"\xef\xbb\xbf" + state.read_bytes())
    modes = default_modes()
    assert load_model_from_state_file(topo, state, modes=modes).list_services()


def test_load_model_from_state_file_warns_on_gnpy_version_mismatch(
        topo_and_state, monkeypatch, capsys):
    topo, state = topo_and_state
    doc = json.loads(state.read_text(encoding="utf-8"))
    doc["meta"]["gnpy_version"] = "1.0.0"
    state.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(
        "multilayer_optical_network.state_file.running_gnpy_version", lambda: "2.0.0")
    modes = default_modes()
    load_model_from_state_file(topo, state, modes=modes)
    err = capsys.readouterr().err
    assert "1.0.0" in err and "2.0.0" in err


def test_load_model_from_state_file_does_not_warn_when_gnpy_version_matches(
        topo_and_state, monkeypatch, capsys):
    topo, state = topo_and_state
    doc = json.loads(state.read_text(encoding="utf-8"))
    doc["meta"]["gnpy_version"] = "2.0.0"
    state.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(
        "multilayer_optical_network.state_file.running_gnpy_version", lambda: "2.0.0")
    modes = default_modes()
    load_model_from_state_file(topo, state, modes=modes)
    assert capsys.readouterr().err == ""


def test_load_model_from_state_file_does_not_warn_without_a_stored_gnpy_version(
        topo_and_state, capsys):
    # Nothing in meta about gnpy_version at all (e.g. an older build) -- there
    # is nothing to compare, so no warning, not a crash.
    topo, state = topo_and_state
    modes = default_modes()
    load_model_from_state_file(topo, state, modes=modes)
    assert capsys.readouterr().err == ""


def test_dump_state_records_the_design_margin(tmp_path):
    """The per-lightpath margin_db stored in a state file is a USABLE margin measured
    against whatever design margin the build ran at. Loading it into a model built with
    a different margin would silently mix conventions, so the value travels in meta."""
    m = _round_trip_model(design_margin_db=0.75)
    doc = dump_state(m, fingerprint="sha256:deadbeef", meta={})
    assert doc["meta"]["design_margin_db"] == 0.75


def test_load_round_trips_the_design_margin(tmp_path):
    m = _round_trip_model(design_margin_db=0.75)
    topo, state = _write_pair(tmp_path, m)          # see below
    loaded = load_model_from_state_file(topo, state, modes=default_modes())
    assert loaded.design_margin_db == 0.75


def test_state_file_without_design_margin_loads_as_zero(tmp_path):
    """Backward compatibility: every file written before this change was built with no
    design margin at all, so an ABSENT key means 0.0 -- not the current default, which
    would retroactively reinterpret the margins already stored in those files."""
    m = _round_trip_model(design_margin_db=0.75)
    topo, state = _write_pair(tmp_path, m)
    doc = json.loads(state.read_text(encoding="utf-8"))
    doc["meta"].pop("design_margin_db")
    state.write_text(json.dumps(doc), encoding="utf-8")
    loaded = load_model_from_state_file(topo, state, modes=default_modes())
    assert loaded.design_margin_db == 0.0


def test_a_saved_failure_is_still_there_after_loading(tmp_path):
    built = _built()
    inject_failure(built, ("fiber_a_b_0",))
    topo, state = _write_pair(tmp_path, built)
    loaded = load_model_from_state_file(topo, state, modes=default_modes())
    assert loaded.failed_assets() == {"fiber_a_b_0"}
    assert loaded._qot_state == built._qot_state
    loaded.clear_failed()
    assert all(q.margin_db > float("-inf") for q in loaded._qot_state.values())


def test_a_state_file_without_failures_listed_has_none():
    doc = dump_state(_built(), fingerprint="f", meta={})
    del doc["failed_assets"]                     # files written before the field existed
    fresh = _bare()
    load_state(fresh, doc)
    assert fresh.failed_assets() == frozenset()


def test_load_state_rejects_a_failure_of_an_unknown_asset():
    doc = dump_state(_built(), fingerprint="f", meta={})
    doc["failed_assets"] = ["fiber_nope"]
    with pytest.raises(StateFileError, match="fiber_nope"):
        load_state(_bare(), doc)
