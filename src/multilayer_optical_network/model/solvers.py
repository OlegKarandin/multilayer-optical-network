"""Step-4 solvers: routing + disjointness over the optical OMS graph.

Deterministic, pure functions over the NetworkModel. Outcomes are typed
(`SolverStatus`); "no path" / "no disjoint pair" are typed results, never
raised exceptions (CLAUDE.md core design rule).

Routing is over an OMS graph: optical nodes are vertices, each OMS is an edge.
Parallel OMS between the same node pair are distinct routes, so candidate
enumeration walks node-simple-paths and expands the parallel-edge choices per
hop (node-level k-shortest alone would collapse parallel OMS into one route).

Stage 6 assumptions (recorded explicitly, from the inspection roadmap):
- The OMS routing graph is DIRECTED (S6-4): one edge per OMS in its travel
  direction; a bidirectional span is two independent directed OMS/edges, so
  compute_paths(A,B) can never return the B->A OMS and compute_disjoint_paths
  can never return the two directions of one span as a "disjoint" pair.
- Avoidance is layer-agnostic per-OMS-edge pruning, applied twice
  (build_oms_graph and re-threaded through _oms_between) — the design's key
  correctness property; it holds because both filter on the same `forbidden`
  set (see S6-9 below).
- `avoid.assets` intersects the OMS asset set (oms id + fiber/amp/roadm
  elements) PLUS both endpoint nodes, so naming a ROADM id in avoid.assets
  prunes every OMS through it, not just one fiber at that site.
- Enumeration is deterministic: `_oms_between` sorts by (length, id) when
  weight="length", else by id.
- Disjointness keys are namespaced (`phys:`/`node:`/`srlg:`/`rg:`) so
  basis="union" never collides two different kinds of key.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterator, List, Optional, Sequence, Tuple

import networkx as nx

from .network import NetworkModel
from .self_check_ip import checked, path_rules
from .exposure import (
    check_basis_and_level, level_is_significant, oms_routing_assets, path_basis_keys, split_shared_keys,
)


class SolverStatus(str, Enum):
    SOLUTION = "solution"
    NO_SOLUTION = "no_solution"
    PARTIAL = "partial"


@dataclass(frozen=True)
class OmsPath:
    """A route through the optical layer: the optical-node sequence and the
    OMS-id sequence realising it."""
    node_sequence: Tuple[str, ...]
    oms_sequence: Tuple[str, ...]


@dataclass(frozen=True)
class RoutingResult:
    status: SolverStatus
    paths: Tuple[OmsPath, ...] = ()


@dataclass(frozen=True)
class DisjointnessResult:
    status: SolverStatus
    disjoint: bool
    basis: str
    level: str
    path_a: Optional[OmsPath] = None
    path_b: Optional[OmsPath] = None
    shared_assets: Tuple[str, ...] = ()
    shared_groups: Tuple[str, ...] = ()
    # True unless compute_disjoint_paths's search was truncated by EITHER the
    # emission cap or the distinct-node-path cap (_DISJOINT_CANDIDATE_CAP)
    # before it could exhaustively enumerate the candidate space -- see that
    # function's docstring. check_disjointness never searches (it audits two
    # already-given paths), so its results are trivially always exhaustive
    # and it never needs to set this field.
    exhaustive: bool = True
    # False iff `basis` never consults `level` at all (srlg/risk_group always
    # use the coarsest whole-group reading regardless of level's value) -- see
    # exposure.level_is_significant. Lets a caller that reports `level` back
    # (e.g. a violation detail) avoid implying a narrower check ran than
    # actually did.
    level_applied: bool = True


# Cap on *distinct node paths* enumerated for disjoint-pair search — NOT raw
# emissions. Counting emissions let a single node path with many parallel OMS
# flood the window and starve topologically-distinct disjoint routes (false
# NO_SOLUTION). _DISJOINT_EMISSION_CAP is a generous safety bound on total
# candidates (parallels within the capped node paths) to keep the O(n²) pairwise
# scan tractable on pathologically parallel topologies.
_DISJOINT_CANDIDATE_CAP = 32
_DISJOINT_EMISSION_CAP = 1024


def build_oms_graph(model: NetworkModel, forbidden: frozenset = frozenset()) -> nx.MultiDiGraph:
    """Optical nodes as vertices, one *directed* edge per OMS src->dst (carrying
    its id). MultiDiGraph so parallel OMS between the same ordered node pair stay
    distinct AND the two directions of one bidirectional span are separate edges.
    Directed because an OMS carries traffic src->dst only: routing an A->B demand
    must not offer the B->A OMS of the same span (which would both misroute a
    lightpath and let the two directions of one physical span masquerade as a
    disjoint working/protection pair)."""
    g: nx.MultiDiGraph = nx.MultiDiGraph()
    for oms in model.list_oms():
        if oms.id in forbidden:
            continue
        g.add_node(oms.src_node_id)
        g.add_node(oms.dst_node_id)
        g.add_edge(oms.src_node_id, oms.dst_node_id, key=oms.id, oms_id=oms.id)
    return g


def oms_length_km(model: NetworkModel, oms_id: str) -> float:
    """Total fiber length (km) of an OMS — Σ of its constituent fibers' lengths.
    Non-fiber elements (amps, roadms) contribute zero."""
    total = 0.0
    for el in model.get_oms(oms_id).elements:
        try:
            total += model.get_fiber(el).length_km
        except KeyError:
            pass
    return total


_AVOID_KEYS = ("assets", "srlgs", "risk_groups")
_CONSTRAINT_KEYS = ("avoid", "basis", "level", "best_effort")


def _known_keys(what: str, given: object, known: Tuple[str, ...]) -> dict:
    """*given* as a dict, or ValueError. A misspelt key must not read as "no constraint"."""
    if given is None:
        return {}
    if not isinstance(given, dict):
        raise ValueError(f"{what} must be a dict with the keys {known}, got {given!r}")
    unknown = [key for key in given if key not in known]
    if unknown:
        raise ValueError(f"{what}: unknown keys {unknown}; known are {known}")
    return given


def read_avoid(
    model: NetworkModel, avoid: Optional[dict],
) -> Tuple[frozenset, frozenset, frozenset]:
    """The assets, SRLG ids and risk-group ids an `avoid` names. A group the model does not
    have raises ValueError: ignored, a typo would mean "avoid nothing". Assets may be
    unknown, as in a risk group."""
    given = _known_keys("avoid", avoid, _AVOID_KEYS)
    for key, names in given.items():
        if isinstance(names, str):
            raise ValueError(f"avoid: {key!r} must be a list of names, got {names!r}")
    assets, srlgs, risk_groups = (frozenset(given.get(key) or ()) for key in _AVOID_KEYS)
    for kind, names, groups in (("SRLG", srlgs, model.list_srlgs()),
                                ("risk group", risk_groups, model.list_risk_groups())):
        unknown = sorted(names - {g.id for g in groups})
        if unknown:
            raise ValueError(f"avoid: the network has no {kind} named {unknown}")
    return assets, srlgs, risk_groups


def check_constraints(model: NetworkModel, constraints: Optional[dict]) -> dict:
    """*constraints* as a dict, after refusing with ValueError what no solver reads."""
    given = _known_keys("constraints", constraints, _CONSTRAINT_KEYS)
    read_avoid(model, given.get("avoid"))
    check_basis_and_level(given.get("basis", "physical"), given.get("level", "link"))
    return given


def _avoid_sets(
    model: NetworkModel, constraints: Optional[dict],
) -> Tuple[frozenset, frozenset, frozenset]:
    """Extract (avoid_assets, avoid_srlgs, avoid_risk_groups) from a constraints
    dict, folding in `model.failed_assets()`. Missing/empty constraints ->
    avoid_assets is exactly the failed-asset set (still empty on a model with no
    failures, so behavior for the no-failure case is unchanged).

    S6-7 fix (2026-07-24): srlgs and risk_groups are now two distinct namespaces
    (mirrors exposure.py's srlg:/rg: keys) instead of one risk_groups key matching
    both static SRLGs and dynamic RiskGroups — an id collision between the two no
    longer silently expands both.

    Task-9 fix (2026-07-29): routing previously never consulted
    `model.failed_assets()`, so `compute_paths`/`compute_disjoint_paths` could
    hand back a typed SOLUTION that routes straight onto a fiber `inject_failure`
    had already marked dead — the -inf QoT sentinel only bites once QoT is
    computed on the resulting path, not at the routing/graph-search stage. Folding
    failed_assets() into avoid_assets here — the SAME set `forbidden_oms` already
    prunes on — reuses the existing avoid-constraint filtering mechanism instead
    of adding a second, parallel one."""
    assets, srlgs, risk_groups = read_avoid(
        model, check_constraints(model, constraints).get("avoid"))
    return assets | model.failed_assets(), srlgs, risk_groups


def forbidden_oms(
    model: NetworkModel, avoid_assets: frozenset, avoid_srlgs: frozenset,
    avoid_risk_groups: frozenset,
) -> frozenset:
    """OMS ids to prune: an OMS is forbidden if any of its assets (own id,
    fiber/amp/roadm elements, or either endpoint node) is in avoid_assets, or if
    a named SRLG (avoid_srlgs) or RiskGroup (avoid_risk_groups) has a member
    intersecting the OMS's physical asset set. SRLGs and RiskGroups are searched
    separately (S6-7 fix) — an id collision between the two no longer double-matches."""
    if not avoid_assets and not avoid_srlgs and not avoid_risk_groups:
        return frozenset()
    group_members: set = set()
    for g in model.list_srlgs():
        if g.id in avoid_srlgs:
            group_members.update(g.asset_ids)
    for g in model.list_risk_groups():
        if g.id in avoid_risk_groups:
            group_members.update(g.asset_ids)
    bad: set = set()
    for oms in model.list_oms():
        phys = oms_routing_assets(model, oms.id)
        if (phys & avoid_assets) or (phys & group_members):
            bad.add(oms.id)
    return frozenset(bad)


def _oms_between(
    model: NetworkModel, u: str, v: str, *, by_length: bool = False,
    forbidden: frozenset = frozenset(),
) -> List[str]:
    """OMS ids carrying traffic u->v (directed: src_node_id==u, dst_node_id==v),
    ordered deterministically — by (length, id) when *by_length*, else by id.
    Direction-strict so an A->B hop never resolves to the reverse-direction OMS
    of the same span."""
    out = [oms.id for oms in model.list_oms()
           if oms.src_node_id == u and oms.dst_node_id == v and oms.id not in forbidden]
    if by_length:
        return sorted(out, key=lambda o: (oms_length_km(model, o), o))
    return sorted(out)


def _hop_combos(hop_options: Sequence[Sequence[str]], *, diagonal_first: bool) -> Iterator[Tuple[str, ...]]:
    """Yield per-hop OMS-choice combinations for one node path.

    `diagonal_first=False` is plain `itertools.product` odometer order
    (unchanged — this is what `compute_paths`, i.e. `max_node_paths=None`,
    always gets).

    `diagonal_first=True` (only used when a per-node-path emission cap is in
    play, i.e. `compute_disjoint_paths`) first yields the "diagonal" combos
    that pick the SAME parallel index at every hop — index 0 at every hop,
    then index 1 at every hop, ... up to `min(len(opts) for opts in
    hop_options) - 1`. These are the maximally-diverse combinations a
    per-node-path cap must not truncate away: with two parallel OMS per hop
    (e.g. two physically diverse conduits), the two diagonal combos are
    exactly "all conduit A" / "all conduit B" — the one pair that can be
    disjoint from each other when every other combination mixes both
    conduits and so shares SOMETHING with everything. Plain odometer order
    varies the LAST hop fastest, so the "all index 1" diagonal combo is the
    very LAST of the product's combinations — the opposite end from "all
    index 0" — and a per-path cap smaller than the full product falls short
    of it even though it is only 1 of `len(hop_options)` fixed choices away.
    Falls through to standard odometer order (skipping combos already
    yielded as part of the diagonal) for the remainder."""
    if not diagonal_first or not hop_options:
        yield from itertools.product(*hop_options)
        return
    seen: set = set()
    min_parallels = min(len(opts) for opts in hop_options)
    for i in range(min_parallels):
        combo = tuple(opts[i] for opts in hop_options)
        if combo not in seen:
            seen.add(combo)
            yield combo
    for combo in itertools.product(*hop_options):
        if combo in seen:
            continue
        yield combo


def _enumerate_oms_paths(
    model: NetworkModel, src: str, dst: str, k: int, weight: str = "hops",
    forbidden: frozenset = frozenset(), max_node_paths: Optional[int] = None,
    truncation: Optional[dict] = None,
) -> Iterator[OmsPath]:
    """Yield up to `k` OMS-sequence routes src->dst, shortest first, expanding
    parallel OMS per hop. `weight="hops"` (default) orders by segment count;
    `weight="length"` orders by total fiber km (the routing objective for RSA,
    since reachable SNR tracks length). When *max_node_paths* is set, stop after
    that many distinct node paths have been expanded (parallels within them do
    not count toward the limit) — so a highly-parallel earlier node path cannot
    starve topological diversity in the disjoint-pair search.

    S6-5: `weight="length"` is only APPROXIMATELY length-ordered, not a true
    k-shortest-by-km guarantee — the collapsed simple graph gives each hop the
    MINIMUM parallel-OMS length, so node paths are ranked by best-case
    parallel, and hop expansion then emits every parallel per hop in odometer
    order (not re-sorted by realized total length). `solve_rsa` relies on this
    ordering as a heuristic proxy for reachable SNR, not a certified guarantee;
    the first `k` results are not provably shortest-by-fiber-km.

    `truncation`, when passed a dict, is written to (never read) so a caller
    can tell apart "max_node_paths bound the search" (at least one more
    distinct node path existed beyond the cap that was never even considered)
    from "the search ran dry on its own" (every node path was seen; the cap
    just happened not to bind). Written at most once, to key
    "candidate_cap_hit" -- callers should pre-seed it False and treat an
    untouched dict as "cap never bound." compute_disjoint_paths uses this to
    make its `exhaustive` field detect BOTH truncation mechanisms, not just
    the emission cap."""
    g = build_oms_graph(model, forbidden)
    if src not in g or dst not in g or src == dst:
        return
    by_length = weight == "length"
    # Collapse parallels to a simple *directed* graph for node-simple-path
    # enumeration, then re-expand the OMS choices per hop. Directed so node paths
    # respect OMS travel direction. For length weighting, each simple edge carries
    # the *shortest* parallel OMS length between the ordered node pair.
    simple = nx.DiGraph()
    simple.add_nodes_from(g.nodes)
    for u, v in g.edges():
        if by_length:
            # S6-9: min() assumes _oms_between(u, v, forbidden=forbidden) is
            # non-empty for every edge g.edges() yields — true only because `g`
            # (from build_oms_graph) and _oms_between are filtered on the SAME
            # `forbidden` set. If the two filters ever diverge this raises
            # ValueError on an empty min() rather than silently misrouting;
            # that's intentional — a loud failure, not a defensive fallback.
            w = min(oms_length_km(model, o) for o in _oms_between(model, u, v, forbidden=forbidden))
            if simple.has_edge(u, v):
                simple[u][v]["weight"] = min(simple[u][v]["weight"], w)
            else:
                simple.add_edge(u, v, weight=w)
        else:
            simple.add_edge(u, v)
    # When max_node_paths bounds the number of distinct node paths considered
    # (compute_disjoint_paths' case), also cap emissions PER node path at an
    # even share of the total budget k -- otherwise a single node path with
    # many parallel OMS (emissions exponential in hop count) can alone
    # consume the entire k-emission window before a later, topologically
    # distinct node path (e.g. a fully node-disjoint bypass) is ever reached,
    # silently starving disjoint-pair search. compute_paths (max_node_paths
    # is None) is unaffected: per_path_cap falls back to k, identical to
    # today's behavior.
    per_path_cap = max(1, k // max_node_paths) if max_node_paths is not None else k
    # The per-path cap above closes the "one parallel-heavy node path starves
    # a distinct bypass node path" bug, but on its own reintroduces a
    # narrower instance of the SAME wrong-answer class: within a single
    # (possibly the ONLY) node path, plain odometer order can put that node
    # path's own most-diverse combinations — e.g. the two SRLG-pure "all
    # conduit A" / "all conduit B" combos in a working/protection-over-
    # diverse-conduits topology — near opposite ends of the enumeration, so a
    # cap smaller than the full product truncates one away even when the
    # global budget k has room to spare. diagonal_first reorders emission
    # WITHIN a node path (not across node paths, and not the per_path_cap
    # value itself) so those extremes are seen first regardless of cap size.
    # Gated on max_node_paths is not None so compute_paths (which always
    # passes max_node_paths=None) gets diagonal_first=False and therefore
    # plain itertools.product order, unchanged from before this fix.
    diagonal_first = max_node_paths is not None

    emitted = 0
    node_paths = nx.shortest_simple_paths(
        simple, src, dst, weight="weight" if by_length else None)
    node_paths_seen = 0
    # Node paths whose _hop_combos iterator hit the per_path_cap before
    # running dry, in the order their node path was first seen. Parked
    # (node_path, iterator) pairs, not discarded -- the second pass below
    # resumes each generator exactly where it stopped (no re-emission, no
    # restart) once every node path has had its fair first share. This is
    # what closes the index-misaligned regression: diagonal_first only
    # reorders emission WITHIN a node path's product so INDEX-aligned
    # extremes (same parallel index at every hop) surface early; when
    # parallel ordering is not index-aligned across hops (e.g. weight="length"
    # sorting by physical fiber length rather than a fixed plane/SRLG index),
    # the genuinely disjoint pair is some other, non-diagonal combo that can
    # still sit past per_path_cap in a single node path's own enumeration --
    # draining the SAME iterator further (not re-deriving one) is the only
    # way to reach it without re-emitting what was already yielded.
    parked: List[Tuple[Tuple[str, ...], Iterator[Tuple[str, ...]]]] = []
    # nx.shortest_simple_paths is a generator function: its body -- including
    # the NetworkXNoPath-raising internal call -- does not execute until the
    # first next(), so wrapping only its CONSTRUCTION above can never catch
    # it. The try/except must wrap the iteration itself.
    try:
        for node_path in node_paths:
            if emitted >= k:
                return
            if max_node_paths is not None and node_paths_seen >= max_node_paths:
                # We only reach here because the `for` loop already pulled
                # THIS node_path from `node_paths` before the cap check ran --
                # its mere existence proves at least one more distinct node
                # path sat beyond the cap, unconsidered. That's exactly the
                # "truncated, not exhausted" signal a caller needs.
                if truncation is not None:
                    truncation["candidate_cap_hit"] = True
                # Stop considering NEW node paths, but still fall through to
                # the resumption pass below for node paths already parked.
                break
            node_paths_seen += 1
            hop_options = [_oms_between(model, u, v, by_length=by_length, forbidden=forbidden)
                           for u, v in zip(node_path, node_path[1:])]
            combo_iter = _hop_combos(hop_options, diagonal_first=diagonal_first)
            emitted_this_path = 0
            for combo in combo_iter:
                yield OmsPath(node_sequence=tuple(node_path), oms_sequence=tuple(combo))
                emitted += 1
                emitted_this_path += 1
                if emitted >= k:
                    return
                if emitted_this_path >= per_path_cap:
                    # First pass respects the per-path cap unconditionally
                    # (preserves the original Task-8 property: one highly-
                    # parallel node path cannot consume the whole budget
                    # before other node paths are considered). Park the
                    # live iterator rather than dropping it -- it may not be
                    # exhausted, and the resumption pass below may still have
                    # global budget to drain it further. compute_paths
                    # (max_node_paths is None) never reaches this branch:
                    # per_path_cap == k there, so `emitted >= k` above always
                    # fires first and returns -- `parked` stays empty and this
                    # function's behaviour is byte-for-byte unchanged.
                    parked.append((tuple(node_path), combo_iter))
                    break
    except nx.NetworkXNoPath:
        pass

    # Second pass: only reachable with something parked, which only happens
    # when max_node_paths is not None (see comment above) -- so this is a
    # no-op, zero-overhead for compute_paths. Resume every parked node path's
    # own iterator ROUND-ROBIN -- one next() per still-live iterator per
    # sweep, in first-parked order -- continuing until every iterator is
    # exhausted or the global budget k is hit.
    #
    # Third-round-review fix: an earlier version of this resumption drained
    # each parked iterator SEQUENTIALLY (parked[0] fully to exhaustion or
    # budget-out, THEN parked[1], ...). That reintroduced the same
    # wrong-answer bug class a third time with no fairness discipline: a
    # single early, combo-rich parked node path (e.g. a "trunk" route sorting
    # first with a large parallel product) could consume ALL remaining
    # budget during its own drain, starving every LATER parked node path's
    # resumption completely -- even when total emissions were far under k and
    # a genuinely disjoint pair sat in the starved node path, past its own
    # per_path_cap share. Round-robin gives each still-live parked iterator
    # one emission per sweep, so no single node path can monopolize the
    # resumption budget at another's expense; a node path is only dropped
    # from rotation once ITS OWN iterator is exhausted (StopIteration), never
    # because a sibling iterator used up the shared budget first.
    live = list(parked)
    while live and emitted < k:
        still_live: List[Tuple[Tuple[str, ...], Iterator[Tuple[str, ...]]]] = []
        for node_path, combo_iter in live:
            if emitted >= k:
                break
            try:
                combo = next(combo_iter)
            except StopIteration:
                continue
            yield OmsPath(node_sequence=node_path, oms_sequence=tuple(combo))
            emitted += 1
            still_live.append((node_path, combo_iter))
        live = still_live


@checked(path_rules)
def compute_paths(
    model: NetworkModel, src: str, dst: str, k: int,
    constraints: Optional[dict] = None, weight: str = "hops",
) -> RoutingResult:
    """k-shortest OMS routes src->dst (`weight` ∈ {"hops", "length"}). No route
    -> typed NO_SOLUTION. Assets in `model.failed_assets()` are automatically
    excluded from the search graph, on top of any explicit `constraints["avoid"]`
    (see `_avoid_sets`) -- a route this call would have returned before an
    `inject_failure` may no longer appear."""
    avoid_assets, avoid_srlgs, avoid_rgs = _avoid_sets(model, constraints)
    forbidden = forbidden_oms(model, avoid_assets, avoid_srlgs, avoid_rgs)
    paths = tuple(_enumerate_oms_paths(model, src, dst, k, weight=weight, forbidden=forbidden))
    if not paths:
        return RoutingResult(status=SolverStatus.NO_SOLUTION, paths=())
    return RoutingResult(status=SolverStatus.SOLUTION, paths=paths)


def _node_sequence(model: NetworkModel, oms_sequence: Sequence[str]) -> Tuple[str, ...]:
    """Best-effort node sequence for an OMS-sequence by chaining endpoints."""
    nodes: List[str] = []
    for oms_id in oms_sequence:
        oms = model.get_oms(oms_id)
        if not nodes:
            nodes = [oms.src_node_id, oms.dst_node_id]
        elif oms.src_node_id == nodes[-1]:
            nodes.append(oms.dst_node_id)
        elif oms.dst_node_id == nodes[-1]:
            nodes.append(oms.src_node_id)
        else:
            nodes.extend([oms.src_node_id, oms.dst_node_id])
    return tuple(nodes)


def check_disjointness(
    model: NetworkModel,
    path_a: Sequence[str],
    path_b: Sequence[str],
    basis: str,
    level: str,
    *,
    endpoints_a: "tuple[str, str] | None" = None,
    endpoints_b: "tuple[str, str] | None" = None,
    names_a: frozenset = frozenset(),
    names_b: frozenset = frozenset(),
) -> DisjointnessResult:
    """Audit whether two existing OMS-sequence paths are disjoint under a named
    basis/level. Returns shared assets/groups when they are not. Always a
    SOLUTION (the audit computed an answer); `disjoint` carries the verdict.

    `endpoints_a`/`endpoints_b`, when given as (src_node, dst_node), are passed
    through to path_basis_keys VERBATIM instead of letting each path infer its
    own endpoint exclusions positionally from its own oms_sequence[0]/[-1].
    Positional inference is only correct when a path's OMS-sequence happens to
    be laid out starting exactly at its true demand source and ending exactly
    at its true demand destination; a caller that has the true endpoints
    on hand (e.g. a service's src_router/dst_router resolved to optical nodes)
    should pass them explicitly -- mirrors multilayer_disjoint.placement_
    footprint_keys/disjoint_pairs' `endpoints` kwarg, the fix for the identical
    mechanism in the layered engine. Omitted (None), the prior positional-
    inference behavior is preserved for callers with no service/demand context
    (e.g. the raw MCP audit tool given two arbitrary OMS-sequences).

    `names_a`/`names_b`: ids of the lightpaths and IP links each path rides, so that a
    group naming one of them counts (see path_basis_keys). An OMS-sequence alone cannot
    show them."""
    keys_a = path_basis_keys(model, tuple(path_a), basis=basis, level=level,
                             endpoints=endpoints_a, names=names_a)
    keys_b = path_basis_keys(model, tuple(path_b), basis=basis, level=level,
                             endpoints=endpoints_b, names=names_b)
    shared = keys_a & keys_b
    shared_assets, shared_groups = split_shared_keys(shared)
    return DisjointnessResult(
        status=SolverStatus.SOLUTION,
        disjoint=not shared,
        basis=basis,
        level=level,
        path_a=OmsPath(_node_sequence(model, path_a), tuple(path_a)),
        path_b=OmsPath(_node_sequence(model, path_b), tuple(path_b)),
        shared_assets=shared_assets,
        shared_groups=shared_groups,
        level_applied=level_is_significant(basis),
    )


def _keyed_candidates(model, src, dst, basis, level, weight, constraints):
    """Candidate routes for a disjoint-pair search, each with its comparison keys, and
    whether the enumeration was exhaustive (no cap bound it)."""
    avoid_assets, avoid_srlgs, avoid_rgs = _avoid_sets(model, constraints)
    forbidden = forbidden_oms(model, avoid_assets, avoid_srlgs, avoid_rgs)
    truncation = {"candidate_cap_hit": False}
    cands = list(_enumerate_oms_paths(model, src, dst, _DISJOINT_EMISSION_CAP,
                                      weight=weight, forbidden=forbidden,
                                      max_node_paths=_DISJOINT_CANDIDATE_CAP,
                                      truncation=truncation))
    exhaustive = (len(cands) < _DISJOINT_EMISSION_CAP
                 and not truncation["candidate_cap_hit"])
    return [(p, path_basis_keys(model, p.oms_sequence, basis=basis, level=level))
            for p in cands], exhaustive


def iter_path_pairs(
    model: NetworkModel, src: str, dst: str, basis: str, level: str,
    best_effort: bool = False, weight: str = "hops",
    constraints: Optional[dict] = None,
    usable: Callable[[OmsPath], bool] = lambda path: True,
) -> Iterator[Tuple[OmsPath, OmsPath]]:
    """Every disjoint pair among the `usable` candidate routes, in the order
    compute_disjoint_paths considers them; with `best_effort`, then the overlapping
    pairs, fewest shared keys first. For a caller that may have to reject a pair (no
    wavelength, say) and try the next."""
    candidates, _ = _keyed_candidates(model, src, dst, basis, level, weight, constraints)
    keyed = [(p, keys) for p, keys in candidates if usable(p)]
    overlapping = []
    for (pa, ka), (pb, kb) in itertools.combinations(keyed, 2):
        shared = ka & kb
        if not shared:
            yield pa, pb
        elif best_effort:
            overlapping.append((len(shared), pa, pb))
    for _, pa, pb in sorted(overlapping, key=lambda t: t[0]):
        yield pa, pb


@checked(path_rules)
def compute_disjoint_paths(
    model: NetworkModel, src: str, dst: str,
    basis: str, level: str, best_effort: bool = False, weight: str = "hops",
    constraints: Optional[dict] = None,
) -> DisjointnessResult:
    """Find a disjoint pair src->dst under a basis/level. Returns the first
    fully-disjoint pair as SOLUTION; with best_effort=True returns the
    minimum-overlap pair as PARTIAL when no fully-disjoint pair exists; with
    best_effort=False and none disjoint, NO_SOLUTION. `weight` ∈ {"hops",
    "length"} orders candidate routes. Assets in `model.failed_assets()` are
    automatically excluded from the search graph, on top of any explicit
    `constraints["avoid"]` (see `_avoid_sets`).

    S6-8: "minimum-overlap" (best_effort) minimizes the COUNT of shared
    namespaced keys (`len(shared)`), not physical severity — one shared SRLG
    (1 key) ranks better than two shared amps (2 keys) regardless of how many
    correlated physical assets the SRLG actually covers. Documented rather than
    weighted by asset count: the cap-32 candidate window (_DISJOINT_CANDIDATE_CAP)
    already makes an exact severity ranking unreliable, so a naive weighting
    would be false precision.

    Caveat: NO_SOLUTION does not always mean "proven infeasible." When the
    candidate space exceeds `_DISJOINT_EMISSION_CAP`/`_DISJOINT_CANDIDATE_CAP`,
    the search is truncated before it can exhaustively rule out a disjoint
    pair, and a truncated search returns the same NO_SOLUTION as a proven one.
    On a very large or highly-parallel topology, a NO_SOLUTION result should
    not be read as full-confidence proof that no disjoint pair exists. The
    result's `exhaustive` field detects truncation via EITHER cap: it is False
    when total candidate emissions hit `_DISJOINT_EMISSION_CAP`, and also False
    when `_DISJOINT_CANDIDATE_CAP` (the distinct-node-path cap) cut the search
    off with at least one more, never-considered node path beyond it (see
    `_enumerate_oms_paths`'s `truncation` param). `exhaustive=True` means
    neither cap bound the search."""
    keyed, exhaustive = _keyed_candidates(model, src, dst, basis, level, weight,
                                          constraints)

    best: Optional[Tuple[OmsPath, OmsPath, frozenset]] = None
    best_overlap = None
    for i in range(len(keyed)):
        for j in range(i + 1, len(keyed)):
            (pa, ka), (pb, kb) = keyed[i], keyed[j]
            shared = ka & kb
            if not shared:
                return DisjointnessResult(
                    status=SolverStatus.SOLUTION, disjoint=True,
                    basis=basis, level=level, path_a=pa, path_b=pb,
                    exhaustive=exhaustive, level_applied=level_is_significant(basis),
                )
            if best is None or len(shared) < best_overlap:
                best = (pa, pb, shared)
                best_overlap = len(shared)

    if best_effort and best is not None:
        pa, pb, shared = best
        shared_assets, shared_groups = split_shared_keys(shared)
        return DisjointnessResult(
            status=SolverStatus.PARTIAL, disjoint=False,
            basis=basis, level=level, path_a=pa, path_b=pb,
            shared_assets=shared_assets, shared_groups=shared_groups,
            exhaustive=exhaustive, level_applied=level_is_significant(basis),
        )
    return DisjointnessResult(
        status=SolverStatus.NO_SOLUTION, disjoint=False,
        basis=basis, level=level, exhaustive=exhaustive,
        level_applied=level_is_significant(basis),
    )
