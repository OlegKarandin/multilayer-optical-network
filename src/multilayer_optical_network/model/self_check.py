"""Self-check: the model tests its own consistency and stops at the first broken rule.

Off in normal use, on in the test suite. Switch it on with OPTICAL_NET_SELF_CHECK=1 in
the environment, or `switched(True)` around a block of code. `broken_rules(model)` works
either way and reports without raising.

The rules here work everything out again from the model's raw records. They must not call
the functions they check (``lightpath_assets``, ``build_spectrum_state``, ...), or they
would repeat those functions' mistakes. Plain and slow is right.

Some bad states are legal, so rules differ in when they must hold. ``validate_plan``
builds clashing and overloaded networks on purpose, to report them: wavelength clashes and
overloads are therefore checked only on what a solver returns, and missing signal quality
never counts (it means "not computed yet").

This module holds the rules of the optical layer and must not import the IP layer; those
rules are in ``self_check_ip.py``.
"""
from __future__ import annotations

import math
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import (
    TYPE_CHECKING, Container, Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple,
)

if TYPE_CHECKING:
    from .assets import OMS
    from .optical_network import OpticalNetworkModel
    from .qot import QoTState


class Rule(str, Enum):
    OMS_LOOKUP = "oms_lookup"
    QOT_WITHOUT_LIGHTPATH = "qot_without_lightpath"
    OFF_GRID = "off_grid"
    IP_LINK_WITHOUT_LIGHTPATH = "ip_link_without_lightpath"
    IP_LINK_SITES = "ip_link_sites"
    SERVICE_PATH = "service_path"
    UP_DESPITE_FAILURE = "up_despite_failure"
    DOWN_WITHOUT_FAILURE = "down_without_failure"
    MARGIN = "margin"
    MODEL_DIFFERS = "model_differs"
    SHARED_REGISTRY = "shared_registry"
    FORBIDDEN_ASSET = "forbidden_asset"
    BROKEN_ROUTE = "broken_route"
    WAVELENGTH_CLASH = "wavelength_clash"
    REUSED_NOT_UP = "reused_not_up"
    PATHS_SHARE = "paths_share"
    OVERLOAD = "overload"


@dataclass(frozen=True)
class BrokenRule:
    rule: Rule
    asset_id: str
    detail: Mapping[str, object] = field(default_factory=dict)


class SelfCheckError(AssertionError):
    """The model broke one of its own rules: a bug in this package, or a caller that
    changed the private registries. ``broken`` holds the typed records."""

    def __init__(self, after: str, broken: Tuple[BrokenRule, ...]) -> None:
        super().__init__(f"after {after}: {broken}")
        self.after = after
        self.broken = broken


ENABLED = os.environ.get("OPTICAL_NET_SELF_CHECK") == "1"

# Every SelfCheckError raised so far. Some callers swallow all exceptions (commit_plan,
# actuate, recompute_if_possible), so a raised error alone could vanish.
raised: List[SelfCheckError] = []


@contextmanager
def switched(on: bool) -> Iterator[None]:
    global ENABLED
    before, ENABLED = ENABLED, on
    try:
        yield
    finally:
        ENABLED = before


def stop_if_broken(after: str, broken: Iterable[BrokenRule]) -> None:
    broken = tuple(broken)
    if broken:
        error = SelfCheckError(after, broken)
        raised.append(error)
        raise error


def broken_rules(model: "OpticalNetworkModel") -> Tuple[BrokenRule, ...]:
    """The rules that must hold after every change to *model* and do not."""
    return tuple(model._broken_rules())


def optical_rules(model: "OpticalNetworkModel") -> Iterator[BrokenRule]:
    yield from _oms_lookup(model)
    for lp_id in model._qot_state:
        if lp_id not in model._lightpaths:
            yield BrokenRule(Rule.QOT_WITHOUT_LIGHTPATH, lp_id)
    yield from _off_grid(model)


def _oms_by_ends(model: "OpticalNetworkModel") -> Dict[Tuple[str, str], Tuple[str, ...]]:
    ends: Dict[Tuple[str, str], Tuple[str, ...]] = {}
    for oms in model._oms.values():
        key = (oms.src_node_id, oms.dst_node_id)
        ends[key] = (*ends.get(key, ()), oms.id)
    return ends


def _return_line(by_ends: Dict[Tuple[str, str], Tuple[str, ...]],
                 oms: "OMS") -> Optional[str]:
    """The line back, or None when there is none or parallel lines leave it undecided."""
    back = by_ends.get((oms.dst_node_id, oms.src_node_id), ())
    there = by_ends[(oms.src_node_id, oms.dst_node_id)]
    return back[0] if len(back) == 1 and len(there) == 1 else None


def _oms_lookup(model: "OpticalNetworkModel") -> Iterator[BrokenRule]:
    expected, actual = _oms_by_ends(model), model._oms_by_ends
    for a, b in {**expected, **actual}:
        want, got = expected.get((a, b), ()), actual.get((a, b), ())
        if want != got:
            yield BrokenRule(Rule.OMS_LOOKUP, f"{a}->{b}", {"oms": want, "lookup": got})


_FREQ_TOLERANCE_HZ = 1e6      # far below any channel spacing, far above float error


def _off_grid(model: "OpticalNetworkModel") -> Iterator[BrokenRule]:
    """A model that carries a grid holds only lightpaths centred on one of its slots."""
    grid = model._grid
    if grid is None:
        return
    for lp in model._lightpaths.values():
        slot = round((lp.center_freq_hz - grid.anchor_hz) / grid.spacing_hz)
        offset = lp.center_freq_hz - (grid.anchor_hz + slot * grid.spacing_hz)
        if not 0 <= slot < grid.num_slots or abs(offset) > _FREQ_TOLERANCE_HZ:
            yield BrokenRule(Rule.OFF_GRID, lp.id, {
                "center_freq_hz": lp.center_freq_hz, "nearest_slot": slot,
                "offset_hz": offset})


# ------------------------------------------------------------ after a complete operation

def dependencies(model: "OpticalNetworkModel", oms_sequence: Iterable[str]) -> Set[str]:
    """Every asset a lightpath over *oms_sequence* needs: the lines it crosses with their
    equipment, the lines back, and the ROADM at every site on the way. With parallel lines
    between two sites nobody can tell which return line it uses, so none is counted."""
    by_ends = _oms_by_ends(model)
    needed: Set[str] = set()
    for oms_id in oms_sequence:
        oms = model._oms[oms_id]
        for line_id in (oms_id, _return_line(by_ends, oms)):
            if line_id is not None:
                needed.add(line_id)
                needed.update(model._oms[line_id].elements)
        needed.update(r for r in (f"roadm_{oms.src_node_id}", f"roadm_{oms.dst_node_id}")
                      if r in model._roadms)
    return needed


def _is_down(qot: Optional["QoTState"]) -> bool:
    return qot is not None and qot.margin_db == -math.inf


def up_despite_failure(model: "OpticalNetworkModel",
                       assets: Iterable[str]) -> Iterator[BrokenRule]:
    """Lightpaths that need one of the failed *assets* and are not marked down."""
    assets = frozenset(assets)
    for lp in model._lightpaths.values():
        hit = assets & (dependencies(model, lp.oms_sequence) | model._names_riding(lp.id))
        if hit and not _is_down(model._qot_state.get(lp.id)):
            yield BrokenRule(Rule.UP_DESPITE_FAILURE, lp.id, {"failed": tuple(sorted(hit))})


def down_without_failure(model: "OpticalNetworkModel") -> Iterator[BrokenRule]:
    """Lightpaths marked down although nothing they need has failed."""
    for lp in model._lightpaths.values():
        if _is_down(model._qot_state.get(lp.id)) and not model._failed_assets & (
                dependencies(model, lp.oms_sequence) | model._names_riding(lp.id)):
            yield BrokenRule(Rule.DOWN_WITHOUT_FAILURE, lp.id)


_MARGIN_TOLERANCE_DB = 1e-6


def margins_not_derived(model: "OpticalNetworkModel",
                        lp_ids: Iterable[str]) -> Iterator[BrokenRule]:
    """Lightpaths whose margin is not GSNR - the mode's requirement - the design margin.
    Not a standing rule: ``set_qot_state`` takes any number, and many tests use that."""
    for lp_id in lp_ids:
        qot = model._qot_state.get(lp_id)
        if qot is None:
            continue
        required = model.modes.get(model._lightpaths[lp_id].mode_id).required_gsnr_db
        expected = qot.gsnr_db - required - model.design_margin_db
        if not (expected == qot.margin_db
                or abs(expected - qot.margin_db) <= _MARGIN_TOLERANCE_DB):
            yield BrokenRule(Rule.MARGIN, lp_id, {
                "margin_db": qot.margin_db, "expected_db": expected, "gsnr_db": qot.gsnr_db,
                "required_gsnr_db": required, "design_margin_db": model.design_margin_db})


def after_recompute(model: "OpticalNetworkModel",
                    computed: Iterable[str]) -> Iterator[BrokenRule]:
    yield from up_despite_failure(model, model._failed_assets)
    yield from down_without_failure(model)
    yield from margins_not_derived(model, computed)


def differences(a: "OpticalNetworkModel", b: "OpticalNetworkModel") -> Iterator[BrokenRule]:
    """What *b* holds differently from *a*, over every attribute, so that a registry added
    to the model later is covered without touching this function."""
    for name in {**vars(a), **vars(b)}:
        if name == "_frozen":
            continue
        x, y = getattr(a, name, None), getattr(b, name, None)
        if x != y:
            detail = {}
            if isinstance(x, dict) and isinstance(y, dict):
                detail = {"ids": tuple(sorted(
                    str(k) for k in {**x, **y} if k not in x or k not in y or x[k] != y[k]))}
            yield BrokenRule(Rule.MODEL_DIFFERS, name, detail)


def bad_copy(original: "OpticalNetworkModel",
             copy: "OpticalNetworkModel") -> Iterator[BrokenRule]:
    yield from differences(original, copy)
    for name, value in vars(original).items():
        if isinstance(value, (dict, set)) and getattr(copy, name, None) is value:
            yield BrokenRule(Rule.SHARED_REGISTRY, name)


# ---------------------------------------------------------------- what a solver returns

# A lightpath carries traffic both ways, so it occupies its wavelength on the return line
# too (decided 2026-12-15). Wavelength booking does not do that yet. Turn this on together
# with that change: the solvers' answers are then checked in both directions.
WAVELENGTH_TAKEN_IN_BOTH_DIRECTIONS = False


def wavelength_clashes(
    model: "OpticalNetworkModel", lit: Mapping[str, Tuple[Tuple[str, ...], int]],
    new: Container[str], *, both_directions: bool,
) -> Iterator[BrokenRule]:
    """Lines where one of the *new* lightpaths shares its wavelength with another one.
    *lit* maps each lightpath, old or new, to the lines it crosses and its slot."""
    by_ends = _oms_by_ends(model)
    users: Dict[Tuple[str, int], List[str]] = {}
    for name, (oms_sequence, slot) in lit.items():
        lines = list(oms_sequence)
        if both_directions:
            back = (_return_line(by_ends, model._oms[oms_id]) for oms_id in oms_sequence)
            lines += [oms_id for oms_id in back if oms_id is not None]
        for oms_id in lines:
            users.setdefault((oms_id, slot), []).append(name)
    for (oms_id, slot), names in users.items():
        if len(names) > 1 and any(name in new for name in names):
            yield BrokenRule(Rule.WAVELENGTH_CLASH, oms_id,
                             {"slot": slot, "lightpaths": tuple(names)})
