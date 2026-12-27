"""The real network next to the model: it can be measured and changed, never looked into.

The model holds what the records say. ``RealNetwork`` starts as a private copy of it plus
differences the records do not have: extra loss on fibres, failed assets, another design
margin. A caller sees of it what an operator sees of a live network: the signal quality at
the receivers. Where a loss sits has to be worked out by comparing such readings with
what-ifs on the model.

That is why there is no way to get the network out. Nothing here returns the private copy,
one of its records, or an answer computed from them that names a fibre with extra loss or
the element that limits a signal. The signal details GNPy gives per element go to a store
of this object only, and GNPy's own log messages, which name amplifiers, are held back.
Whoever adds a method keeps to this, also in error messages.
"""
from __future__ import annotations

import logging
import math
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Container, Iterable, Iterator, Mapping, Optional, Tuple

from .ip_routing import IPRoutingResult, simulate_ip_routing
from .network import NetworkModel
from .qot_results import QoTResultStore
from .validate import recompute_if_possible
from .whatif import inject_failure


class UnknownName(KeyError):
    """The caller named something the network does not have. Nothing was changed."""

    def __init__(self, kind: str, names: Iterable[str]) -> None:
        self.kind = kind
        self.names = tuple(names)
        super().__init__(kind, self.names)

    def __str__(self) -> str:
        return f"unknown {self.kind}: {list(self.names)}"


def _check_names(kind: str, names: Iterable[str], known: Container[str]) -> None:
    unknown = [name for name in dict.fromkeys(names) if name not in known]
    if unknown:
        raise UnknownName(kind, unknown)


def _is_db(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


@contextmanager
def _gnpy_silent() -> Iterator[None]:
    """GNPy logs a warning with the name of an amplifier that cannot make up for the loss
    before it. The level is inherited by all of GNPy's loggers."""
    logger = logging.getLogger("gnpy")
    before = logger.level
    logger.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        logger.setLevel(before)


@dataclass(frozen=True)
class Measurement:
    """What a receiver shows. `gsnr_db` is None when there is no light or no result;
    `working` is False when the lightpath is cut or its signal too weak for its mode, and
    None when there is no result."""
    lightpath_id: str
    mode_id: str
    gsnr_db: Optional[float]
    working: Optional[bool]


@dataclass(frozen=True)
class RealStatus:
    """What an operator sees without measuring. Extra loss is not in it: a fibre is listed
    only when it has failed, and a lightpath whose signal is too weak is just down."""
    failed_assets: Tuple[str, ...]      # sorted
    down_lightpaths: Tuple[str, ...]    # sorted; cut, or the signal too weak
    routing: IPRoutingResult


class RealNetwork:
    """A sealed copy of *model* with differences of its own; later changes to either do not
    reach the other.

    `extra_loss_db`: see ``set_extra_loss``. `failed_assets`: failed from the start, on top
    of those failed in the model. `design_margin_db`: what a signal needs above its mode's
    requirement to count as working; None keeps the model's. Raises UnknownName for a name
    the network does not have and ValueError for a number that is negative or not finite."""

    def __init__(
        self, model: NetworkModel, *,
        extra_loss_db: Optional[Mapping[str, float]] = None,
        failed_assets: Iterable[str] = (),
        design_margin_db: Optional[float] = None,
    ) -> None:
        self._net = model.clone()
        self._results = QoTResultStore(max_results=512, ttl_seconds=600)
        if design_margin_db is not None:
            self._set_design_margin(design_margin_db)
        self.set_extra_loss(extra_loss_db or {})
        self.fail(failed_assets)

    def _set_design_margin(self, design_margin_db: float) -> None:
        if not _is_db(design_margin_db):
            raise ValueError("the design margin must be a finite number of dB, 0 or more")
        net = self._net
        shift = net.design_margin_db - design_margin_db
        net.design_margin_db = design_margin_db
        for lp_id, state in list(net._qot_state.items()):
            if math.isfinite(state.margin_db):
                net.set_qot_state(lp_id, replace(state, margin_db=state.margin_db + shift))

    def _settle(self) -> None:
        """Compute the signals that changes have made stale. Changes only mark them, so many
        changes cost one computation, at the next reading."""
        with _gnpy_silent():
            recompute_if_possible(self._net, self._results)

    # ---------------------------------------------------------------- differences

    def set_extra_loss(self, extra_loss_db: Mapping[str, float]) -> None:
        """Set the extra loss of these fibres in dB; the others keep theirs. Each value is
        the total, not a change: the same call twice does no more than once, and 0 takes the
        extra loss away. Raises UnknownName or ValueError, and changes nothing, if one entry
        is wrong."""
        net = self._net
        _check_names("fiber", extra_loss_db, net._fibers)
        bad = [name for name, loss in extra_loss_db.items() if not _is_db(loss)]
        if bad:
            raise ValueError(f"extra loss must be a finite number of dB, 0 or more: {bad}")
        for fiber_id, loss in extra_loss_db.items():
            present = net.get_fiber(fiber_id).extra_loss_db
            if loss == present:
                continue
            # Down to zero first: adding the difference would leave a rounding error.
            if present:
                net.apply_loss_delta(fiber_id, -present)
            net.apply_loss_delta(fiber_id, loss)

    def _failure_names(self, asset_ids: Iterable[str]) -> Tuple[str, ...]:
        """The names as they fail: a site stands for its ROADM."""
        net = self._net
        names = {a: net._failure_name(a) for a in asset_ids}
        unknown = [a for a, name in names.items() if not net._can_fail(name)]
        if unknown:
            raise UnknownName("asset", unknown)
        return tuple(dict.fromkeys(names.values()))

    def fail(self, asset_ids: Iterable[str]) -> Tuple[str, ...]:
        """Cut or switch off these assets (fibres, amplifiers, ROADMs, OMS, lightpaths, IP
        links or sites) and return their names, a site as its ROADM. Every lightpath that
        needs one of them goes down. Raises UnknownName, and then nothing has failed."""
        # Not mark_failed: that alone takes no lightpath down.
        return inject_failure(self._net, self._failure_names(asset_ids)).failed_assets

    def repair(self, asset_ids: Iterable[str]) -> Tuple[str, ...]:
        """Mend these assets and return the names of those that had failed; for the others
        nothing changes. Extra loss stays. Raises UnknownName, and then nothing is mended."""
        mended = tuple(name for name in self._failure_names(asset_ids)
                       if self._net.is_failed(name))
        if mended:                      # clear_failed(()) would mend everything
            self._net.clear_failed(mended)
        return mended

    # ---------------------------------------------------------------- readings

    def measure(self, lightpath_ids: Optional[Iterable[str]] = None) -> Tuple[Measurement, ...]:
        """The signal of each named lightpath, in the order asked; None means all of them.
        Raises UnknownName."""
        net = self._net
        ids = tuple(net._lightpaths if lightpath_ids is None else lightpath_ids)
        _check_names("lightpath", ids, net._lightpaths)
        self._settle()
        return tuple(self._measurement(lp_id) for lp_id in ids)

    def _measurement(self, lp_id: str) -> Measurement:
        mode_id = self._net.get_lightpath(lp_id).mode_id
        try:
            state = self._net.get_qot_state(lp_id)
        except LookupError:
            return Measurement(lp_id, mode_id, gsnr_db=None, working=None)
        return Measurement(lp_id, mode_id,
                           gsnr_db=state.gsnr_db if math.isfinite(state.gsnr_db) else None,
                           working=state.mode_feasible)

    def status(self) -> RealStatus:
        """What has failed, what is down, and which traffic is lost."""
        self._settle()
        net = self._net
        return RealStatus(
            failed_assets=tuple(sorted(net.failed_assets())),
            down_lightpaths=tuple(sorted(
                lp_id for lp_id, state in net._qot_state.items() if not state.mode_feasible)),
            routing=simulate_ip_routing(net))


@dataclass(frozen=True)
class FailureSync:
    """All sorted. `skipped`: failed in the real network, unknown to the model."""
    added: Tuple[str, ...]
    cleared: Tuple[str, ...]
    skipped: Tuple[str, ...]


def sync_failures(
    model: NetworkModel, real: RealNetwork, *, store: QoTResultStore,
) -> FailureSync:
    """Make the model's failed assets those of the real network, and compute the model's
    signals again. Only what ``RealNetwork.status`` shows is passed on, so no extra loss."""
    there, here = real._net.failed_assets(), model.failed_assets()
    new = sorted(there - here)
    added = tuple(name for name in new if model._can_fail(name))
    cleared = tuple(sorted(here - there))
    if cleared:                         # clear_failed(()) would clear everything
        model.clear_failed(cleared)
    if added:
        inject_failure(model, added)
    recompute_if_possible(model, store)
    return FailureSync(added, cleared, tuple(name for name in new if name not in added))
