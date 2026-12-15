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

import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Dict, Iterable, Iterator, List, Mapping, Tuple

if TYPE_CHECKING:
    from .optical_network import OpticalNetworkModel


class Rule(str, Enum):
    OMS_LOOKUP = "oms_lookup"
    QOT_WITHOUT_LIGHTPATH = "qot_without_lightpath"
    OFF_GRID = "off_grid"
    IP_LINK_WITHOUT_LIGHTPATH = "ip_link_without_lightpath"
    IP_LINK_SITES = "ip_link_sites"
    SERVICE_PATH = "service_path"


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
