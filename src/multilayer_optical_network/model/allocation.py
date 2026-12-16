"""solve_rsa + solve_allocation — routing+spectrum and greenfield allocation.

Both follow the route-first / mode-from-SNR contract: route by total fiber
length, evaluate GSNR on that path via the GNPy adapter (through the
`QotEvaluator` seam), and accept iff at least one mode is feasible — the
delivered mode is the highest-bitrate one the GSNR supports, gated on the worse
of the two directions. GSNR depends on a mode only through its symbol rate and roll-off,
so one QoT call per direction and symbol rate suffices.

Outcomes are typed (`solution`/`partial`/`no_solution`); resource exhaustion is
a typed result, never an exception.

`solve_rsa` stays on the flat OMS graph (spectrum-slot assignment). `solve_allocation`
is rebased onto the LAYERED engine (`build_layered_graph`/`place_demands`) so it can
groom demands onto surviving lightpaths' residual capacity, consuming across demands
by synthesizing a Service per demand on a clone and committing it through the real
`objective.apply_candidate` machinery.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable, Dict, List, Optional, Protocol, Sequence, Tuple

from .assets import Direction
from .ip_assets import Service
from .network import NetworkModel
from .plan import apply_op, RerouteService
from .qot import QoTState
from .self_check_ip import allocation_rules, checked, rsa_rules
from .solvers import (
    OmsPath, SolverStatus, check_constraints, compute_paths, iter_path_pairs,
)
from .validate import Violation
from .spectrum import (
    SpectrumGrid, build_spectrum_state, first_fit_slot, occupied_along, reserve,
    FillPolicy,
)
from .multilayer_graph import build_layered_graph, NewLightpathRun, Placement
from .multilayer_disjoint import search_pairs
from .placement_common import _forbidden_assets, _lever, _status, _harvest_placements
from . import objective as _objective
from ..gnpy_adapter.loading import Channel, LoadingState
from ..gnpy_adapter.adapter import compute_qot, harvest_qot, harvest_cache_key
from ..gnpy_adapter.composition import (
    DEFAULT_TX_OSNR_DB, MAX_COMPOSED_HOPS, compose_gsnr_db, endpoint_noise_lin,
    increment_key,
)
from ..gnpy_adapter.translate import reverse_oms_sequence

# Candidate routes considered per demand when searching for a feasible placement.
_ROUTE_CAP = 8


def _one_signal(model: NetworkModel, loading: LoadingState) -> bool:
    """Whether all channels look alike on the line. Only then does one propagation tell the
    GSNR of every slot: with mixed symbol rates each channel sees other neighbours."""
    return len({model.modes.get(mode_id).signal
                for mode_id in {c.mode_id for c in loading.channels}}) == 1


class QotEvaluator(Protocol):
    """Seam the solvers reach QoT through — the adapter is the only thing that
    talks to GNPy. `make_adapter_evaluator` builds the real one; tests may pass
    a deterministic fake."""
    def __call__(
        self, *, oms_sequence: Tuple[str, ...], direction: Direction,
        mode_id: str, loading: LoadingState,
    ) -> QoTState: ...


class AdapterEvaluator:
    """A QotEvaluator bound to the real GNPy adapter + a results store. An optional
    `cache` (QoTCache) memoizes propagation across calls — content-addressed, so it
    is safe to share one cache across a whole solve/settle run.

    An optional `harvest_cache` (HarvestCache) additionally detects FULL-policy's
    full-grid probe loading (every grid slot lit) and routes it through
    `harvest_qot` instead of `compute_qot`: one propagation harvests every
    carrier's GSNR, so the many probe-slot calls FillPolicy.FULL makes across a
    solve/settle run collapse into one propagation per `harvest_cache_key` —
    `(mode_id, path physical fingerprint)` — instead of one per probe. Neither
    the oms_sequence nor the direction is in that key, so physically identical
    element chains (a symmetric span's two directions; two identical parallel
    paths) share one propagation. Any non-full (subset/ACTUAL) loading falls
    through to today's per-call `compute_qot` path unchanged.

    An optional `increment_cache` (IncrementCache) additionally captures, on
    every real harvest this evaluator performs, each traversed OMS's own
    `1/gsnr_lin` contribution (`gnpy_adapter/composition.py`) — cheap piggyback
    on a propagation that already has to walk every element. `compose_gsnr`
    reads that table to answer a FUTURE (path, direction, mode, slot) question
    without a fresh propagation, whenever every OMS on that path already has a
    calibrated entry (see its own docstring for the full set of safety gates).
    `None` (the default, matching `cache`/`harvest_cache`) disables composition
    entirely — `compose_gsnr` then always returns `None` and `_best_feasible_mode`
    falls through to today's exact-propagation behaviour unconditionally."""

    def __init__(self, model, store, *, cache=None, harvest_cache=None,
                 increment_cache=None) -> None:
        self._model = model
        self._store = store
        self._cache = cache
        self._harvest_cache = harvest_cache
        self._increments = increment_cache
        self._grid = SpectrumGrid.default()

    def __call__(self, *, oms_sequence, direction, mode_id, loading):
        if self._harvest_cache is not None:
            try:
                slots = {self._grid.slot_of(c.center_freq_hz) for c in loading.channels}
            except ValueError:
                slots = None                      # off-grid channel -> normal path
            if (slots is not None and len(slots) == self._grid.num_slots
                    and _one_signal(self._model, loading)):
                key = harvest_cache_key(self._model, tuple(oms_sequence), direction,
                                        mode_id)
                vec = self._harvest_cache.get(key)
                if vec is None:
                    if self._increments is not None:
                        # Piggyback the composition capture on this same
                        # propagation -- every OMS this harvest walks gets its
                        # own increment entry cached for FUTURE (possibly
                        # entirely different) paths to compose from.
                        vec, increments = harvest_qot(
                            self._model, tuple(oms_sequence), direction, mode_id,
                            loading, capture_increments=True)
                        for oms_id, inc in increments.items():
                            self._increments.put(
                                increment_key(self._model, oms_id, mode_id), inc)
                    else:
                        vec = harvest_qot(self._model, tuple(oms_sequence), direction,
                                          mode_id, loading)
                    self._harvest_cache.put(key, vec)
                # probe = the channel compute_qot would pick when no center_freq_hz
                # is given (first mode_id match = channels[0] under FULL, which
                # prepends the probe) -- same selection rule as compute_qot's.
                probe = next((c for c in loading.channels if c.mode_id == mode_id), None)
                if probe is None:
                    raise ValueError(
                        f"loading does not include a channel for mode {mode_id!r}"
                    )
                probe_slot = self._grid.slot_of(probe.center_freq_hz)
                if probe_slot in vec:
                    return vec[probe_slot]
                # The probe's own slot is one an amp/ROADM band-edge filter demuxed
                # out of the harvest (harvest_qot's dict is not guaranteed complete
                # -- e.g. this repo's grid/amp-band config always drops the topmost
                # slot). Fall back to compute_qot for this one call rather than
                # raising a KeyError; compute_qot has this same underlying
                # band-edge limitation for such a probe, so this does not
                # introduce new incorrect behavior.
        state, _ = compute_qot(
            model=self._model, store=self._store, oms_sequence=tuple(oms_sequence),
            direction=direction, mode_id=mode_id, loading=loading,
            cache=self._cache,
        )
        return state

    def compose_gsnr(self, oms_sequence, direction, mode_id, slot):
        """Composed GSNR (dB) for one direction at grid *slot*, or `None` when
        composition is unavailable or unsafe. Returning `None` is always
        correct -- the caller (`_composed_worse_direction`) falls through to an
        exact propagation, which is today's behaviour.

        *oms_sequence* is always the FORWARD-defined sequence (mirrors
        `compute_qot`'s own contract: one `oms_sequence` argument, `direction`
        picks the leg). Under BACKWARD, the REVERSE OMS chain (S4-2/S4-3) is
        walked to look up per-OMS increments -- `seq`, never the forward chain
        read in reverse order, which would silently sum the WRONG (forward)
        amp chain's noise for a backward query. `endpoint_noise_lin`, however,
        is called with the ORIGINAL *oms_sequence* + *direction*, NOT `seq`:
        `endpoint_noise_lin`'s own `_terminal_roadm_ids` helper does its OWN
        BACKWARD resolution internally, so it needs the original, not the
        pre-reversed, sequence as input. Passing `seq` instead would happen to
        produce the SAME numeric endpoint term either way -- the terminal-ROADM
        sum is order-independent over the unordered {add, drop} pair
        (`composition.py`'s `for rid in (add_id, drop_id): penalties += ...`),
        and `reverse_oms_sequence` is a true involution, so double-reversing
        recovers the same unordered pair with the add/drop labels merely
        swapped, which the sum doesn't distinguish -- so this is NOT a
        numeric-correctness requirement. It is chosen because it (a) mirrors
        `adapter._propagate_loading`'s own capture path exactly, which calls
        `endpoint_noise_lin` with its own `oms_sequence` parameter, never its
        locally-resolved `rev_seq`, and (b) avoids a second, redundant
        `reverse_oms_sequence` call that would double the surface for hitting
        that function's `ValueError` on a topology with ambiguous
        parallel-route pairing on the reverse chain's own siblings."""
        if self._increments is None:
            return None
        seq = oms_sequence
        if direction is Direction.BACKWARD:
            seq = reverse_oms_sequence(self._model, tuple(oms_sequence))
            if seq is None:
                return None          # unpaired reverse: let compute_qot raise
        if len(seq) > MAX_COMPOSED_HOPS:
            return None              # past where the error bound was MEASURED
        parts = []
        for oms_id in seq:
            vec = self._increments.get(increment_key(self._model, oms_id, mode_id))
            if vec is None or slot not in vec:
                return None          # uncalibrated OMS -- never guess
            parts.append(vec[slot])
        mode = self._model.modes.get(mode_id)
        # Composition has no live SI to read tx_osnr off (that's the whole point
        # of avoiding a propagation) -- DEFAULT_TX_OSNR_DB is the SAME 35 dB
        # fallback `translate.build_si_for_loading` itself uses when nothing
        # overrides it, matching what a real propagation of this path actually
        # carries. NEVER `synthesize.SI_TX_OSNR_DB` (40, the equipment SI
        # block's declared value): no real propagation in this adapter uses it
        # -- see `gnpy_adapter/composition.py`'s `endpoint_noise_lin` docstring.
        endp = endpoint_noise_lin(
            self._model, oms_sequence, direction,
            baud_rate=mode.symbol_rate_baud, tx_osnr_db=DEFAULT_TX_OSNR_DB)
        return compose_gsnr_db(parts, endp, slot)


def make_adapter_evaluator(model, store, *, cache=None, harvest_cache=None,
                           increment_cache=None) -> QotEvaluator:
    """Build the real `AdapterEvaluator` bound to *model*/*store* — see that
    class's docstring for what `cache`/`harvest_cache`/`increment_cache` each
    do. Kept as a function (rather than exposing the class directly) so a
    caller's `make_adapter_evaluator(...)` call sites need no changes when the
    evaluator's construction grows another optional cache in the future."""
    return AdapterEvaluator(model, store, cache=cache, harvest_cache=harvest_cache,
                            increment_cache=increment_cache)


# ----------------------------------------------------------------- result types

@dataclass(frozen=True)
class SpectrumAssignment:
    oms_path: OmsPath
    slot_index: int
    center_freq_hz: float
    mode_id: str
    gsnr_db: float


@dataclass(frozen=True)
class DemandPlacement:
    demand_id: str
    working: SpectrumAssignment
    protection: Optional[SpectrumAssignment] = None


@dataclass(frozen=True)
class PlacementResult:
    status: SolverStatus
    placements: Tuple[DemandPlacement, ...] = ()
    unplaced: Tuple[Tuple[str, str], ...] = ()  # (demand_id, reason)


# solve_rsa's result shape (flat, slot-based).
RSAResult = PlacementResult


# solve_allocation's result shape (layered, Placement-based). A groomed leg reuses
# an existing lightpath (no transponder, no new spectrum); a new leg lights one.
# The slot-based SpectrumAssignment cannot represent reuse, so allocation gets its
# own Placement-shaped result rather than aliasing PlacementResult.
@dataclass(frozen=True)
class AllocationPlacement:
    demand_id: str
    lever: str                                     # restoration._lever(working placement)
    reused_lightpaths: Tuple[str, ...]
    new_lightpaths: Tuple[NewLightpathRun, ...]
    protection_reused: Tuple[str, ...] = ()        # protected demands only
    protection_new: Tuple[NewLightpathRun, ...] = ()
    # What the working path carries of the demand, and what is missing. Both count a new
    # lightpath that turned out infeasible (named in AllocationResult.violations) as
    # carrying nothing.
    restored_gbps: float = 0.0
    shortfall_gbps: float = 0.0
    protection_shortfall_gbps: float = 0.0         # the same for the protection path


@dataclass(frozen=True)
class AllocationResult:
    status: SolverStatus
    placements: Tuple[AllocationPlacement, ...] = ()
    unplaced: Tuple[Tuple[str, str], ...] = ()     # (demand_id, reason)
    # Task A6: objective.verify_and_reseed's post-accept exact-vs-composed
    # watchdog findings, collected across every demand's accepted placement(s)
    # in _pack. Typed (never silently dropped -- CLAUDE.md's "all tool
    # results are structured" rule), almost always empty: it only carries an
    # entry when a composed run's measured error exceeds
    # composition.COMPOSITION_ERROR_BOUND_DB.
    violations: Tuple[Violation, ...] = ()


# ----------------------------------------------------------------- core placement

def _build_loading(
    grid: SpectrumGrid, state: Dict[str, int], oms_sequence: Tuple[str, ...],
    probe_slot: int, ref_mode_id: str,
    fill_policy: FillPolicy = FillPolicy.FULL,
) -> LoadingState:
    """Probe channel at *probe_slot* plus its WDM neighbors (which set NLI). Probe
    goes first so the adapter identifies it. Callers pass the noisiest mode of the registry
    as *ref_mode_id*: what is lit later may be that, and `_best_feasible_mode` replaces the
    probe's by each signal it tests.

    Under ``ACTUAL`` the neighbors are the channels already lit on the path's OMS
    (a subset of the eventual load). Under ``FULL`` every other grid slot is lit,
    regardless of occupancy, so the probe sees the worst-case fully-loaded comb —
    the mode chosen then stays feasible as the network fills (see FillPolicy)."""
    if fill_policy is FillPolicy.FULL:
        def include(s):
            return True                       # every non-probe slot
    else:
        occ = occupied_along(state, oms_sequence)
        def include(s):
            return bool((occ >> s) & 1)       # only lit slots
    probe = Channel(grid.freq(probe_slot), grid.spacing_hz, None, ref_mode_id)
    neighbors = tuple(
        Channel(grid.freq(s), grid.spacing_hz, None, ref_mode_id)
        for s in range(grid.num_slots)
        if s != probe_slot and include(s)
    )
    return LoadingState((probe,) + neighbors)


def _composed_worse_direction(
    model: NetworkModel, qot: QotEvaluator, oms_sequence: Tuple[str, ...],
    loading: Optional[LoadingState], ref_mode_id: str,
) -> Optional[float]:
    """Attempt `_best_feasible_mode`'s worse-direction GSNR question by
    composition, or `None` when composition cannot answer it — never a partial
    answer. Mirrors `AdapterEvaluator.__call__`'s own FULL-comb detection
    (`len(slots) == grid.num_slots`) so a subset (ACTUAL-policy) loading never
    reaches composition, and finds the probe slot the same way `compute_qot`'s
    mode_id fallback does (the first channel matching *ref_mode_id*).

    `qot` need not be an `AdapterEvaluator` — every test fake in the suite
    lacks `compose_gsnr` entirely, and `getattr(..., None)` treats that exactly
    like composition being unavailable."""
    compose = getattr(qot, "compose_gsnr", None)
    if compose is None or loading is None:
        return None
    grid = SpectrumGrid.default()
    try:
        slots = {grid.slot_of(c.center_freq_hz) for c in loading.channels}
    except ValueError:
        return None                           # off-grid channel -> not a full comb
    if len(slots) != grid.num_slots or not _one_signal(model, loading):
        return None                           # ACTUAL/subset/mixed: table is meaningless
    probe = next((c for c in loading.channels if c.mode_id == ref_mode_id), None)
    if probe is None:
        return None
    slot = grid.slot_of(probe.center_freq_hz)
    values = []
    for d in (Direction.FORWARD, Direction.BACKWARD):
        v = compose(oms_sequence, d, ref_mode_id, slot)
        if v is None:
            return None                       # either direction unsafe -> no partial answer
        values.append(v)
    return min(values)


def _best_feasible_mode(
    model: NetworkModel, qot: QotEvaluator, oms_sequence: Tuple[str, ...],
    loading: LoadingState,
):
    """Worse-direction GSNR -> highest-bitrate mode under threshold (or None). Each signal
    of the registry is measured once, as the first channel of *loading* among the others.

    Prefers COMPOSITION (summing cached per-OMS 1/gsnr_lin increments) over
    propagation when every gate below is satisfied, because propagation dominates
    this workload: ~16 propagations per service at ~41 ms each, 75% of a cold
    restoration loop (docs/2026-08-20-allocation-qot-performance-findings.md).
    Composition is optimistic by a MEASURED bound, and `model.design_margin_db`
    is what makes selecting from it safe -- see composition.COMPOSITION_ERROR_BOUND_DB.

    Falls through to exact propagation whenever composition is not clearly safe:
      * the loading is not a full comb (FillPolicy.ACTUAL -- increments are
        loading-dependent and the table is meaningless),
      * any OMS on the path has no calibrated increment for this slot,
      * the path is longer than the range the error bound was measured over,
      * a leg has no paired reverse OMS,
      * `qot` has no `compose_gsnr` at all (every test fake).
    Each of those returns today's exact answer, so the fall-through path is never
    a behaviour change.

    Returns `(mode_or_None, gsnr, composed: bool)` -- the 3rd element is True
    iff `gsnr` came from `_composed_worse_direction` (never a partial mix of
    composed-and-exact; that helper itself only returns non-None when BOTH
    directions composed cleanly). Callers that mint a `NewLightpathRun`
    (multilayer_graph.place_demands) thread this straight into
    `NewLightpathRun.gsnr_estimated` (Task A6), which `objective.
    verify_and_reseed` later reads to decide whether a run needs an exact
    re-propagation before it is trusted for the stored/persisted margin."""
    best = None
    for ref in model.modes.signals():
        probing = None if loading is None else LoadingState(
            (replace(loading.channels[0], mode_id=ref.id), *loading.channels[1:]))
        composed = _composed_worse_direction(model, qot, oms_sequence, probing, ref.id)
        gsnr = composed if composed is not None else min(
            qot(oms_sequence=oms_sequence, direction=d,
                mode_id=ref.id, loading=probing).gsnr_db
            for d in (Direction.FORWARD, Direction.BACKWARD)
        )
        feasible = [m for m in model.modes.list() if m.signal == ref.signal
                    and m.required_gsnr_db + model.design_margin_db <= gsnr]
        mode = max(feasible, key=lambda m: m.bitrate_gbps, default=None)
        if best is None or mode is not None and (
                best[0] is None or mode.bitrate_gbps > best[0].bitrate_gbps):
            best = mode, gsnr, composed is not None
    return best


def _assign_on_route(
    model: NetworkModel, qot: QotEvaluator, route: OmsPath,
    state: Dict[str, int], grid: SpectrumGrid, ref_mode_id: str,
    require_gbps: Optional[float],
    fill_policy: FillPolicy = FillPolicy.FULL,
) -> Optional[SpectrumAssignment]:
    """First-fit slot on *route* + the best feasible mode meeting *require_gbps*
    (if any). Does not mutate *state*."""
    slot = first_fit_slot(state, route.oms_sequence, grid)
    if slot is None:
        return None
    loading = _build_loading(grid, state, route.oms_sequence, slot, ref_mode_id,
                             fill_policy)
    # solve_rsa's flat SpectrumAssignment has no gsnr_estimated field (only
    # NewLightpathRun, solve_allocation's shape, does -- see Task A6) --
    # composed-vs-exact is discarded here, not threaded anywhere.
    mode, gsnr, _composed = _best_feasible_mode(
        model, qot, route.oms_sequence, loading)
    if mode is None:
        return None
    if require_gbps is not None and mode.bitrate_gbps < require_gbps:
        return None
    return SpectrumAssignment(
        oms_path=route, slot_index=slot, center_freq_hz=grid.freq(slot),
        mode_id=mode.id, gsnr_db=gsnr,
    )


def _place_unprotected(
    model, qot, src, dst, state, grid, ref_mode_id, require_gbps,
    fill_policy: FillPolicy = FillPolicy.FULL,
    constraints: Optional[dict] = None,
) -> Optional[SpectrumAssignment]:
    """Among the candidate routes (length-ordered), choose the feasible
    assignment with the lowest slot index — spreading demands across disjoint
    routes at low slots rather than packing higher slots onto one route, which
    keeps total spectrum usage down. Ties keep the shorter (earlier) route."""
    routes = compute_paths(model, src, dst, _ROUTE_CAP, weight="length",
                           constraints=constraints).paths
    best: Optional[SpectrumAssignment] = None
    for route in routes:
        sa = _assign_on_route(model, qot, route, state, grid, ref_mode_id, require_gbps,
                              fill_policy)
        if sa is not None and (best is None or sa.slot_index < best.slot_index):
            best = sa
    if best is None:
        return None
    reserve(model, state, best.oms_path.oms_sequence, best.slot_index)
    return best


def _place_protected(
    model, qot, src, dst, state, grid, ref_mode_id, require_gbps,
    basis, level, best_effort,
    fill_policy: FillPolicy = FillPolicy.FULL,
    constraints: Optional[dict] = None,
) -> Optional[Tuple[SpectrumAssignment, SpectrumAssignment]]:
    def assign(path, occupied):
        return _assign_on_route(model, qot, path, occupied, grid, ref_mode_id,
                                require_gbps, fill_policy)

    # A route that cannot be lit even on its own rules out every pair using it.
    pairs = iter_path_pairs(model, src, dst, basis, level, best_effort, weight="length",
                            constraints=constraints,
                            usable=lambda path: assign(path, state) is not None)
    for path_a, path_b in pairs:
        trial = dict(state)  # tentative: only commit if both legs place
        wa = assign(path_a, trial)
        reserve(model, trial, path_a.oms_sequence, wa.slot_index)
        wb = assign(path_b, trial)
        if wb is None:
            continue
        reserve(model, trial, path_b.oms_sequence, wb.slot_index)
        state.clear()
        state.update(trial)
        return wa, wb
    return None


def _demand_constraints(model: NetworkModel, d: dict) -> Tuple[str, str, bool]:
    c = check_constraints(model, d.get("constraints"))
    return c.get("basis", "physical"), c.get("level", "link"), c.get("best_effort", False)


# ----------------------------------------------------------------- solve_rsa

@checked(rsa_rules)
def solve_rsa(
    model: NetworkModel, qot: QotEvaluator, demands: Sequence[dict],
    fill_policy: FillPolicy = FillPolicy.FULL,
) -> RSAResult:
    """Route + spectrum-assign each demand. Demand:
    `{id, src, dst, protected?, required_gbps?, constraints?}` (src/dst = optical
    node ids). Protected demands get a disjoint working+protection pair under the
    demand's basis/level (default physical/link).

    `fill_policy` picks the acceptance-probe reference loading (FULL default, for
    margin-stable, order-independent mode selection; ACTUAL is available for
    order-dependent probing against only what's actually lit — see FillPolicy).

    A demand's own `constraints` (e.g. `avoid`) are honored for both
    UNPROTECTED placement (`_place_unprotected` passes them to `compute_paths`)
    and the working+protection pair of a protected demand (`_place_protected`
    passes them to `iter_path_pairs`). There is no top-level
    objective/constraints parameter on this function; routing is always
    shortest-path and constraints are always per-demand."""
    grid = SpectrumGrid.default()
    work = build_spectrum_state(model, grid)
    ref_mode = model.modes.noisiest().id
    placements: List[DemandPlacement] = []
    unplaced: List[Tuple[str, str]] = []

    for d in demands:
        did, src, dst = d["id"], d["src"], d["dst"]
        require = d.get("required_gbps")
        demand_constraints = d.get("constraints")
        if d.get("protected", False):
            basis, level, be = _demand_constraints(model, d)
            pair = _place_protected(model, qot, src, dst, work, grid, ref_mode,
                                    require, basis, level, be, fill_policy,
                                    constraints=demand_constraints)
            if pair is None:
                unplaced.append((did, "no disjoint feasible pair"))
                continue
            placements.append(DemandPlacement(did, pair[0], pair[1]))
        else:
            sa = _place_unprotected(model, qot, src, dst, work, grid, ref_mode, require,
                                    fill_policy, constraints=demand_constraints)
            if sa is None:
                unplaced.append((did, "no feasible route/slot/mode"))
                continue
            placements.append(DemandPlacement(did, sa, None))

    status = _status(len(placements) > 0, len(unplaced) == 0)
    return PlacementResult(status, tuple(placements), tuple(unplaced))


# ----------------------------------------------------------------- solve_allocation
#
# Layered, consuming, grooming-aware. Unlike solve_rsa (flat, one-shot per demand),
# the allocator commits each placement onto a CLONE before the next demand routes,
# so a groomed lightpath's residual shrinks and demand N+1 sees the reduced
# headroom demand N used — the whole grooming-consumption mechanism, obtained for
# free by reusing objective.apply_candidate (which reroutes the synthetic service
# and thereby registers its IP-layer load).


def _tp_need(placement) -> Dict[str, int]:
    """Transponders a placement consumes: one per NEW-lightpath run endpoint site.
    Reused (groomed) legs light no lightpath and cost zero transponders — the
    scarcity win."""
    need: Dict[str, int] = {}
    for run in placement.new_lightpaths:
        need[run.src_node] = need.get(run.src_node, 0) + 1
        need[run.dst_node] = need.get(run.dst_node, 0) + 1
    return need


def _inv_ok(inv: Dict[str, int], need: Dict[str, int]) -> bool:
    return all(inv.get(s, 0) >= n for s, n in need.items())


def _dec_inv(inv: Dict[str, int], need: Dict[str, int]) -> None:
    for s, n in need.items():
        inv[s] = inv.get(s, 0) - n


def _merge_need(a: Dict[str, int], b: Dict[str, int]) -> Dict[str, int]:
    out = dict(a)
    for s, n in b.items():
        out[s] = out.get(s, 0) + n
    return out


def _harvest_alloc(model, qot, g, src, dst, demand_gbps, k=_ROUTE_CAP,
                   fill_policy: FillPolicy = FillPolicy.FULL,
                   grid: Optional[SpectrumGrid] = None,
                   stop_when: Optional[Callable[[Placement], bool]] = None):
    """allocation's materializable-only view of the shared groom_or_new +
    new_only harvest (placement_common._harvest_placements): filters out any
    placement whose new run ends at a router-less optical node or whose reused
    lightpath has no bound IP link, same as route_service's post-harvest
    filter.

    `stop_when`, when given, short-circuits the underlying harvest (see
    `_harvest_placements`) and is COMPOSED here with the very materializability
    predicate this function post-filters on, so the early exit can only ever
    fire on a candidate that survives that filter. Uncomposed, the two run in
    the wrong order: `stop_when` is evaluated inside `place_demands`, BEFORE
    the filter below, so a NON-materializable full-rate candidate (e.g. a groom
    onto a lightpath with no bound IP link -- which `_residual_gbps`
    deliberately credits with its full mode rate) would satisfy it, truncate
    the frontier, and only then be dropped by the filter. The already-truncated
    list comes back empty and a demand that a materializable candidate further
    down the frontier would have carried reads as "no feasible route"."""
    def _stop_materializable(p) -> bool:
        return stop_when(p) and _objective.placement_materializable(model, p)

    placements = _harvest_placements(
        model, qot, g, src, dst, demand_gbps, k,
        fill_policy=fill_policy, grid=grid,
        stop_when=None if stop_when is None else _stop_materializable)
    return [p for p in placements if _objective.placement_materializable(model, p)]


def solve_allocation(
    model: NetworkModel, qot: QotEvaluator, demands: Sequence[dict],
    spare_inventory: Dict[str, int],
    weights: Optional[Dict[str, float]] = None,
    fill_policy: FillPolicy = FillPolicy.FULL,
) -> AllocationResult:
    """Weighted, consuming heuristic packer over the layered engine. Demand:
    `{id, src, dst, demand_gbps, protected?, constraints?}` (src/dst = optical node
    ids). Demands are placed in weight order; each demand routes over the CURRENT
    consumed state, so it grooms onto a survivor's residual capacity when one is
    reachable (costing no transponder) and lights a new lightpath otherwise
    (costing one transponder per new-run endpoint, gated on spare inventory). A
    protected demand gets a disjoint working+protection pair under the demand's
    basis/level. `constraints["avoid"]` (assets, srlgs, risk_groups) is honoured per demand,
    as in `solve_rsa`. Never aborts — inventory/feasibility/route misses are typed
    `unplaced` entries yielding `partial`/`no_solution`.

    `weights` here is PER-DEMAND PLACEMENT PRIORITY: maps a demand id to an
    ordering weight (higher = placed first); it does not feed
    evaluate_objective's cost vector (that's route_service's/evaluate_objective's
    `weights`, a different meaning of the same parameter name)."""
    return _pack(model, qot, demands, spare_inventory, weights, fill_policy)[0]


def solve_allocation_model(
    model: NetworkModel, qot: QotEvaluator, demands: Sequence[dict],
    spare_inventory: Dict[str, int],
    weights: Optional[Dict[str, float]] = None,
    fill_policy: FillPolicy = FillPolicy.FULL,
) -> Tuple[AllocationResult, NetworkModel]:
    """As `solve_allocation`, but also returns the fully-loaded `work` clone the
    packer built — lightpaths lit, IP links bound, services carrying load. `work`
    is provisioned through the canonical `apply_op(ProvisionLightpath)` path (via
    `objective.apply_candidate`), so it lights and routes what a real commit of the same
    placements would; ground truth (`model`) is untouched. Its signal quality is not that
    of the final load: new lightpaths have the value they were accepted at, older ones the
    value they came with. Recompute in full (not `only_missing`) before using it. This is
    the materialization the operating-network builder (`model/scenario.py`)
    consumes instead of re-provisioning from the result."""
    return _pack(model, qot, demands, spare_inventory, weights, fill_policy)


def _carries_all(p: Placement) -> bool:
    """Early-exit test for unprotected demands, which take the first route that carries
    them in full."""
    return p.shortfall_gbps <= 0.0


def _delivered(work: NetworkModel, seeded, placement: Placement) -> Tuple[float, float]:
    """(carried, missing) Gbps of a placement on *work*, after its new lightpaths got their
    exact signal quality: accepted on an estimate, one can turn out to be down."""
    if any(not work.get_qot_state(lp_id).mode_feasible for lp_id, _ in seeded):
        return 0.0, placement.restored_gbps + placement.shortfall_gbps
    return placement.restored_gbps, placement.shortfall_gbps


@checked(allocation_rules)
def _pack(    model: NetworkModel, qot: QotEvaluator, demands: Sequence[dict],
    spare_inventory: Dict[str, int],
    weights: Optional[Dict[str, float]],
    fill_policy: FillPolicy = FillPolicy.FULL,
) -> Tuple[AllocationResult, NetworkModel]:
    """Shared packing core: consume demands on a clone, returning both the typed
    `AllocationResult` and the loaded clone. `solve_allocation` drops the clone;
    `solve_allocation_model` keeps it."""
    work = model.clone()                 # consume on a clone; ground truth untouched
    site_to_router = {r.site: r.id for r in work.list_routers()}
    inv = dict(spare_inventory)
    weights = weights or {}
    ordered = sorted(demands, key=lambda d: (-weights.get(d["id"], 0.0), d["id"]))

    placements: List[AllocationPlacement] = []
    unplaced: List[Tuple[str, str]] = []
    degraded = False        # some placed leg carries less than its demand
    # Task A6: composition-error watchdog findings from verify_and_reseed,
    # collected across every demand's accepted placement -- see AllocationResult
    # .violations' docstring.
    verify_violations: List[Violation] = []
    # The recorded quality of every lightpath there before, then every
    # (lp_id, QoTState) seeded across the WHOLE run (all demands, both legs). Task 4's cross-lightpath QoT invalidation (any lightpath sharing
    # an OMS with a newly-provisioned one has its QoT wiped) can fire on a
    # LATER provisioning call and wipe an EARLIER call's just-seeded QoT --
    # within one apply_candidate/provision_new_runs call (multiple new runs in
    # one placement; now self-corrected before either function returns -- see
    # objective.py), across the working/protection legs of one protected
    # demand, or across different demands in this loop (Task 6's ACTUAL-policy
    # fix makes co-located sibling lightpaths on one OMS a common, correctly-
    # preferred outcome). apply_candidate/provision_new_runs only correct
    # THEIR OWN seeds before returning; a LATER demand in this loop can still
    # wipe an EARLIER demand's lightpath. Left uncorrected until the very end,
    # that earlier lightpath reads as cap=0 to _residual_gbps (multilayer_graph)
    # for every demand routed in between, so a later demand that could have
    # groomed onto it instead lights a redundant new lightpath -- a real,
    # wrong placement decision, not just a stale QoT reading. So the
    # corrective re-seed pass below runs at the END OF EACH iteration (not
    # just once after the whole loop), making every already-placed
    # lightpath's QoT correct BEFORE the next demand's routing decision is
    # made. Accumulating into the same running list and re-applying it in
    # full each time is safe and idempotent (every entry's state is already
    # the known-correct value). The loop-end pass is a harmless safety net.
    all_seeded: List[Tuple[str, QoTState]] = list(
        _objective._snapshot_lightpath_qot(work).items())

    for d in ordered:
        did, src, dst = d["id"], d["src"], d["dst"]
        gbps = d["demand_gbps"]
        protected = d.get("protected", False)

        if src not in site_to_router or dst not in site_to_router:
            unplaced.append((did, "no router at endpoint"))
            continue

        # Model the demand as a Service; registered on `work` only once every
        # routing/disjoint-pair/inventory check below has succeeded for this
        # demand, so a demand that fails any of those checks leaves no phantom
        # Service(working_path=()) behind in `work` (only the collision case --
        # a brand-new id can still collide with one added by an earlier demand
        # in this same loop -- is caught here, at add_service time).
        svc = Service(id=did, src_router=site_to_router[src],
                      dst_router=site_to_router[dst], demand_gbps=gbps,
                      working_path=())

        # Rebuilt every iteration, not hoisted above the loop: `work`'s loading
        # changes each time a demand is placed (a new lightpath lit or a
        # survivor's residual consumed), so a stale graph built before this
        # demand would route against yesterday's spectrum/grooming state. One
        # grid instance is threaded through both calls (S7-12 fix) so the graph
        # build and the placement probe never desync on grid choice.
        grid = SpectrumGrid.default()

        # Filter grooming targets by the demand's own size: a Placement is one route, so
        # a groomed leg bottlenecks the WHOLE demand. Filtering must narrow the search,
        # never remove the only answer, so fall back to the unfiltered graph (degraded
        # grooms included) when it leaves nothing, or leaves no disjoint pair.
        avoid = _forbidden_assets(
            work, check_constraints(work, d.get("constraints")).get("avoid"))
        g = build_layered_graph(work, avoid, grid=grid, min_residual_gbps=gbps)
        if protected:
            basis, level, be = _demand_constraints(work, d)

            def _search(graph):
                return search_pairs(
                    work, qot, graph, src=src, dst=dst, demand_gbps=gbps, basis=basis,
                    level=level, best_effort=be, top_n=1, k=_ROUTE_CAP, grid=grid,
                    fill_policy=fill_policy)

            found = _search(g)
            if not found.pairs:
                found = _search(build_layered_graph(work, avoid, grid=grid))
            if not found.any_route:
                unplaced.append((did, "no feasible route"))
                continue
            if not found.pairs:
                reason = "no disjoint feasible pair"
                if not found.exhaustive:
                    reason += " (search limit reached)"
                unplaced.append((did, reason))
                continue
            pair = found.pairs[0]
            need = _merge_need(_tp_need(pair.working), _tp_need(pair.protection))
            if not _inv_ok(inv, need):
                unplaced.append((did, "insufficient transponders"))
                continue
            # Only now register the Service on `work` -- routing, disjoint-pair,
            # and inventory checks have all passed, so apply_candidate/
            # provision_new_runs (which reroute by service_id and require the
            # service already present) have something to find.
            try:
                work.add_service(svc)
            except ValueError:
                unplaced.append((did, "demand id collides with an existing service"))
                continue
            seeded_working = _objective.apply_candidate(work, pair.working, svc)  # provision+seed+reroute
            protection_ip_path, seeded_protection = _objective.provision_new_runs(
                work, pair.protection, svc, prefix="prot")
            apply_op(work, RerouteService(service_id=svc.id, ip_path=protection_ip_path,
                                          which="protection"))
            new_entries_start = len(all_seeded)
            all_seeded.extend(seeded_working)
            all_seeded.extend(seeded_protection)
            # Per-iteration corrective re-seed (not just once at the end of the
            # whole loop): protection's provisioning above can wipe working's
            # just-re-seeded QoT (or vice versa) via cross-lightpath OMS-sharing
            # invalidation, and this demand's own lightpaths must already read
            # correctly before the NEXT demand routes -- see all_seeded's comment.
            for lp_id, state in all_seeded:
                work.set_qot_state(lp_id, state)
            # Task A6: exact verify pass + composition-error watchdog on THIS
            # demand's just-accepted working/protection runs -- deliberately
            # placed AFTER the corrective re-seed loop above, not before: that
            # loop blindly replays all_seeded's (still-COMPOSED) values, so a
            # verify call made before it would have its exact correction
            # immediately clobbered back to the composed one. Only runs whose
            # NewLightpathRun.gsnr_estimated is True cost a propagation here
            # (see verify_and_reseed's docstring); most placements are exact
            # already and this is a no-op scan.
            verify_violations.extend(
                _objective.verify_and_reseed(work, qot, seeded_working, pair.working))
            verify_violations.extend(
                _objective.verify_and_reseed(work, qot, seeded_protection, pair.protection))
            # Refresh THIS iteration's own all_seeded entries with whatever
            # verify_and_reseed just wrote (exact-corrected where estimated,
            # unchanged otherwise), so a LATER demand's corrective re-seed loop
            # (which blindly replays all_seeded) propagates the EXACT value
            # forward instead of reverting to the stale composed one it would
            # otherwise still hold.
            for i in range(new_entries_start, len(all_seeded)):
                lp_id, _stale_state = all_seeded[i]
                all_seeded[i] = (lp_id, work.get_qot_state(lp_id))
            _dec_inv(inv, need)
            restored, shortfall = _delivered(work, seeded_working, pair.working)
            _, protection_shortfall = _delivered(work, seeded_protection, pair.protection)
            degraded |= max(shortfall, protection_shortfall) > 0.0
            placements.append(AllocationPlacement(
                demand_id=did, lever=_lever(pair.working),
                reused_lightpaths=pair.working.reused_lightpaths,
                new_lightpaths=pair.working.new_lightpaths,
                protection_reused=pair.protection.reused_lightpaths,
                protection_new=pair.protection.new_lightpaths,
                restored_gbps=restored, shortfall_gbps=shortfall,
                protection_shortfall_gbps=protection_shortfall))
        else:
            cands = _harvest_alloc(work, qot, g, src, dst, gbps, fill_policy=fill_policy,
                                   grid=grid, stop_when=_carries_all)
            if not cands:
                cands = _harvest_alloc(work, qot, build_layered_graph(work, avoid, grid=grid),
                                       src, dst, gbps, fill_policy=fill_policy, grid=grid,
                                       stop_when=_carries_all)
            if not cands:
                unplaced.append((did, "no feasible route"))
                continue
            pick = cands[0]                       # shortest-available local pick
            need = _tp_need(pick)
            if not _inv_ok(inv, need):
                unplaced.append((did, "insufficient transponders"))
                continue
            # Only now register the Service on `work` -- see the protected
            # branch above for why this must come after the checks.
            try:
                work.add_service(svc)
            except ValueError:
                unplaced.append((did, "demand id collides with an existing service"))
                continue
            seeded_pick = _objective.apply_candidate(work, pick, svc)    # provision+seed+reroute
            new_entries_start = len(all_seeded)
            all_seeded.extend(seeded_pick)
            # Per-iteration corrective re-seed -- see the protected branch above
            # and all_seeded's comment: this demand's lightpath(s) must already
            # read correct QoT before the NEXT demand's routing decision is made,
            # not just at the very end of the whole loop.
            for lp_id, state in all_seeded:
                work.set_qot_state(lp_id, state)
            # Task A6: exact verify pass + watchdog -- see the protected branch
            # above for why this runs AFTER the corrective re-seed loop and why
            # all_seeded's own entries are refreshed afterward.
            verify_violations.extend(
                _objective.verify_and_reseed(work, qot, seeded_pick, pick))
            for i in range(new_entries_start, len(all_seeded)):
                lp_id, _stale_state = all_seeded[i]
                all_seeded[i] = (lp_id, work.get_qot_state(lp_id))
            _dec_inv(inv, need)
            restored, shortfall = _delivered(work, seeded_pick, pick)
            degraded |= shortfall > 0.0
            placements.append(AllocationPlacement(
                demand_id=did, lever=_lever(pick),
                reused_lightpaths=pick.reused_lightpaths,
                new_lightpaths=pick.new_lightpaths,
                restored_gbps=restored, shortfall_gbps=shortfall))

    # Final corrective re-seed: a safety net, now largely redundant with the
    # per-iteration re-seed above (each iteration already leaves every
    # lightpath seeded so far correct). Kept as a cheap, unconditionally-
    # correct last write in case a future change adds a seeding path that
    # doesn't route through the per-iteration pass.
    for lp_id, state in all_seeded:
        work.set_qot_state(lp_id, state)

    status = _status(len(placements) > 0, not unplaced and not degraded)
    return (AllocationResult(status, tuple(placements), tuple(unplaced),
                             tuple(verify_violations)), work)
