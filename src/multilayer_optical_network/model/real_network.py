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
The networks GNPy builds for it are kept apart too: a what-if on the model that finds its
network already built would tell that the guess is right, by its speed and its silence.
Whoever adds a method keeps to this, also in error messages.
"""
from __future__ import annotations

import logging
import math
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Container, Iterable, Iterator, Mapping, Optional, Tuple

from ..gnpy_adapter.synthesize import NetworkCache, use_network_cache
from ..state_file import StateFileError, _read_json
from .assets import Lightpath
from .commit import Actuator, full_actuator
from .ip_routing import IPRoutingResult, simulate_ip_routing
from .network import NetworkModel
from .optical_network import two_way_lines
from .plan import PlanError, PlanOp, ProvisionLightpath, apply_op
from .qot_results import QoTResultStore
from .spectrum import SpectrumGrid
from .validate import recompute_if_possible
from .whatif import inject_failure


# More than this on one fibre is a break, for which there is ``RealNetwork.fail``. The signal
# is gone far below it, and at about 50 dB GNPy stops with an error on a line with several
# spans, which would leave other lightpaths without a result too. At 40 dB there is a result
# even with every fibre of a ten-span line at it (measured).
MAX_EXTRA_LOSS_DB = 40.0


class UnknownName(KeyError):
    """The caller named something the network does not have. Nothing was changed."""

    def __init__(self, kind: str, names: Iterable[str]) -> None:
        self.kind = kind
        self.names = tuple(names)
        super().__init__(kind, self.names)

    def __str__(self) -> str:
        return f"unknown {self.kind}: {list(self.names)}"


class BadLoss(ValueError):
    """An extra loss that is not a number from 0 to MAX_EXTRA_LOSS_DB. `names`: the fibres.
    Nothing was changed."""

    def __init__(self, names: Iterable[str]) -> None:
        self.names = tuple(names)
        super().__init__(self.names)

    def __str__(self) -> str:
        return (f"extra loss must be a number from 0 to {MAX_EXTRA_LOSS_DB:g} dB; for a break "
                f"use a failure instead: {list(self.names)}")


def _check_names(kind: str, names: Iterable[str], known: Container[str]) -> None:
    unknown = [name for name in dict.fromkeys(names) if name not in known]
    if unknown:
        raise UnknownName(kind, unknown)


def _is_db(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:               # an int too large for a float
        return False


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
    only when it has failed, and a lightpath whose signal is too weak is just down.

    A lightpath in `unread_lightpaths` could not be computed. It may be up or down, and
    `routing` counts it as up, so with any name in there `routing` may miss lost traffic."""
    failed_assets: Tuple[str, ...]      # sorted
    down_lightpaths: Tuple[str, ...]    # sorted; cut, or the signal too weak
    unread_lightpaths: Tuple[str, ...]  # sorted
    routing: IPRoutingResult


class RealNetwork:
    """A sealed copy of *model* with differences of its own; later changes to either do not
    reach the other.

    `extra_loss_db`: see ``set_extra_loss``. `failed_assets`: failed from the start, on top
    of those failed in the model. `design_margin_db`: what a signal needs above its mode's
    requirement to count as working; None keeps the model's. Raises UnknownName for a name
    the network does not have, BadLoss for a wrong loss and ValueError for a wrong margin."""

    def __init__(
        self, model: NetworkModel, *,
        extra_loss_db: Optional[Mapping[str, float]] = None,
        failed_assets: Iterable[str] = (),
        design_margin_db: Optional[float] = None,
    ) -> None:
        self._net = model.clone()
        self._results = QoTResultStore(max_results=512, ttl_seconds=600)
        # One is enough: only a change of a loss needs another network.
        self._gnpy_networks = NetworkCache(maxsize=1)
        # A stored signal can differ from a computed one (a state file made by another
        # version). Kept, it would jump at the first change that makes it stale, and so mark
        # the lines that were touched. So all are computed here, at the first reading.
        for lp_id in self._net._lightpaths:
            self._net._outdate_qot(lp_id)
        if design_margin_db is not None:
            if not _is_db(design_margin_db):
                raise ValueError("the design margin must be a finite number of dB, 0 or more")
            self._net.design_margin_db = design_margin_db
        self.set_extra_loss(extra_loss_db or {})
        self.fail(failed_assets)

    def _settle(self) -> None:
        """Compute the signals that changes have made stale. Changes only mark them, so many
        changes cost one computation, at the next reading."""
        with _gnpy_silent(), use_network_cache(self._gnpy_networks):
            recompute_if_possible(self._net, self._results)

    # ---------------------------------------------------------------- differences

    def set_extra_loss(self, extra_loss_db: Mapping[str, float]) -> None:
        """Set the extra loss of these fibres in dB; the others keep theirs. Each value is
        the total, not a change: the same call twice does no more than once, and 0 takes the
        extra loss away. It also replaces the extra loss that the records already hold for
        the fibre, so to add to that, give the sum. The most is MAX_EXTRA_LOSS_DB (40 dB) per
        fibre; use ``fail`` for a break. Raises UnknownName or BadLoss, and changes nothing,
        if one entry is wrong."""
        net = self._net
        _check_names("fiber", extra_loss_db, net._fibers)
        bad = [name for name, loss in extra_loss_db.items()
               if not _is_db(loss) or loss > MAX_EXTRA_LOSS_DB]
        if bad:
            raise BadLoss(bad)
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

    # ---------------------------------------------------------------- changes

    def apply(self, op: PlanOp) -> None:
        """Carry out one step of a plan. Raises PlanError when the step is refused, and then
        nothing has changed. Besides what the model refuses, a new lightpath is refused when
        its channel is in use on its way: the model may not know that."""
        changed = self._net.clone()
        apply_op(changed, op)
        if isinstance(op, ProvisionLightpath):
            self._check_channel_is_free(op.lightpath)
        self._net = changed

    def _check_channel_is_free(self, new: Lightpath) -> None:
        net, grid = self._net, SpectrumGrid.default()
        try:
            slot = grid.slot_of(new.center_freq_hz)
        except ValueError as exc:
            raise PlanError(f"provision: {exc}") from None
        lines = set(two_way_lines(net, new.oms_sequence))
        for lp in net.list_lightpaths():
            try:
                same_channel = grid.slot_of(lp.center_freq_hz) == slot
            except ValueError:          # outside the grid, so on no channel
                continue
            shared = lines.intersection(two_way_lines(net, lp.oms_sequence))
            if same_channel and shared:
                raise PlanError(
                    f"provision: in the real network the channel at "
                    f"{new.center_freq_hz / 1e12:g} THz is in use on {sorted(shared)}")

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
            unread_lightpaths=tuple(sorted(net._lightpaths.keys() - net._qot_state.keys())),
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


def both_networks(real: RealNetwork) -> Actuator:
    """An actuator for ``commit_plan``: each step goes to the real network first and then to
    the model. A step that either of them refuses is in neither."""
    def actuator(model: NetworkModel, op: PlanOp) -> bool:
        # Both raise if the model would refuse the step afterwards. A clone is never frozen.
        model._check_mutable()
        apply_op(model.clone(), op)
        real.apply(op)
        return full_actuator(model, op)
    return actuator


_START_KEYS = ("extra_loss_db", "failed_assets", "design_margin_db")


def load_real_network(model: NetworkModel, path: "str | Path") -> RealNetwork:
    """The real network that differs from *model* by what the JSON file at *path* holds:

        {"extra_loss_db": {"<fibre>": dB}, "failed_assets": ["<asset>"], "design_margin_db": dB}

    Every key may be left out; see ``RealNetwork`` for their meaning. Raises StateFileError,
    which names the file, on anything else in it."""
    try:
        return RealNetwork(model, **_start_differences(_read_json(path)))
    except (ValueError, UnknownName) as exc:    # ValueError: BadLoss, or not JSON
        raise StateFileError(f"real-network file {path}: {exc}") from exc


def _start_differences(data: object) -> dict:
    """Checked for its shape only, and no message repeats a value."""
    if not isinstance(data, dict):
        raise ValueError("it must hold a JSON object")
    unknown = [key for key in data if key not in _START_KEYS]
    if unknown:
        raise ValueError(f"unknown keys {unknown}; known are {list(_START_KEYS)}")
    if not isinstance(data.get("extra_loss_db", {}), dict):
        raise ValueError("extra_loss_db must be an object of fibre names and dB")
    failed = data.get("failed_assets", [])
    if not isinstance(failed, list) or not all(isinstance(name, str) for name in failed):
        raise ValueError("failed_assets must be a list of names")
    return data
