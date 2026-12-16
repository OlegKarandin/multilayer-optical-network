"""The path solvers against every route there is, on small random networks.

`random_operations.py` does not call `compute_paths` and `compute_disjoint_paths`, has no
parallel lines, and looks only for routes of one new lightpath. This file fills those gaps:
all routes are listed by plain search and the solvers must agree. A longer run, from the
repository root, with PYTHONPATH=src:

    python -m tests.model.test_routes_against_brute_force FIRST_SEED LAST_SEED
"""
import itertools
import random
import sys

from multilayer_optical_network.model import self_check, self_check_ip, solvers, spectrum
from multilayer_optical_network.model.assets import (
    OMS, ROADM, SRLG, Amplifier, Fiber, FiberType)
from multilayer_optical_network.model.modes import default_modes
from multilayer_optical_network.model.network import NetworkModel
from multilayer_optical_network.model.route_service import route_service
from multilayer_optical_network.model.solvers import (
    SolverStatus, check_disjointness, compute_disjoint_paths, compute_paths)
from tests.model.small_networks import ConstQot, light, network, serve
from tests.random_operations import occupied, simple_routes

ALL = 10_000


def random_spans(rng):
    sites = "ABCDEF"[:rng.randint(3, 6)]
    pairs = list(itertools.combinations(sites, 2))
    return sites, rng.sample(pairs, min(len(pairs), len(sites) + rng.randint(-1, 3)))


# ---------------------------------------------------------------- routes over the lines
def parallel_network(rng):
    """Up to three parallel lines per site pair, with random SRLGs and risk groups."""
    sites, pairs = random_spans(rng)
    m = NetworkModel(modes=default_modes())
    m.register_fiber_type(FiberType("SSMF", 0.2))
    for s in sites:
        m.add_roadm(ROADM(id=f"roadm_{s}"))
    lines = []
    for a, b in pairs:
        for i in range(rng.choice([1, 1, 1, 2, 3])):
            km = rng.choice([40.0, 80.0, 120.0, 200.0])
            for x, y in ((a, b), (b, a)):
                line = f"{x}_{y}_{i}"
                m.add_fiber(Fiber(f"fiber_{line}", "", "", km, "SSMF"))
                m.add_amplifier(Amplifier(f"amp_{line}", "x", gain_db=20, nf_db=5))
                m.add_oms(OMS(f"oms_{line}", x, y,
                              (f"roadm_{x}", f"fiber_{line}", f"amp_{line}")))
                lines.append(line)

    def members():
        some = rng.sample(lines, min(len(lines), rng.randint(1, 4)))
        return tuple(rng.choice(["fiber_", "amp_", "oms_"]) + i for i in some)
    for i in range(rng.randint(0, 3)):
        m.add_srlg(SRLG(f"srlg{i}", members()))
    for i in range(rng.randint(0, 2)):
        m.define_risk_group(f"group{i}", members())
    return m, sites


def check_lines(seed):
    """Differences between the optical-only solvers and plain search, as text."""
    rng = random.Random(f"lines{seed}")
    m, sites = parallel_network(rng)
    ends = src, dst = tuple(rng.sample(sites, 2))
    assets = [*m._oms, *m._fibers, *m._amplifiers,
              *(f"roadm_{s}" for s in sites if s not in ends)]
    avoid = {"assets": rng.sample(assets, rng.choice([0, 0, 1, 2])),
             "srlgs": [g for g in m._srlgs if rng.random() < 0.15],
             "risk_groups": [g for g in m._risk_groups if rng.random() < 0.15]}
    if rng.random() < 0.3:
        m.mark_failed((rng.choice(assets),))
    limits = {"avoid": avoid}
    routes = simple_routes(m, src, dst, m.failed_assets() | self_check_ip._group_members(m, avoid))
    problems = []

    def expect(what, got, wanted):
        if got != wanted:
            problems.append(f"seed {seed} {src}-{dst}, {what}: got {got}, expected {wanted}")

    for weight in ("hops", "length"):
        answer = compute_paths(m, src, dst, ALL, constraints=limits, weight=weight)
        expect(f"routes by {weight}", sorted(p.oms_sequence for p in answer.paths), sorted(routes))
        expect("status", answer.status is SolverStatus.NO_SOLUTION, not routes)
    k = rng.randint(1, 4)
    expect(f"lengths of the {k} shortest",
           [len(p.oms_sequence) for p in compute_paths(m, src, dst, k, constraints=limits).paths],
           sorted(map(len, routes))[:k])

    basis = rng.choice(["physical", "srlg", "risk_group", "union"])
    level = rng.choice(["link", "node"])

    def shared(a, b):
        a, b = (self_check_ip._Path("x", (self_check_ip._NewLightpath(r, ends),)) for r in (a, b))
        return sum(len(rule.detail["shared"])
                   for rule in self_check_ip._shared(m, a, b, ends, basis, level))
    overlaps = {pair: shared(*pair) for pair in itertools.combinations(routes, 2)}
    for best_effort in (False, True):
        answer = compute_disjoint_paths(m, src, dst, basis, level, best_effort=best_effort,
                                        constraints=limits)
        what = f"pair, {basis}/{level}, best_effort={best_effort}"
        found = answer.status is not SolverStatus.NO_SOLUTION
        least = min(overlaps.values(), default=None)
        if found:
            pair = answer.path_a.oms_sequence, answer.path_b.oms_sequence
            got = overlaps.get(pair, overlaps.get(pair[::-1], "not a pair of routes"))
            expect(f"{what}: status", answer.status is SolverStatus.SOLUTION, got == 0)
            if answer.exhaustive:
                expect(f"{what}: shared assets", got, least)
        elif answer.exhaustive:
            expect(f"{what}: exists", False, least == 0 or (best_effort and least is not None))
    for pair in rng.sample(sorted(overlaps), min(3, len(overlaps))):
        expect(f"audit of {pair}, {basis}/{level}",
               check_disjointness(m, *pair, basis, level).disjoint, overlaps[pair] == 0)
    return problems


# ---------------------------------------------------------------- routes over both layers
def full_network(rng):
    """One line per site pair, most wavelengths taken, and a few lightpaths with room."""
    sites, pairs = random_spans(rng)
    m = network(*(a + b for a, b in pairs))
    grid = spectrum.SpectrumGrid.default()
    for a, b in pairs:
        for slot in range(grid.num_slots):
            if rng.random() < 0.7:
                light(m, f"dark-{a}{b}-{slot}", f"oms_{a}_{b}", slot=slot, gsnr_db=0.0)
    for i in range(rng.randint(0, 3)):
        a, b = rng.choice(pairs)
        free = set(range(grid.num_slots)) - occupied(m)[f"oms_{a}_{b}"]
        if free:
            light(m, f"room{i}", f"oms_{a}_{b}", slot=min(free))
    return m, sorted({s for pair in pairs for s in pair})


def reachable(m, src, dst):
    """Lightpaths with room, and new ones wherever a wavelength is free all the way, joined
    at any site."""
    taken, slots = occupied(m), range(spectrum.SpectrumGrid.default().num_slots)
    sites = {o.src_node_id for o in m._oms.values()}
    hops = {(m._oms[lp.oms_sequence[0]].src_node_id, m._oms[lp.oms_sequence[-1]].dst_node_id)
            for lp in m._lightpaths.values() if lp.id.startswith("lp-room")}
    hops |= {(b, a) for a, b in hops}
    hops |= {(a, b) for a, b in itertools.permutations(sites, 2)
             if any(set(slots).difference(*(taken[i] for i in route))
                    for route in simple_routes(m, a, b))}
    seen, edge = {src}, {src}
    while edge:
        edge = {b for a, b in hops if a in edge} - seen
        seen |= edge
    return dst in seen


def check_both_layers(seed):
    rng = random.Random(f"layers{seed}")
    m, sites = full_network(rng)
    src, dst = rng.sample(sites, 2)
    serve(m, "probe", src, dst, gbps=1.0)
    answer = route_service(m, ConstQot(), "probe")
    got, wanted = answer.status is SolverStatus.SOLUTION, reachable(m, src, dst)
    return [] if got == wanted else [
        f"seed {seed} {src}-{dst}, route exists: got {got}, expected {wanted}"]


# ---------------------------------------------------------------- the tests
def test_routes_over_the_lines():
    assert not [p for seed in range(300) for p in check_lines(seed)]


def test_routes_over_both_layers(monkeypatch):
    monkeypatch.setattr(spectrum, "_DEFAULT_NUM_SLOTS", 4)
    assert not [p for seed in range(100) for p in check_both_layers(seed)]


def test_a_planted_fault_is_noticed(monkeypatch):
    """Only the first of several parallel lines is offered, a fault this code once had."""
    real = solvers._oms_between
    monkeypatch.setattr(solvers, "_oms_between", lambda *a, **k: real(*a, **k)[:1])
    assert any(check_lines(seed) for seed in range(20))


if __name__ == "__main__":
    self_check.ENABLED = True
    spectrum._DEFAULT_NUM_SLOTS = 4
    first, last = map(int, sys.argv[1:])
    found = [p for seed in range(first, last) for p in check_lines(seed) + check_both_layers(seed)]
    print("\n".join(found[:20]) or "nothing found")
