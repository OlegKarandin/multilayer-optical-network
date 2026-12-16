"""Random sequences of operations on a small random network, for finding faults.

After every step the network is compared with answers worked out here from the raw records:
which services are dropped, the load of every link, every failure undone, every snapshot
untouched, the network saved and loaded, signal quality recomputed from nothing. A solver's
answer is applied to the network and must hold there. A failing sequence is cut down to the
few steps that matter.

`test_random_operations.py` runs a short version. A longer hunt, from the repository root:

    python -m tests.random_operations FIRST_SEED LAST_SEED STEPS [--slots 4] [--gnpy]
                                      [--mute NAME,NAME] [--stats]

with PYTHONPATH=src. `--slots` shrinks the wavelength grid so that fibres fill up; `--gnpy`
uses real signal quality with all caches instead of a fast formula, 10 times slower.

When a check fails, first ask whether the check is wrong: several were, while this was
written.
"""
import argparse
import collections
import itertools
import json
import math
import random
import traceback

from multilayer_optical_network import state_file
from multilayer_optical_network.gnpy_adapter import adapter
from multilayer_optical_network.model import self_check, self_check_ip, spectrum, views
from multilayer_optical_network.model.allocation import (
    make_adapter_evaluator, solve_allocation_model, solve_rsa)
from multilayer_optical_network.model.assets import Lightpath, SRLG, TransceiverMode
from multilayer_optical_network.model.commit import commit_plan, full_actuator, reconcile
from multilayer_optical_network.model.exposure import compute_exposure
from multilayer_optical_network.model.ip_assets import IPLink, Service
from multilayer_optical_network.model.ip_routing import (
    affected_services, simulate_ip_routing)
from multilayer_optical_network.model.modes import ModeRegistry
from multilayer_optical_network.model.objective import evaluate_objective
from multilayer_optical_network.model.plan import (
    Plan, PlanError, ProvisionLightpath, RerouteService, SetModulationFormat,
    TeardownLightpath, apply_op)
from multilayer_optical_network.model.qot import QoTState
from multilayer_optical_network.model.qot_results import (
    HarvestCache, IncrementCache, QoTCache, QoTResultStore)
from multilayer_optical_network.model.restoration import compute_restoration
from multilayer_optical_network.model.route_service import route_service
from multilayer_optical_network.model.snapshots import SnapshotStore, diff_models
from multilayer_optical_network.model.spectrum import SpectrumGrid
from multilayer_optical_network.model.topology_import import model_from_abstract_graph
from multilayer_optical_network.model.validate import ViolationType as V, validate_plan
from multilayer_optical_network.model.whatif import (
    inject_degradation, inject_failure, loading_from_model, margin_threshold_sweep,
    max_feasible_mode_view)

STATS = collections.Counter()
CACHES = {}          # with --gnpy: every cache of the adapter, shared by all sequences
MODES = ModeRegistry([
    TransceiverMode(id=i, bitrate_gbps=r, required_gsnr_db=q, symbol_rate_baud=b,
                    channel_spacing_hz=100e9)
    for i, r, q, b in (("400G", 400., 14., 87.5e9), ("100G", 100., 5., 35e9),
                       ("200G", 200., 13., 35e9), ("800G", 800., 17., 87.5e9))])
REFUSALS = (ValueError, KeyError)          # PlanError and StateFileError are ValueErrors


def grid():
    return SpectrumGrid.default()


# ---------------------------------------------------------------- fast stand-in physics
def gsnr(model, oms_sequence, mode_id, neighbours):
    """*neighbours*: their mode ids. A slow signal collects less amplifier noise and
    disturbs its neighbours more."""
    def rate(i):
        return model.modes.get(i).symbol_rate_baud / 87.5e9
    by_ends = {(o.src_node_id, o.dst_node_id): o for o in model._oms.values()}
    there = [model._oms[i] for i in oms_sequence]
    back = [by_ends[o.dst_node_id, o.src_node_id] for o in there]
    worst = 0.0
    for lines in (there, back):
        noise = 0.0
        for o in lines:
            for e in o.elements:
                if e in model._amplifiers:
                    noise += 0.5 * 10 ** ((model._amplifiers[e].nf_db - 5.5) / 10)
                elif e in model._fibers:
                    f = model._fibers[e]
                    noise += f.length_km / 80 * 10 ** (f.extra_loss_db / 10) * (
                        1 + 0.01 * sum(1 / rate(i) for i in neighbours))
        worst = max(worst, noise)
    return 22.5 - 10 * math.log10(worst * rate(mode_id))


def fake_gated(*, model, store, oms_sequence, mode_id, loading, center_freq_hz=None, cache=None):
    g = gsnr(model, oms_sequence, mode_id, [
        c.mode_id for c in loading.channels if c.center_freq_hz != center_freq_hz])
    return QoTState(g, g, g - model.modes.get(mode_id).required_gsnr_db
                    - model.design_margin_db), "fake"


def evaluator(model):
    return make_adapter_evaluator(model, QoTResultStore(), **CACHES) if CACHES else FakeQot(model)


class FakeQot:
    def __init__(self, model):
        self.model = model

    def __call__(self, *, oms_sequence, direction, mode_id, loading):
        g = gsnr(self.model, oms_sequence, mode_id, [c.mode_id for c in loading.channels[1:]])
        return QoTState(g, g, 0.0)


class Finding(Exception):
    def __init__(self, name, detail=""):
        super().__init__(f"{name}: {detail}")
        self.name, self.detail = name, detail


# ---------------------------------------------------------------- the network of one run
def build(seed):
    rng = random.Random(f"net{seed}")
    n = rng.randint(4, 6)
    sites = "ABCDEF"[:n]
    edges = [(sites[i], sites[rng.randrange(i)]) for i in range(1, n)]
    rest = [p for p in itertools.combinations(sites, 2)
            if p not in edges and p[::-1] not in edges]
    edges += rng.sample(rest, min(len(rest), rng.randint(1, 4)))
    graph = {"nodes": [{"id": s} for s in sites],
             "edges": [{"src": a, "dst": b, "length_km": rng.choice([40., 80., 120., 240.])}
                       for a, b in edges]}
    m = model_from_abstract_graph(graph, modes=MODES)
    if rng.random() < 0.2:
        m._routers.pop(f"router_{rng.choice(sites)}")
    return m


# ---------------------------------------------------------------- independent answers
def simple_routes(m, src, dst, bad=frozenset()):
    """Every loop-free route as a tuple of OMS ids, avoiding failed or *bad* assets."""
    out = []

    def go(at, seen, lines):
        if at == dst:
            out.append(tuple(lines))
            return
        for o in m._oms.values():
            if o.src_node_id == at and o.dst_node_id not in seen:
                if not ((self_check.dependencies(m, (o.id,)) | {at, o.dst_node_id}) & bad):
                    go(o.dst_node_id, seen | {o.dst_node_id}, lines + [o.id])
    if src != dst:
        go(src, {src}, [])
    return out


def occupied(m):
    by = self_check._oms_by_ends(m)
    occ = collections.defaultdict(set)
    for lines, slot in self_check_ip._lit(m).values():
        for i in lines:
            occ[i].add(slot)
            b = self_check._return_line(by, m._oms[i])
            if b:
                occ[b].add(slot)
    return occ


def lightable(m, route):
    """A new lightpath over *route* finds a free wavelength and a feasible mode."""
    if CACHES:
        return False                      # completeness is checked with the fast physics only
    occ = occupied(m)
    if len(set().union(*(occ[i] for i in route))) >= grid().num_slots:
        return False
    full = [m.modes.noisiest().id] * (grid().num_slots - 1)
    return any(gsnr(m, route, mode.id, full) >= mode.required_gsnr_db + m.design_margin_db
               for mode in m.modes.list())


def disjoint_pair(m, routes, ends, rules):
    """Two of *routes* keep the rule and can be lit together."""
    occ, by = occupied(m), self_check._oms_by_ends(m)

    def free(route):
        return set(range(grid().num_slots)).difference(*(occ[i] for i in route))

    def together(a, b):
        both = {*a, *(self_check._return_line(by, m._oms[i]) for i in a)} & set(b)
        return not both or len(free(a) | free(b)) > 1

    def leg(route):
        return self_check_ip._Path("x", (self_check_ip._NewLightpath(route, ends),))
    return any(together(a, b) and (rules["best_effort"] or not list(self_check_ip._shared(
        m, leg(a), leg(b), ends, rules["basis"], rules["level"])))
        for a, b in itertools.combinations(routes, 2))


def link_state(m, i):
    link = m._ip_links.get(i)
    if link is None:
        return "removed"
    q = m._qot_state.get(link.lightpath_id)
    return "unknown" if q is None else "up" if q.margin_db >= 0 else "down"


def my_routing(m):
    """(dropped ids, restored ids, load per (link, router)) from raw records."""
    dropped, restored, load = set(), set(), collections.Counter()
    for s in m._services.values():
        for which in ("working", "protection"):
            p = getattr(s, which + "_path")
            if p and all(link_state(m, i) in ("up", "unknown") for i in p):
                if which == "protection":
                    restored.add(s.id)
                at = s.src_router
                for i in p:
                    link = m._ip_links[i]
                    load[i, at] += s.demand_gbps
                    at = link.z_router if at == link.a_router else link.a_router
                break
        else:
            dropped.add(s.id)
    return dropped, restored, load


def recomputed(m, missing=True):
    c = m.clone()
    if not missing:
        c._qot_state.clear()
    if c._lightpaths:
        adapter.recompute_qot_under_loading(model=c, store=QoTResultStore(),
                                            loading=loading_from_model(c), only_missing=missing,
                                            cache=CACHES.get("cache") if missing else None)
    return c


def same_qot(a, b):
    return {k for k in {**a, **b} if k not in a or k not in b or not (
        a[k].margin_db == b[k].margin_db or abs(a[k].margin_db - b[k].margin_db) < 1e-6)}


# ---------------------------------------------------------------- one run
class Run:
    def __init__(self, seed, mute=()):
        self.seed, self.mute = seed, set(mute)
        m = build(seed)
        self.fresh = m.clone()
        self.store = SnapshotStore(m, max_snapshots=random.Random(seed).choice([1, 2, 3, None]))
        self.results = QoTResultStore()
        self.sids, self.kept = [], {}
        self.muted = collections.Counter()

    @property
    def m(self):
        return self.store.current()

    def find(self, name, detail=""):
        if name in self.mute:
            self.muted[name] += 1
        else:
            raise Finding(name, detail)

    def step(self, step):
        name, args = step[0], step[1:]
        before, at = self.m.clone(), self.m
        try:
            valid = getattr(self, "ok_" + name, lambda *a: None)(*args)
        except (KeyError, IndexError, TypeError):
            valid = False
        try:
            getattr(self, "do_" + name)(*args)
            refused = None
        except Finding:
            raise
        except self_check.SelfCheckError as e:
            self_check.raised.clear()
            self.find("self_check:" + e.broken[0].rule.value + ":" + e.after, repr(e))
            raise StopIteration
        except REFUSALS as e:
            refused = e
            if at is self.m:
                d = list(self_check.differences(before, self.m))
                if d:
                    self.find(f"refused_but_changed:{name}", f"{e!r} {d}")
        except Exception as e:
            self.find(f"crash:{name}:{type(e).__name__}", traceback.format_exc(limit=-4))
            raise StopIteration
        STATS[name, "refused" if refused else "done"] += 1
        if valid is True and refused is not None:
            self.find(f"valid_refused:{name}", repr(refused))
        if valid is False and refused is None:
            self.find(f"invalid_accepted:{name}", args)
        if self_check.raised:
            e = self_check.raised[0]
            self_check.raised.clear()
            self.find("swallowed_self_check:" + e.broken[0].rule.value + ":" + e.after, repr(e))
            raise StopIteration
        if at is self.m:
            self.check_still_down(before)
        self.check()

    # ------------------------------------------------ after every step
    def check(self):
        m = self.m
        for sid, copy in self.kept.items():
            if sid in self.store._snapshots:
                d = list(self_check.differences(copy, self.store.get(sid)))
                if d:
                    self.find("snapshot_changed", d)
        inc, full = recomputed(m), recomputed(m, missing=False)
        bad = same_qot(inc._qot_state, full._qot_state)
        if bad:
            self.find("incremental_differs_from_full", sorted(bad))
        for c in (m, inc):
            self.check_ip(c)
        self.check_views(m)
        self.check_views(inc)
        self.check_failures(inc)
        self.check_harmless_plans(m)
        self.check_state_file(m)
        clash = any(self_check.wavelength_clashes(m, self_check_ip._lit(m), set(m._lightpaths)))
        rep = validate_plan(m, Plan(()), store=self.results)
        if clash != any(v.type is V.SPECTRUM_CLASH for v in rep.violations):
            self.find("validator_clash_disagrees", clash)
        if not clash:
            self.check_audit(inc, rep)

    def check_still_down(self, before):
        """A lightpath marked failed stays so while something it needs is failed."""
        m = self.m
        for i, q in before._qot_state.items():
            lp, now = m._lightpaths.get(i), m._qot_state.get(i)
            if q.margin_db == -math.inf and lp == before._lightpaths[i] and (
                    self_check.dependencies(m, lp.oms_sequence) | m._names_riding(i)
                    ) & m._failed_assets and (now is None or now.margin_db != -math.inf):
                self.find("failure_forgotten", i)

    def check_harmless_plans(self, m):
        used = {m._ip_links[i].lightpath_id for s in m._services.values()
                for i in (*s.working_path, *s.protection_path) if i in m._ip_links}
        for lp in list(m._lightpaths.values())[:4]:
            ops = [SetModulationFormat(lp.id, lp.mode_id)]
            if lp.id not in used:
                ops.append(TeardownLightpath(lp.id))
            for op in ops:
                rep = validate_plan(m, Plan((op,)), store=self.results, baseline="standing")
                if not rep.ok:
                    self.find("harmless_plan_blamed", (op, rep.violations))

    def check_audit(self, m, rep):
        got = collections.defaultdict(set)
        for v in rep.violations:
            got[v.type].add((v.asset_id, v.detail.get("from_router")))
        dropped, _, load = my_routing(m)
        want = {(s, None) for s in dropped if m._services[s].demand_gbps > 0}
        if got[V.DROPPED_TRAFFIC] != want:
            self.find("audit_dropped", (got[V.DROPPED_TRAFFIC], want))
        rate = {i: m.modes.get(m._lightpaths[x.lightpath_id].mode_id).bitrate_gbps
                for i, x in m._ip_links.items() if link_state(m, i) == "up"}
        want = {k for k, g in load.items() if k[0] in rate and g > rate[k[0]]}
        if got[V.IP_LINK_OVERLOAD] != want:
            self.find("audit_overload", (got[V.IP_LINK_OVERLOAD], want))
        want = {(s.id, None) for s in m._services.values() if s.protection_path and not all(
            rate.get(i, 0) >= s.demand_gbps for i in s.protection_path)}
        want -= {(s.id, None) for s in m._services.values() if s.demand_gbps <= 0}
        if {g for g in got[V.PROTECTION_NOT_VIABLE]} != want:
            self.find("audit_protection", (got[V.PROTECTION_NOT_VIABLE], want))
        want = {(i, None) for i, q in m._qot_state.items() if not q.margin_db >= 0}
        if got[V.MODE_INFEASIBLE] != want:
            self.find("audit_mode", (got[V.MODE_INFEASIBLE], want))

    def check_ip(self, m):
        res = simulate_ip_routing(m)
        dropped, restored, load = my_routing(m)
        if {d.service_id for d in res.dropped_services} != dropped:
            self.find("routing_dropped", (res.dropped_services, dropped))
        if set(res.restored_services) != restored:
            self.find("routing_restored", (res.restored_services, restored))
        for u in res.utilizations:
            for r, g in u.offered_from.items():
                if abs(g - load[u.ip_link_id, r]) > 1e-6:
                    self.find("routing_load", (u, load))
        # one lightpath has one lightpath's rate, however many IP links ride it
        carried = collections.Counter()
        for (i, r), g in load.items():
            lp = m._ip_links[i].lightpath_id
            carried[lp, m._routers[r].site] += g
        congested = {m._ip_links[i].lightpath_id for i in res.congested_links}
        for (lp, site), g in carried.items():
            q = m._qot_state.get(lp)
            if q and q.margin_db >= 0 and g > m.modes.get(
                    m._lightpaths[lp].mode_id).bitrate_gbps and lp not in congested:
                self.find("lightpath_over_its_rate_unnoticed", (lp, site, g))

    def check_views(self, m):
        res = evaluate_objective(m)
        dropped, restored, _ = my_routing(m)
        km = 0.0
        for s in m._services.values():
            if s.id not in dropped:
                for i in s.protection_path if s.id in restored else s.working_path:
                    for o in m._lightpaths[m._ip_links[i].lightpath_id].oms_sequence:
                        km += sum(m._fibers[e].length_km for e in m._oms[o].elements
                                  if e in m._fibers)
        if abs(res.added_latency - 0.005 * km) > 1e-6 or not math.isfinite(res.scalar):
            self.find("objective_wrong", (res, km))
        docs = [views.topology_dict(m, layer="both"), views.lightpaths_dict(m),
                views.services_dict(m), views.traffic_matrix_dict(m), views.srlgs_dict(m),
                views.risk_groups_dict(m), views.ip_topology_dict(m),
                views.grooming_map_dict(m), views.objective_result_dict(res),
                views.ip_routing_result_dict(simulate_ip_routing(m)),
                views.margin_sweep_dict(margin_threshold_sweep(m, 3.0)),
                views.max_feasible_mode_dict(max_feasible_mode_view(m)),
                views.validation_report_dict(validate_plan(m, Plan(()), store=self.results))]
        for d in docs:
            json.dumps(d, allow_nan=False)
        if "schema drift" in json.dumps(docs[-1]):
            self.find("schema_drift", docs[-1])

    def check_failures(self, m):
        names = [*m._fibers, *m._amplifiers, *m._roadms, *m._oms, *m._lightpaths, *m._ip_links]
        names = [n for n in names if n not in m._failed_assets]
        if not names:
            return
        a = random.Random(f"{self.seed}{len(m._lightpaths)}{len(m._qot_state)}").choice(names)
        c = m.clone()
        inject_failure(c, (a,))
        was, now = my_routing(m), my_routing(c)
        hit = (now[0] - was[0]) | (now[1] - was[1])
        told = set(affected_services(m, a))
        if not hit <= told:
            self.find("affected_services_misses", (a, hit, told))
        c.define_risk_group("rg-check", (a,))
        for s in m._services.values():
            e = compute_exposure(c, s.id, "rg-check")
            if (e.working_intersects or e.protection_intersects) != (s.id in told):
                self.find("exposure_disagrees", (a, s.id, e))
        c._risk_groups.pop("rg-check")
        c.clear_failed((a,))
        c = recomputed(c)
        d = list(self_check.differences(m, c))
        if d:
            self.find("repair_does_not_undo_failure", (a, d))

    def check_state_file(self, m):
        doc = json.loads(json.dumps(state_file.dump_state(m, fingerprint="x", meta={})))
        new = self.fresh.clone()
        try:
            state_file.load_state(new, doc)
        except state_file.StateFileError as e:
            self.find("saved_state_does_not_load", repr(e))
            return
        for name in ("_lightpaths", "_ip_links", "_services", "_qot_state", "_failed_assets"):
            if getattr(new, name) != getattr(m, name):
                self.find("saved_state_differs:" + name)

    # ------------------------------------------------ operations
    def op(self, spec):
        kind, *a = spec
        if kind == "light":
            i, lines, mode, slot, link = a
            return ProvisionLightpath(
                Lightpath(id=i, oms_sequence=tuple(lines), mode_id=mode,
                          center_freq_hz=grid().freq(slot)),
                IPLink(link[0], link[1], link[2], "ignored") if link else None)
        return {"tear": TeardownLightpath, "mode": SetModulationFormat,
                "reroute": RerouteService}[kind](*a)

    def ok_apply(self, spec):
        m, (kind, *a) = self.m, spec
        if kind == "light":
            i, lines, mode, slot, link = a
            o = [m._oms[x] for x in lines]
            good = (i not in m._lightpaths and o and 0 <= slot < grid().num_slots
                    and all(x.dst_node_id == y.src_node_id for x, y in zip(o, o[1:]))
                    and mode in {x.id for x in m.modes.list()})
            if good and link:
                good = link[0] not in m._ip_links and {
                    m._routers[link[1]].site, m._routers[link[2]].site} == {
                        o[0].src_node_id, o[-1].dst_node_id}
                if good and any(link[0] in (*s.working_path, *s.protection_path)
                                for s in m._services.values()):
                    return None                # name still held by a service: may be refused
            return bool(good)
        if kind == "tear":
            return a[0] in m._lightpaths
        if kind == "mode":
            return a[0] in m._lightpaths and a[1] in {x.id for x in m.modes.list()}
        return None

    def do_apply(self, spec):
        apply_op(self.m, self.op(spec))

    def ok_ip_link(self, i, a, z, lp):
        m = self.m
        if lp not in m._lightpaths or lp in {x.lightpath_id for x in m._ip_links.values()}:
            return False
        return None

    def do_ip_link(self, i, a, z, lp):
        self.m.add_ip_link(IPLink(i, a, z, lp))

    def do_remove_ip_link(self, i):
        self.m.remove_ip_link(i)

    def do_service(self, i, a, z, gbps, working, protection):
        self.m.add_service(Service(i, a, z, gbps, tuple(working), tuple(protection)))

    def do_fail(self, names):
        rep = inject_failure(self.m, tuple(names))
        json.dumps(views.failure_report_dict(rep), allow_nan=False)

    def do_mark_failed(self, names):
        self.m.mark_failed(tuple(names))

    def do_clear(self, names):
        self.m.clear_failed(tuple(names))

    def do_degrade(self, asset, nf, loss):
        rep = inject_degradation(self.m, store=self.results, asset_id=asset, nf_delta=nf,
                                 loss_delta=loss)
        json.dumps(views.degradation_report_dict(rep), allow_nan=False)

    def do_recompute(self):
        if self.m._lightpaths:
            adapter.recompute_qot_under_loading(
                model=self.m, store=self.results, loading=loading_from_model(self.m),
                only_missing=True)

    def do_group(self, kind, i, names):
        if kind == "srlg":
            self.m.add_srlg(SRLG(i, tuple(names)))
        else:
            self.m.define_risk_group(i, tuple(names))

    def do_snapshot(self):
        sid = self.store.create()
        self.sids.append(sid)
        if sid not in self.store._snapshots:
            self.find("new_snapshot_already_gone")
            return
        self.kept[sid] = self.m.clone()

    def do_restore(self, i):
        sid = self.sids[i]
        if sid not in self.store._snapshots:
            return
        self.store.restore(sid)
        d = list(self_check.differences(self.kept[sid], self.m))
        if d:
            self.find("restore_differs", d)

    def do_commit(self, specs, flaky, baseline):
        plan = Plan(tuple(self.op(s) for s in specs))
        before = self.m.clone()
        dry = commit_plan(self.store, plan, store_results=self.results, baseline=baseline)
        json.dumps(views.commit_result_dict(dry), allow_nan=False)
        if list(self_check.differences(before, self.m)):
            self.find("dry_run_changed_the_network")
        self.check_states(before, specs)
        n = [0]

        def actuator(model, op):
            n[0] += 1
            return False if n[0] - 1 in flaky else full_actuator(model, op)
        res = commit_plan(self.store, plan, store_results=self.results, dry_run=False,
                          confirm=True, actuator=actuator, baseline=baseline)
        json.dumps(views.commit_result_dict(res), allow_nan=False)
        if res.status == "rejected":
            if list(self_check.differences(before, self.m)):
                self.find("rejected_plan_changed_the_network")
            return res
        STATS["commit", res.status, baseline] += 1
        rec = reconcile(self.store, res.intended_snapshot_id)
        if res.status == "committed":
            if not rec.in_sync:
                self.find("committed_but_drift", rec)
            told = {"_" + k for k, v in dry.diff.items() if any(v.values())}
            real = {d.asset_id for d in self_check.differences(before, self.m)}
            if told != real:
                self.find("diff_misses_a_change", (told, real))
            if dry.diff != diff_models(before, self.m):
                self.find("dry_run_diff_wrong", (dry.diff, diff_models(before, self.m)))
            audit = validate_plan(self.m, Plan(()), store=self.results)
            known = {(v.type, v.asset_id) for v in res.validation.pre_existing}
            new = [v for v in audit.violations if (v.type, v.asset_id) not in known]
            if new:
                self.find("committed_network_has_new_violations", new)
        return res

    def check_states(self, m, specs):
        """Dropped services and down lightpaths after each operation, worked out here."""
        rep = validate_plan(m, Plan(tuple(self.op(s) for s in specs)), store=self.results)
        at, states = m, []
        for s in specs:
            at = at.clone()
            try:
                apply_op(at, self.op(s))
            except PlanError:
                if [v.type for v in rep.violations] != [V.INVALID_PLAN] or (
                        rep.violations[0].detail["op_index"] != len(states)):
                    self.find("invalid_step_not_named", (specs, rep))
                return
            if clashing(at):
                return
            at = recomputed(at)
            states.append((my_routing(at)[0],
                           {i for i, q in at._qot_state.items() if not q.margin_db >= 0}))
        if not states:
            return
        STATS["plan checked", "state by state"] += 1
        for kind, k in ((V.DROPPED_TRAFFIC, 0), (V.MODE_INFEASIBLE, 1)):
            want = {(i, x, x not in states[-1][k]) for i, st in enumerate(states) for x in st[k]}
            got = {(v.state_index, v.asset_id, v.transient) for v in rep.violations
                   if v.type is kind}
            if want != got:
                self.find(f"states_wrong:{kind.value}", (specs, want, got))

    # ------------------------------------------------ solvers, whose answers are applied
    def stitch(self, m, segs, src, dst):
        """All of *segs* (link, a, z) in one walk src -> dst."""
        def go(at, left, path):
            if not left:
                return path if at == dst else None
            for i, (link, a, z) in enumerate(left):
                for x, y in ((a, z), (z, a)):
                    if x == at:
                        r = go(y, left[:i] + left[i + 1:], path + [link])
                        if r is not None:
                            return r
        return go(src, list(segs), [])

    def leg_ops(self, m, s, cand, tag):
        site = {r.site: r.id for r in m._routers.values()}
        ops, segs = [], []
        for lp in cand.reused_lightpaths:
            link = next(x for x in m._ip_links.values() if x.lightpath_id == lp)
            segs.append((link.id, link.a_router, link.z_router))
        for k, r in enumerate(cand.new_lightpaths):
            a, z = site[r.src_node], site[r.dst_node]
            i = f"{tag}-{s.id}-{k}"
            held = {x for y in m._services.values()
                    for x in (*y.working_path, *y.protection_path)}
            while f"lp-{i}" in m._lightpaths or f"ip-{i}" in {*m._ip_links, *held}:
                i += "x"
            ops.append(ProvisionLightpath(
                Lightpath(f"lp-{i}", r.oms_sequence, r.mode_id, grid().freq(r.lam)),
                IPLink(f"ip-{i}", a, z, f"lp-{i}")))
            segs.append((f"ip-{i}", a, z))
        path = self.stitch(m, segs, s.src_router, s.dst_router)
        if path is None:
            self.find("answer_is_not_a_path", (cand, segs))
        return ops, tuple(path or ())

    def commit_answer(self, s, ops, new_ids, path, full, name, rule):
        rep = validate_plan(self.m, Plan(tuple(ops)), store=self.results, baseline="standing",
                            **rule)
        for v in rep.violations:
            mine = v.asset_id in new_ids or v.asset_id == s.id
            if v.type in (V.SPECTRUM_CLASH, V.INVALID_PLAN, V.DISJOINTNESS_COLLAPSE) or (
                    mine and v.type is not V.PROTECTION_NOT_VIABLE) or (
                    full and v.type is V.IP_LINK_OVERLOAD and v.asset_id in path):
                if not v.transient:
                    self.find(f"{name}_answer_breaks:{v.type.value}", v)
        res = commit_plan(self.store, Plan(tuple(ops)), store_results=self.results,
                          dry_run=False, confirm=True, baseline="standing", **rule)
        STATS["answer", name, res.status] += 1
        if res.status == "rejected":
            kinds = sorted({v.type.value + (" own" if v.asset_id in new_ids | {s.id} | set(path)
                                            else " other") + (" temporary" if v.transient else "")
                            for v in res.validation.violations})
            STATS["  rejected", "full" if full else "part of the demand", *kinds] += 1
        return res

    def do_route(self, sid, how, rules, pick):
        m, s = self.m, self.m._services[sid]
        if clashing(m):
            return
        qot = evaluator(m)
        avoid = rules.get("avoid")
        if how == "restore":
            res = compute_restoration(m, qot, sid, avoid)
            json.dumps(views.restoration_result_dict(res), allow_nan=False)
            cands = res.candidates
        else:
            res = route_service(m, qot, sid, protected=how == "protected", avoid=avoid,
                                basis=rules["basis"], level=rules["level"],
                                best_effort=rules["best_effort"])
            json.dumps(views.route_service_result_dict(res), allow_nan=False)
            cands = res.pairs if how == "protected" else res.candidates
        src, dst = m._routers[s.src_router].site, m._routers[s.dst_router].site
        bad = m._failed_assets | self_check_ip._group_members(m, avoid)
        routes = [r for r in simple_routes(m, src, dst, bad) if lightable(m, r)]
        if how == "protected":
            exists = disjoint_pair(m, routes, (src, dst), rules)
        else:
            exists = bool(routes)
        STATS["route", how, res.status.value, "failed" if m._failed_assets else "healthy"] += 1
        whole = [c for c in cands if (
            c.disjoint and c.working.shortfall_gbps == c.protection.shortfall_gbps == 0
            if how == "protected" else c.shortfall_gbps == 0)]
        if res.status.value != ("solution" if whole else "partial" if cands else "no_solution"):
            self.find("route_status_wrong", (sid, how, res.status))
        if exists and not cands:
            self.find(f"route_exists_but_not_found:{how}", (sid, res, routes))
        if not cands:
            return
        for c in cands:
            bad = {k: v for k, v in c.cost_vector.items() if not math.isfinite(v)}
            if bad:
                self.find("cost_not_finite", bad)
        c = cands[pick % len(cands)]
        if how == "protected":
            ops, w = self.leg_ops(m, s, c.working, "w")
            ops2, p = self.leg_ops(m, s, c.protection, "p")
            ops += ops2 + [RerouteService(sid, w), RerouteService(sid, p, "protection")]
            full = c.working.shortfall_gbps == 0
        else:
            ops, w = self.leg_ops(m, s, c, "w")
            ops.append(RerouteService(sid, w))
            full = c.shortfall_gbps == 0
            if s.protection_path:
                full = False       # the kept protection may overlap: reported separately
        ids = {o.lightpath.id for o in ops if isinstance(o, ProvisionLightpath)}
        if how != "protected" and s.protection_path:
            return
        if how == "protected" and not c.disjoint:
            return
        rule = {"basis": rules["basis"], "level": rules["level"]} if how == "protected" else {}
        self.commit_answer(s, ops, ids, w, full, "route", rule)

    def do_rsa(self, demands):
        m = self.m
        if clashing(m):
            return
        res = solve_rsa(m, evaluator(m), [dict(d) for d in demands])
        json.dumps(views.placement_result_dict(res), allow_nan=False)
        placed = {p.demand_id for p in res.placements}
        STATS["rsa", res.status.value] += 1
        if len(demands) == 1 and not placed and self.placeable(m, demands[0]):
            self.find("rsa_misses_route", demands[0])
        c = m.clone()
        for p in res.placements:
            for tag, a in (("w", p.working), ("p", p.protection)):
                if a:
                    i = f"rsa-{p.demand_id}-{tag}"
                    while i in c._lightpaths:
                        i += "x"
                    c.add_lightpath(Lightpath(i, a.oms_path.oms_sequence, a.mode_id,
                                              a.center_freq_hz))
        new = set(c._lightpaths) - set(m._lightpaths)
        r = recomputed(c)
        for i in new:
            if not r._qot_state[i].margin_db >= 0:
                self.find("rsa_lightpath_not_up", i)
        self.adopt(c)

    def placeable(self, m, d):
        bad = m._failed_assets | self_check_ip._group_members(m, d["constraints"].get("avoid"))
        routes = [r for r in simple_routes(m, d["src"], d["dst"], bad) if lightable(m, r)]
        if not d["protected"]:
            return bool(routes)
        c = {**d["constraints"], "best_effort": False}
        return len(routes) > 1 and disjoint_pair(m, routes, (d["src"], d["dst"]), c)

    def adopt(self, model):
        model = recomputed(model, missing=False)     # as the operating-network builder does
        self.store.restore(self.store.put(model))

    def do_allocate(self, demands):
        m = self.m
        if clashing(m):
            return
        inv = {x[0]: 99 for x in ((s,) for s in "ABCDEF")}
        res, after = solve_allocation_model(m, evaluator(m), [dict(d) for d in demands], inv)
        json.dumps(views.allocation_result_dict(res), allow_nan=False)
        STATS["allocate", res.status.value] += 1
        STATS["allocate", "reuses"] += sum(bool(p.reused_lightpaths) for p in res.placements)
        lost = set(m._qot_state) - set(after._qot_state)
        if lost:
            self.find("allocation_forgets_quality", lost)
        if len(demands) == 1 and res.unplaced:
            d, sites = demands[0], {r.site for r in m._routers.values()}
            if {d["src"], d["dst"]} <= sites and d["id"] not in m._services and (
                    self.placeable(m, d)):
                self.find("allocation_misses_route", (d, res.unplaced))
        r = recomputed(after)
        dropped, _, _ = my_routing(r)
        for p in res.placements:
            if p.shortfall_gbps == 0 and p.demand_id in dropped:
                self.find("allocated_demand_is_dropped", p)
        self.adopt(after)


def clashing(m):
    return any(self_check.wavelength_clashes(m, self_check_ip._lit(m), set(m._lightpaths)))


# ---------------------------------------------------------------- drawing steps
def ip_paths(m, a, z, rng):
    """A random loop-free walk over IP links from router a to router z, or ()."""
    out = []

    def go(at, seen, path):
        if at == z:
            out.append(tuple(path))
            return
        for x in m._ip_links.values():
            for p, q in ((x.a_router, x.z_router), (x.z_router, x.a_router)):
                if p == at and q not in seen and len(path) < 3:
                    go(q, seen | {q}, path + [x.id])
    if a != z:
        go(a, {a}, [])
    return rng.choice(out) if out else ()


def draw(rng, run):
    m = run.m
    sites = sorted({o.src_node_id for o in m._oms.values()})
    routers = sorted(m._routers)

    def pick(xs, junk="nope"):
        xs = sorted(xs)
        return rng.choice(xs) if xs and rng.random() > 0.03 else junk

    def asset():
        pool = rng.choice([m._fibers, m._amplifiers, m._roadms, m._oms, m._lightpaths,
                           m._ip_links, sites])
        return pick(pool)

    def light():
        a, z = rng.sample(sites, 2)
        route = rng.choice(simple_routes(m, a, z))
        i = f"L{rng.randrange(12)}"
        link = None
        if rng.random() < 0.9:
            ra, rz = f"router_{a}", f"router_{z}"
            if rng.random() < 0.5:
                ra, rz = rz, ra
            if rng.random() < 0.05:
                rz = pick(routers)
            if ra not in m._routers or rz not in m._routers:
                link = None if rng.random() < .9 else (f"I{i}", ra, rz)
            else:
                link = (f"I{i}" if rng.random() < .9 else f"IL{rng.randrange(12)}", ra, rz)
        return ("light", i, route, pick([x.id for x in MODES.list()]),
                rng.choice([0, 1, 2, 3, rng.randrange(grid().num_slots)]), link)

    def reroute():
        if not m._services:
            return light()
        s = m._services[rng.choice(sorted(m._services))]
        return ("reroute", s.id, ip_paths(m, s.src_router, s.dst_router, rng),
                rng.choice(["working", "working", "protection"]))

    def spec():
        return rng.choice([
            light, light, reroute, lambda: ("tear", pick(m._lightpaths)),
            lambda: ("mode", pick(m._lightpaths), pick([x.id for x in MODES.list()]))])()

    def plan():
        nonlocal m
        kept, specs = m, []
        for _ in range(rng.randint(1, 4)):
            s = spec()
            trial = m.clone()
            try:
                apply_op(trial, run.op(s))
            except (*REFUSALS, RuntimeError, self_check.SelfCheckError):
                self_check.raised.clear()
                if rng.random() < 0.95:
                    continue
            specs.append(s)
            m = trial
        m = kept
        return tuple(specs)

    def degrade():
        if rng.random() < 0.1:
            return ("degrade", asset(), rng.choice([0., 1.]), rng.choice([0., 2.]))
        if rng.random() < 0.2:
            return ("degrade", pick(m._fibers), 0., rng.choice([-1., -3.]))
        if rng.random() < 0.5:
            return ("degrade", pick(m._amplifiers), rng.choice([1., 3., 8.]), 0.)
        return ("degrade", pick(m._fibers), 0., rng.choice([1., 3., 8.]))

    def constraints():
        c = {"basis": rng.choice(["physical", "physical", "srlg", "risk_group", "union"]),
             "level": rng.choice(["link", "node"]), "best_effort": rng.random() < 0.3}
        kind = rng.choice([None, None, "assets", "srlgs", "risk_groups"])
        if kind:
            c["avoid"] = {kind: [
                asset() if kind == "assets" else pick(
                    m._srlgs if kind == "srlgs" else m._risk_groups)]}
        return c

    def demand(k):
        a, z = rng.sample(sites, 2)
        return {"id": f"D{rng.randrange(30)}-{k}", "src": a, "dst": z,
                "demand_gbps": rng.choice([50., 100., 200., 300., 700.]),
                "protected": rng.random() < 0.4, "constraints": constraints()}

    def service():
        a, z = rng.sample(routers, 2)
        w = ip_paths(m, a, z, rng)
        p = ip_paths(m, a, z, rng) if rng.random() < 0.4 else ()
        return ("service", f"S{rng.randrange(12)}", a, z, rng.choice([50., 100., 200., 500.]), w, p)

    def route():
        if not m._services:
            return service()
        return ("route", pick(m._services), rng.choice(["plain", "protected", "restore"]),
                constraints(), rng.randrange(4))

    def ip_link():
        i = pick(m._lightpaths)
        if i not in m._lightpaths:
            return ("ip_link", "X", "router_A", "router_B", i)
        lines = m._lightpaths[i].oms_sequence
        return ("ip_link", f"I2{i}", f"router_{m._oms[lines[0]].src_node_id}",
                f"router_{m._oms[lines[-1]].dst_node_id}", i)

    kinds = [
        (10, lambda: ("apply", light())), (8, lambda: ("apply", spec())), (6, service),
        (5, lambda: ("commit", plan(),
                     (0,) if rng.random() < .2 else (), rng.choice(["absolute", "standing"]))),
        (5, route), (2, lambda: ("rsa", tuple(demand(k) for k in range(rng.randint(1, 3))))),
        (3, lambda: ("allocate", tuple(demand(k) for k in range(rng.randint(1, 3))))),
        (3, lambda: ("fail", tuple(asset() for _ in range(rng.randint(1, 2))))),
        (1, lambda: ("mark_failed", (asset(),))),
        (3, lambda: ("clear", (pick(m._failed_assets),) if rng.random() < .7 else ())),
        (3, degrade),
        (3, lambda: ("recompute",)), (2, lambda: ("snapshot",)),
        (2, lambda: ("restore", rng.randrange(len(run.sids))) if run.sids else ("snapshot",)),
        (1, lambda: ("remove_ip_link", pick(m._ip_links))), (2, ip_link),
        (1, lambda: ("group", rng.choice(["srlg", "rg"]), f"G{rng.randrange(6)}",
                     tuple(asset() for _ in range(rng.randint(1, 3)))))]
    return rng.choices([k for _, k in kinds], [w for w, _ in kinds])[0]()


# ---------------------------------------------------------------- run, replay, shrink
def replay(seed, steps, mute):
    run = Run(seed, mute)
    for s in steps:
        try:
            run.step(s)
        except Finding as f:
            return f
        except StopIteration:
            return None
        except Exception as e:
            return Finding(f"crash:check:{type(e).__name__}", traceback.format_exc(limit=-3))
    return None


def explore(seed, n, mute):
    rng, run, steps = random.Random(seed), Run(seed, mute), []
    for _ in range(n):
        s = draw(rng, run)
        steps.append(s)
        try:
            run.step(s)
        except Finding as f:
            return steps, f, run.muted
        except StopIteration:
            break
        except Exception as e:
            return steps, Finding(f"crash:check:{type(e).__name__}",
                                  traceback.format_exc(limit=-3)), run.muted
    return steps, None, run.muted


def shrink(seed, steps, name, mute):
    changed = True
    while changed:
        changed = False
        for i in range(len(steps) - 1, -1, -1):
            fewer = steps[:i] + steps[i + 1:]
            f = replay(seed, fewer, mute)
            if f is not None and f.name == name:
                steps, changed = fewer, True
    return steps


def hunt(first, last, steps, mute=()):
    """Explore the seeds and return a report per kind of fault, steps first."""
    found, muted = {}, collections.Counter()
    for seed in range(first, last):
        self_check.raised.clear()
        taken, finding, quiet = explore(seed, steps, mute)
        muted += quiet
        if finding is not None:
            found.setdefault(finding.name, []).append((len(taken), seed, taken))
    reports = [f"muted: {dict(muted)}"] if muted else []
    for name, cases in sorted(found.items(), key=lambda kv: -len(kv[1])):
        _, seed, taken = min(cases, key=lambda c: c[0])
        taken = shrink(seed, taken, name, mute)
        detail = str(replay(seed, taken, mute).detail)[:1500]
        reports.append("\n".join([f"=== {name}, in {len(cases)} sequences; seed {seed}:",
                                  *(f"    {s}" for s in taken), f"    -> {detail}"]))
    self_check.raised.clear()
    return reports


def main():
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("first", "last", "steps"):
        cli.add_argument(name, type=int)
    cli.add_argument("--slots", type=int)
    cli.add_argument("--gnpy", action="store_true")
    cli.add_argument("--stats", action="store_true")
    cli.add_argument("--mute", default="")
    args = cli.parse_args()
    self_check.ENABLED = True
    if args.slots:
        spectrum._DEFAULT_NUM_SLOTS = args.slots
    if args.gnpy:
        CACHES.update(cache=QoTCache(), harvest_cache=HarvestCache(),
                      increment_cache=IncrementCache())
    else:
        adapter.gated_qot = fake_gated
    print("\n".join(hunt(args.first, args.last, args.steps, args.mute.split(","))
                    or ["nothing found"]))
    if args.stats:
        for what, n in sorted(STATS.items(), key=str):
            print(n, *what)


if __name__ == "__main__":
    main()
