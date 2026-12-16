"""Optical-layer network state, with zero knowledge of the IP layer.

``OpticalNetworkModel`` owns everything the physical layer needs — fiber types,
fibers, amplifiers, ROADMs, transceivers, OMS, lightpaths, SRLGs, risk groups,
recorded QoT, and the failed-asset set — and nothing else. It imports no IP
module (``ip_assets``, ``network``, ``ip_routing``) at any point, at module
scope or lazily, so the optical half of this package can be lifted into another
project on its own. ``tests/model/test_optical_network_model.py`` enforces that
with a fresh-subprocess import-isolation check.

``NetworkModel`` (``model/network.py``) subclasses this and adds routers, IP
links, services, and the cross-layer couplings on top.
"""

from __future__ import annotations
import math
from dataclasses import replace
from typing import TYPE_CHECKING, Dict, FrozenSet, Iterator, Optional, Self, Tuple
from . import self_check
from .assets import FiberType, Fiber, Amplifier, ROADM, Transceiver, OMS, Lightpath, SRLG, RiskGroup
from .modes import ModeRegistry
from .qot import QoTState

if TYPE_CHECKING:
    from .spectrum import SpectrumGrid

# Modelling-uncertainty margin held back from every mode-feasibility decision, in dB.
# NOT a transceiver property: editing modulation_formats.yaml's thresholds instead
# would conflate the transceiver SPECIFICATION with design POLICY and make the
# composition-safety argument undocumentable. Carried on the model so a clone/branch
# inherits it and a scenario can tune it. gnpy's own `sys_margins` (declared in
# synthesize.py's SI block) is NOT this: gnpy consumes it only in request.py's path
# computation, which this adapter bypasses by propagating elements directly.
#
# 0.5 dB: ~3x headroom over the MEASURED composition error bound (Task A4) at a 3.0%
# aggregate-capacity cost, over 174 sampled decisions on german_17. 0.2 dB is
# defensible if capacity ever becomes binding -- it still covers composition to 15 hops
# at 1.4% -- but it must stay strictly above COMPOSITION_ERROR_BOUND_DB or Task A5's
# safety theorem no longer holds (test_composed_selection_is_genuinely_feasible
# asserts that relation directly).
DEFAULT_DESIGN_MARGIN_DB = 0.5


class FrozenModelError(RuntimeError):
    """Raised when a mutating method is called on a frozen (snapshot) model.

    Snapshots handed out by ``SnapshotStore.get()`` are frozen clones: they can
    be read but never mutated, so a caller cannot silently corrupt a stored
    snapshot for every future ``branch()``/``restore()``. Mutate a working copy
    obtained via ``branch()`` (``SnapshotStore.current()``) or ``clone()``."""


def _shifted(what: str, value_db: float, delta_db: float) -> float:
    """*value_db* plus *delta_db*, refused below zero. A delta that takes an earlier one back
    may end a rounding error below it, which counts as zero."""
    new = value_db + delta_db
    if not new >= -1e-9:
        raise ValueError(f"the {what} cannot go below 0 dB: {value_db:g} {delta_db:+g} dB")
    return max(new, 0.0)


class OpticalNetworkModel:
    """Optical state only. Zero knowledge of Router/IPLink/Service.

    ``NetworkModel`` inherits from this class, so every mutator defined here is
    available on a ``NetworkModel`` automatically -- including ones added after
    this split. If a *future* optical mutator needs IP-side cleanup (the way
    ``remove_lightpath`` needs to unbind IP links), it will be silently
    inherited without that cleanup unless ``NetworkModel`` explicitly overrides
    it, the same way ``NetworkModel.remove_lightpath`` overrides this class's
    optical-only version. Treat "does this new optical mutator need an
    IP-layer override in NetworkModel?" as a standing review question whenever
    a mutator is added here.
    """

    def __init__(
        self, modes: ModeRegistry, grid: Optional["SpectrumGrid"] = None,
        design_margin_db: float = DEFAULT_DESIGN_MARGIN_DB,
    ) -> None:
        if grid is not None:
            for mode in modes.list():
                if mode.symbol_rate_baud > grid.spacing_hz:
                    raise ValueError(
                        f"mode {mode.id!r}: a {mode.symbol_rate_baud / 1e9:g} GBd signal does "
                        f"not fit a {grid.spacing_hz / 1e9:g} GHz channel")
        self.modes = modes
        self._grid = grid
        self.design_margin_db = design_margin_db
        self._frozen = False
        self._fiber_types: Dict[str, FiberType] = {}
        self._fibers: Dict[str, Fiber] = {}
        self._amplifiers: Dict[str, Amplifier] = {}
        self._roadms: Dict[str, ROADM] = {}
        self._transceivers: Dict[str, Transceiver] = {}
        self._oms: Dict[str, OMS] = {}
        self._oms_by_ends: Dict[Tuple[str, str], Tuple[str, ...]] = {}
        self._lightpaths: Dict[str, Lightpath] = {}
        self._srlgs: Dict[str, SRLG] = {}
        self._risk_groups: Dict[str, RiskGroup] = {}
        self._qot_state: Dict[str, QoTState] = {}
        self._failed_assets: set[str] = set()

    # ------------------------------------------------------------------ freeze / clone

    def _check_mutable(self) -> None:
        if self._frozen:
            raise FrozenModelError(
                "cannot mutate a frozen snapshot model; branch() or clone() first"
            )

    def _broken_rules(self) -> "Iterator[self_check.BrokenRule]":
        """What ``self_check.broken_rules`` reports. Subclasses add their own rules."""
        return self_check.optical_rules(self)

    def _names_riding(self, lp_id: str) -> "set[str]":
        """For the self-check: the ids that name this lightpath itself rather than the
        equipment under it. ``NetworkModel`` adds its IP links."""
        return {lp_id}

    def _self_check(self, after: str) -> None:
        """Called at the end of every mutator, only when the self-check is on."""
        self_check.stop_if_broken(after, self._broken_rules())

    def freeze(self) -> Self:
        """Mark this model immutable and return it (for chaining). Every mutator
        then raises FrozenModelError."""
        self._frozen = True
        return self

    def clone(self) -> Self:
        """Deep-ish copy of the model with independent collections. The single
        home for model duplication (SnapshotStore and Phase 7 both use it). The
        clone is always UNFROZEN regardless of this model's frozen state, so a
        frozen snapshot can be thawed into a working copy by cloning it.

        Template method: the new object is built with ``type(self)`` and its
        state filled in by ``_copy_state_into``, so a subclass (``NetworkModel``)
        only has to override ``_copy_state_into`` to have its extra registries
        copied. Hardcoding ``OpticalNetworkModel(...)`` here would make
        ``NetworkModel.clone()`` silently return an optical-only object and drop
        every router, IP link, and service — and since SnapshotStore's
        create/branch/get/restore/put all route through ``clone()``, that would
        corrupt every snapshot in the system without an obvious symptom."""
        c = type(self)(modes=self.modes, grid=self._grid,
                       design_margin_db=self.design_margin_db)
        self._copy_state_into(c)
        c._frozen = False
        if self_check.ENABLED:
            self_check.stop_if_broken("clone", self_check.bad_copy(self, c))
        return c

    def _copy_state_into(self, c: Self) -> None:
        """Copy this model's registries into a fresh instance *c*. Subclasses
        override to add their own registries after calling ``super()``."""
        c._fiber_types = dict(self._fiber_types)
        c._fibers = dict(self._fibers)
        c._amplifiers = dict(self._amplifiers)
        c._roadms = dict(self._roadms)
        c._transceivers = dict(self._transceivers)
        c._oms = dict(self._oms)
        c._oms_by_ends = dict(self._oms_by_ends)
        c._lightpaths = dict(self._lightpaths)
        c._srlgs = dict(self._srlgs)
        c._risk_groups = dict(self._risk_groups)
        c._qot_state = dict(self._qot_state)
        c._failed_assets = set(self._failed_assets)

    # ------------------------------------------------------------------ types

    def register_fiber_type(self, ft: FiberType) -> None:
        self._check_mutable()
        self._fiber_types[ft.type_variety] = ft
        if self_check.ENABLED:
            self._self_check("register_fiber_type")

    def get_fiber_type(self, type_variety: str) -> FiberType:
        return self._fiber_types[type_variety]

    def list_fiber_types(self) -> Tuple[FiberType, ...]:
        return tuple(self._fiber_types.values())

    # ---------------------------------------------------------------- fibers

    def add_fiber(self, f: Fiber) -> None:
        self._check_mutable()
        if f.type_variety not in self._fiber_types:
            raise ValueError(f"unknown fiber type {f.type_variety!r}")
        if f.id in self._fibers:
            raise ValueError(f"fiber {f.id!r} already exists")
        self._fibers[f.id] = f
        if self_check.ENABLED:
            self._self_check("add_fiber")

    def get_fiber(self, fid: str) -> Fiber:
        return self._fibers[fid]

    # ---------------------------------------------------------------- amplifiers

    def add_amplifier(self, a: Amplifier) -> None:
        self._check_mutable()
        if a.id in self._amplifiers:
            raise ValueError(f"amplifier {a.id!r} already exists")
        self._amplifiers[a.id] = a
        if self_check.ENABLED:
            self._self_check("add_amplifier")

    def get_amplifier(self, aid: str) -> Amplifier:
        return self._amplifiers[aid]

    # ---------------------------------------------------------------- ROADMs / transceivers

    def add_roadm(self, r: ROADM) -> None:
        self._check_mutable()
        if r.id in self._roadms:
            raise ValueError(f"ROADM {r.id!r} already exists")
        self._roadms[r.id] = r
        if self_check.ENABLED:
            self._self_check("add_roadm")

    def add_transceiver(self, t: Transceiver) -> None:
        self._check_mutable()
        if t.id in self._transceivers:
            raise ValueError(f"transceiver {t.id!r} already exists")
        self._transceivers[t.id] = t
        if self_check.ENABLED:
            self._self_check("add_transceiver")

    def has_roadm(self, rid: str) -> bool:
        return rid in self._roadms

    # ---------------------------------------------------------------- OMS

    def add_oms(self, oms: OMS) -> None:
        self._check_mutable()
        if oms.id in self._oms:
            raise ValueError(f"OMS {oms.id!r} already exists")
        for el in oms.elements:
            if (el not in self._fibers
                    and el not in self._amplifiers
                    and el not in self._roadms):
                raise ValueError(
                    f"OMS {oms.id!r}: element {el!r} is neither fiber, amplifier, nor roadm"
                )
        self._oms[oms.id] = oms
        ends = (oms.src_node_id, oms.dst_node_id)
        self._oms_by_ends[ends] = (*self._oms_by_ends.get(ends, ()), oms.id)
        if self_check.ENABLED:
            self._self_check("add_oms")

    def get_oms(self, oid: str) -> OMS:
        return self._oms[oid]

    def paired_reverse_oms(self, oid: str) -> Optional[str]:
        """The OMS carrying the return direction of *oid*, or None when there is none
        or it cannot be told: with parallel OMS between the same two nodes, node pairs
        do not say which return line belongs to which (translate.reverse_oms_sequence
        refuses the same case)."""
        oms = self._oms[oid]
        a, b = oms.src_node_id, oms.dst_node_id
        back = self._oms_by_ends.get((b, a), ())
        if len(self._oms_by_ends[(a, b)]) == 1 and len(back) == 1:
            return back[0]
        return None

    def list_oms(self) -> Tuple[OMS, ...]:
        return tuple(self._oms.values())

    # ---------------------------------------------------------------- lightpaths

    def add_lightpath(self, lp: Lightpath) -> None:
        self._check_mutable()
        if lp.id in self._lightpaths:
            raise ValueError(f"lightpath {lp.id!r} already exists")
        self.modes.get(lp.mode_id)  # raises KeyError if unknown mode
        if not lp.oms_sequence:
            raise ValueError(f"lightpath {lp.id!r} crosses no OMS")
        for oms_id in lp.oms_sequence:
            if oms_id not in self._oms:
                raise ValueError(f"unknown OMS {oms_id!r}")
        # S1-4: the OMS sequence must physically chain (each OMS's dst_node must
        # equal the next OMS's src_node). A gap or inversion otherwise passes
        # silently and mislocates endpoints in _lightpath_endpoints (S7-1).
        seq = lp.oms_sequence
        for a, b in zip(seq, seq[1:]):
            oa, ob = self._oms[a], self._oms[b]
            if oa.dst_node_id != ob.src_node_id:
                raise ValueError(
                    f"lightpath {lp.id!r}: OMS chain break {a!r} "
                    f"(->{oa.dst_node_id!r}) does not meet {b!r} "
                    f"({ob.src_node_id!r}->)"
                )
        # S1-5: if the model carries a spectrum grid, validate the carrier is
        # a channel now (channel_of raises ValueError) rather than deferring the
        # error to build_spectrum_state at routing time.
        if self._grid is not None:
            self._grid.channel_of(lp.center_freq_hz)
        self._lightpaths[lp.id] = lp
        # A new channel changes NLI for every other channel co-propagating on a
        # shared OMS (more interferers -> lower GSNR for everyone on that
        # fiber). Unlike apply_nf_delta/apply_loss_delta (which resolve an
        # asset to its span by an elements-membership walk, see
        # _invalidate_qot_on_span_of), the affected set is direct: lp.oms_sequence
        # is already the crossing membership, so invalidate only lightpaths
        # that actually share an OMS with the new one -- a lightpath on a
        # physically disjoint span is untouched. A cleared entry reads as
        # "unknown" (LookupError), never a stale value.
        self._invalidate_qot_sharing_oms(lp.oms_sequence, exclude=lp.id)
        if self_check.ENABLED:
            self._self_check("add_lightpath")

    def get_lightpath(self, lpid: str) -> Lightpath:
        return self._lightpaths[lpid]

    def list_lightpaths(self) -> Tuple[Lightpath, ...]:
        return tuple(self._lightpaths.values())

    def remove_lightpath(self, lp_id: str) -> None:
        """Tear a lightpath down at the OPTICAL layer: drop it, drop its recorded
        QoT, and invalidate the QoT of every survivor sharing one of its OMS.
        Removing (not sentinelling) frees the lightpath's spectrum slot and stops
        it loading its fibers, which is what make-before-break requires. A failure of the
        lightpath itself goes with it: one lit later under the same id is a new one.
        Idempotent: a second call on an already-gone id is a no-op, not a
        KeyError.

        ``NetworkModel`` overrides this to first unbind the IP links riding the
        lightpath (teardown flips the bound IP link down — CLAUDE.md coupling 1)
        before delegating here."""
        self._check_mutable()
        lp = self._lightpaths.get(lp_id)
        if lp is None:
            return
        oms_sequence = lp.oms_sequence
        self._lightpaths.pop(lp_id, None)
        self._qot_state.pop(lp_id, None)
        self._failed_assets.discard(lp_id)
        # Dropping a channel changes NLI for every surviving channel that was
        # co-propagating with it on a shared OMS -- mirrors add_lightpath's
        # invalidation (see its comment). A lightpath on a physically disjoint
        # span is untouched.
        self._invalidate_qot_sharing_oms(oms_sequence)
        if self_check.ENABLED:
            self._self_check("remove_lightpath")

    def _outdate_qot(self, lp_id: str) -> None:
        """Drop the recorded quality of a lightpath that has to be computed again. The mark
        of a failed one (a margin of -inf) stays until ``clear_failed``: without it the
        lightpath would count as "unknown", and carry traffic, until the next recompute."""
        state = self._qot_state.get(lp_id)
        if state is not None and state.margin_db != -math.inf:
            del self._qot_state[lp_id]

    def _invalidate_qot_sharing_oms(
        self, oms_sequence: Tuple[str, ...], exclude: Optional[str] = None,
    ) -> None:
        """Drop recorded QoT for every lightpath that shares at least one OMS
        with *oms_sequence*, in either direction (a channel add/remove on those
        spans). *exclude* skips a given lightpath id (the one just added, which has no prior
        state to invalidate anyway)."""
        oms_set = set(two_way_lines(self, oms_sequence))
        if not oms_set:
            return
        for other in self._lightpaths.values():
            if other.id == exclude:
                continue
            if oms_set.intersection(other.oms_sequence):
                self._outdate_qot(other.id)

    # ---------------------------------------------------------------- risk

    def add_srlg(self, g: SRLG) -> None:
        self._check_mutable()
        if g.id in self._srlgs:
            raise ValueError(f"SRLG {g.id!r} already exists")
        self._srlgs[g.id] = g
        if self_check.ENABLED:
            self._self_check("add_srlg")

    def get_srlg(self, gid: str) -> SRLG:
        return self._srlgs[gid]

    def get_srlg_members(self, gid: str) -> Tuple[str, ...]:
        return self._srlgs[gid].asset_ids

    def add_risk_group(self, g: RiskGroup) -> None:
        self._check_mutable()
        self._risk_groups[g.id] = g
        if self_check.ENABLED:
            self._self_check("add_risk_group")

    def get_risk_group(self, gid: str) -> RiskGroup:
        return self._risk_groups[gid]

    def define_risk_group(
        self,
        rg_id: str,
        asset_ids: Tuple[str, ...],
        metadata: Optional[dict] = None,
    ) -> RiskGroup:
        """Permissive runtime risk-group constructor. asset_ids are NOT
        validated against the model — risk groups are abstract partitions
        and a downstream app may reference assets this server does not own.
        Reject only on duplicate id."""
        self._check_mutable()
        if rg_id in self._risk_groups:
            raise ValueError(f"risk group {rg_id!r} already exists")
        rg = RiskGroup(id=rg_id, asset_ids=tuple(asset_ids),
                       metadata=dict(metadata or {}))
        self._risk_groups[rg_id] = rg
        if self_check.ENABLED:
            self._self_check("define_risk_group")
        return rg

    def list_srlgs(self) -> Tuple[SRLG, ...]:
        return tuple(self._srlgs.values())

    def list_risk_groups(self) -> Tuple[RiskGroup, ...]:
        return tuple(self._risk_groups.values())

    # ---------------------------------------------------------------- QoT state

    def set_qot_state(self, lp_id: str, state: QoTState) -> None:
        self._check_mutable()
        if lp_id not in self._lightpaths:
            raise KeyError(lp_id)
        self._qot_state[lp_id] = state
        if self_check.ENABLED:
            self._self_check("set_qot_state")

    def get_qot_state(self, lp_id: str) -> QoTState:
        if lp_id not in self._qot_state:
            raise LookupError(f"no QoT state recorded for lightpath {lp_id!r}")
        return self._qot_state[lp_id]

    # ---------------------------------------------------------------- mode mutation

    def set_lightpath_mode(self, lp_id: str, mode_id: str) -> None:
        self._check_mutable()
        self.modes.get(mode_id)  # raises KeyError if unknown mode
        lp = self._lightpaths[lp_id]
        self._lightpaths[lp_id] = replace(lp, mode_id=mode_id)
        # Another symbol rate also disturbs the neighbours differently.
        if self.modes.get(mode_id).signal != self.modes.get(lp.mode_id).signal:
            self._invalidate_qot_sharing_oms(lp.oms_sequence)
        # S1-7: the mode's required-GSNR threshold changed, so this lightpath's
        # margin (hence derived capacity) is stale until recompute. Clear it so
        # ip_link_capacity_gbps reports "unknown" rather than a stale value.
        self._outdate_qot(lp_id)
        if self_check.ENABLED:
            self._self_check("set_lightpath_mode")

    # ---------------------------------------------------------------- injection mutators

    def apply_nf_delta(self, amp_id: str, delta_db: float) -> None:
        """Add delta_db to an amplifier's NF (branch what-if). Raises KeyError if unknown,
        ValueError if it would go below zero."""
        self._check_mutable()
        amp = self._amplifiers[amp_id]
        self._amplifiers[amp_id] = replace(amp, nf_db=_shifted(
            f"noise figure of {amp_id!r}", amp.nf_db, delta_db))
        # S1-7: any lightpath crossing this amp is now stale.
        self._invalidate_qot_on_span_of(amp_id)
        if self_check.ENABLED:
            self._self_check("apply_nf_delta")

    def apply_loss_delta(self, fiber_id: str, delta_db: float) -> None:
        """Add delta_db of lumped loss to a fiber (branch what-if). Raises KeyError if
        unknown, ValueError if it would go below zero."""
        self._check_mutable()
        f = self._fibers[fiber_id]
        self._fibers[fiber_id] = replace(f, extra_loss_db=_shifted(
            f"extra loss of {fiber_id!r}", f.extra_loss_db, delta_db))
        # S1-7: any lightpath crossing this fiber is now stale (see apply_nf_delta).
        self._invalidate_qot_on_span_of(fiber_id)
        if self_check.ENABLED:
            self._self_check("apply_loss_delta")

    def _invalidate_qot_on_span_of(self, asset_id: str) -> None:
        """Drop recorded QoT for every lightpath with a leg on *asset_id*'s span,
        in EITHER direction, and nothing else.

        A lightpath's QoT (adapter.gated_qot) is the worse of a forward pass over
        its own OMS chain and a backward pass over the paired reverse chain
        (translate.reverse_oms_sequence), each with an interferer comb taken
        from its own OMS occupancy. An amp or fiber therefore reaches exactly
        the lightpaths with a leg on its OMS's node pair, either way round; any
        other lightpath's inputs are unchanged. Matching on the unordered node
        pair covers the reverse chain without importing the adapter, and
        over-invalidates (never under-) when parallel OMS share a node pair.
        An asset on no OMS falls back to clearing everything."""
        spans = {frozenset((o.src_node_id, o.dst_node_id))
                 for o in self._oms.values() if asset_id in o.elements}
        for lp in self._lightpaths.values():
            if not spans or any(frozenset((self._oms[o].src_node_id, self._oms[o].dst_node_id)) in spans
                   for o in lp.oms_sequence):
                self._outdate_qot(lp.id)

    def _can_fail(self, name: str) -> bool:
        """Whether *name* is something lightpaths depend on. ``NetworkModel`` adds IP
        links."""
        return any(name in registry for registry in (
            self._fibers, self._amplifiers, self._roadms, self._oms, self._lightpaths))

    def _failure_name(self, name: str) -> str:
        """The asset that fails when *name* does: a site stands for its ROADM."""
        if not self._can_fail(name) and f"roadm_{name}" in self._roadms:
            return f"roadm_{name}"
        return name

    def mark_failed(self, asset_ids: Tuple[str, ...]) -> Tuple[str, ...]:
        """Mark assets failed on this (branch) model and return their names: a site fails
        as its ROADM. Raises KeyError, and marks nothing, when a name is not a fiber,
        amplifier, ROADM, OMS, lightpath, IP link or site -- a typo must not read as a
        failure that did no harm."""
        self._check_mutable()
        names = tuple(dict.fromkeys(self._failure_name(a) for a in asset_ids))
        unknown = [a for a in names if not self._can_fail(a)]
        if unknown:
            raise KeyError(f"cannot fail unknown assets {unknown}")
        self._failed_assets.update(names)
        if self_check.ENABLED:
            self._self_check("mark_failed")
        return names

    def clear_failed(self, asset_ids: Tuple[str, ...] = ()) -> None:
        """Clear specific failed assets, or all when asset_ids is empty. Names are read as
        in ``mark_failed``; one that is neither known nor failed raises KeyError.

        S8-6: also drop the -inf QoT sentinels that inject_failure wrote for any
        lightpath that no longer crosses a *remaining* failed asset, so
        _failed_assets and _qot_state can't disagree. The dropped entries read as
        "unknown" (LookupError) until the next recompute — the honest state, since
        a cleared asset's real QoT is not known without recomputing."""
        self._check_mutable()
        if asset_ids:
            names = [a if a in self._failed_assets else self._failure_name(a)
                     for a in asset_ids]
            unknown = [a for a in names
                       if a not in self._failed_assets and not self._can_fail(a)]
            if unknown:
                raise KeyError(f"cannot clear unknown assets {unknown}")
            self._failed_assets.difference_update(names)
        else:
            self._failed_assets.clear()
        remaining = frozenset(self._failed_assets)
        for lp in self._lightpaths.values():
            st = self._qot_state.get(lp.id)
            if st is None or not (math.isinf(st.margin_db) and st.margin_db < 0):
                continue  # not a failure sentinel — leave real QoT untouched
            if not (self.lightpath_assets(lp) & remaining):
                self._qot_state.pop(lp.id, None)
        if self_check.ENABLED:
            self._self_check("clear_failed")
            self_check.stop_if_broken(
                "clear_failed", self_check.down_without_failure(self))

    def lightpath_assets(self, lp: Lightpath) -> FrozenSet[str]:
        """Every asset whose failure takes *lp* down: its physical footprint and the
        lightpath itself. ``NetworkModel`` adds the IP links riding it. Shared by every
        failure-aware path, so they cannot disagree about what a failure hits."""
        return lightpath_footprint(self, lp.oms_sequence) | {lp.id}

    def failed_assets(self) -> frozenset:
        return frozenset(self._failed_assets)

    def is_failed(self, asset_id: str) -> bool:
        return asset_id in self._failed_assets


# ---------------------------------------------------------------------------
# Footprint helpers.
#
# These live here, next to the optical model, rather than in ``exposure.py``:
# they read only ``get_oms``/``has_roadm`` (both optical), and ``clear_failed``
# above needs ``lightpath_footprint``. Keeping them in ``exposure.py`` would
# force a lazy ``from .exposure import ...`` inside ``clear_failed``, and since
# ``exposure`` imports ``NetworkModel`` at module scope, the first
# ``clear_failed()`` call on a "standalone" optical model would drag in the
# entire IP layer. ``exposure.py`` re-exports all three, so its consumers are
# unaffected.
# ---------------------------------------------------------------------------


def two_way_lines(
    model: OpticalNetworkModel, oms_sequence: Tuple[str, ...],
) -> Tuple[str, ...]:
    """The lines a lightpath over *oms_sequence* lights: those it crosses, then their
    return lines, since it is two signals, one each way. A return line that parallel lines
    leave undecided is left out (see ``paired_reverse_oms``)."""
    back = (model.paired_reverse_oms(oms_id) for oms_id in oms_sequence)
    return (*oms_sequence, *(oms_id for oms_id in back if oms_id is not None))


def oms_seq_asset_set(
    model: OpticalNetworkModel, oms_sequence: Tuple[str, ...],
) -> FrozenSet[str]:
    """Expand an OMS-id sequence to {oms_ids} ∪ {fiber/amp/roadm uids}. Shared
    by IP-link expansion (in ``exposure.py``) and the routing/disjointness
    solvers, which work with OMS-sequences directly."""
    assets: set[str] = set()
    for oms_id in oms_sequence:
        assets.add(oms_id)
        oms = model.get_oms(oms_id)
        assets.update(oms.elements)
    return frozenset(assets)


def terminal_roadm_id(
    model: OpticalNetworkModel, oms_sequence: Tuple[str, ...],
) -> "str | None":
    """The drop ROADM at the end of *oms_sequence*, or None.

    Each importer OMS's ``elements`` start at ``roadm_<src>`` but omit the drop
    ROADM (``roadm_<dst>``), so ``oms_seq_asset_set`` never includes it. Callers
    that must reason about the whole physical footprint — e.g. failing the
    destination ROADM (S8-3) — add this. Returns None when the path drops into a
    bare transceiver (no ``roadm_<dst>`` registered), as in legacy toy models.
    """
    if not oms_sequence:
        return None
    last = model.get_oms(oms_sequence[-1])
    candidate = f"roadm_{last.dst_node_id}"
    return candidate if model.has_roadm(candidate) else None


def lightpath_footprint(
    model: OpticalNetworkModel, oms_sequence: Tuple[str, ...],
) -> FrozenSet[str]:
    """The full physical footprint of an OMS-sequence, in both directions: every OMS
    and its elements, the paired return OMS and their elements, and the terminal drop
    ROADM the OMS elements omit (S8-3).

    The return direction belongs here because a lightpath is bidirectional: its QoT is
    the worse of the two directions, so losing either fiber loses the lightpath. See
    ``paired_reverse_oms`` for the parallel-OMS case, where it cannot be identified."""
    assets = set(oms_seq_asset_set(model, two_way_lines(model, oms_sequence)))
    term = terminal_roadm_id(model, oms_sequence)
    if term is not None:
        assets.add(term)
    return frozenset(assets)


def oms_routing_assets(model: OpticalNetworkModel, oms_id: str) -> FrozenSet[str]:
    """What a route over *oms_id* depends on, for pruning against failed or avoided
    assets: the OMS's two-way footprint (including both end ROADMs) and its end nodes."""
    oms = model.get_oms(oms_id)
    return lightpath_footprint(model, (oms_id,)) | {oms.src_node_id, oms.dst_node_id}
