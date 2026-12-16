from __future__ import annotations
import time
import uuid
from collections import OrderedDict
from typing import Dict, Optional
from .network import NetworkModel


class SnapshotStore:
    def __init__(
        self,
        initial: NetworkModel,
        max_snapshots: int | None = None,
        ttl_seconds: float | None = None,
    ) -> None:
        self._current = initial
        self._snapshots: OrderedDict[str, NetworkModel] = OrderedDict()
        self._created_at: Dict[str, float] = {}
        if max_snapshots is not None and max_snapshots < 1:
            raise ValueError(
                f"max_snapshots must be >= 1 (or None for unbounded), got {max_snapshots!r}"
            )
        self._max = max_snapshots
        self._ttl = ttl_seconds
        # The id of the snapshot `_current` was branched/restored from -- the
        # one id that must survive cap/TTL eviction. Without this, a long
        # exploratory session (many create/branch/put calls elsewhere on the
        # same store) can silently evict your OWN active branch's stored
        # point, making snapshot_restore/get/diff on it fail even though you
        # never stopped working on it. `create()` doesn't touch this: it
        # doesn't change what's current, just records a copy of it.
        self._current_id: Optional[str] = None

    def _store(self, sid: str, model: NetworkModel) -> None:
        model.freeze()
        self._snapshots[sid] = model
        self._created_at[sid] = time.monotonic()
        while self._max is not None and len(self._snapshots) > self._max:
            if not self._evict_oldest(keep=sid):
                break

    def _evict_oldest(self, keep: str) -> bool:
        """Pop the oldest snapshot that is neither `_current_id` nor *keep*, the one just
        stored: its id is about to be handed out. Returns False if there is none, so a
        store of one holds two while both are in use."""
        for sid in self._snapshots:               # OrderedDict: insertion order
            if sid not in (self._current_id, keep):
                self._snapshots.pop(sid)
                self._created_at.pop(sid, None)
                return True
        return False

    def current(self) -> NetworkModel:
        return self._current

    def create(self) -> str:
        """Register the current model as a new snapshot. Identical to
        put(current()) -- kept as a separate name because it reads better at
        call sites that mean "checkpoint where I am now"."""
        return self.put(self._current)

    def restore(self, sid: str) -> None:
        self.reap()
        self._current = self._snapshots[sid].clone()
        self._current_id = sid

    def branch(self, parent_id: str) -> str:
        """Move current() onto parent_id's stored state and protect that id
        from eviction. Mints NO new id -- collapsed onto restore(), which
        already does everything a "branch" needs: clone into current() (so
        mutating current() can't alias the stored point), and mark parent_id
        as the one id that survives cap/TTL eviction. To branch onto a fresh,
        distinct point, create() one first, then branch(that_id)."""
        self.restore(parent_id)
        return parent_id

    def get(self, sid: str) -> NetworkModel:
        """Return the stored snapshot. Already frozen at write time (_store),
        so callers can read it but cannot mutate it -- mutate via
        branch()/current() or the returned model's own clone()."""
        return self._snapshots[sid]

    def reap(self) -> None:
        if self._ttl is None:
            return
        now = time.monotonic()
        expired = [sid for sid, t in self._created_at.items()
                  if sid != self._current_id and now - t > self._ttl]
        for sid in expired:
            self._snapshots.pop(sid, None)
            self._created_at.pop(sid, None)

    def put(self, model: NetworkModel) -> str:
        """Register an externally-constructed model under a fresh id (stores a
        clone, so later mutation of the argument cannot corrupt the snapshot).
        commit_plan records a commit's intended end-state this way, for reconcile."""
        self.reap()
        sid = uuid.uuid4().hex
        self._store(sid, model.clone())
        return sid

    def diff(self, a_id: str, b_id: str) -> dict:
        return diff_models(self._snapshots[a_id], self._snapshots[b_id])


def diff_models(a: NetworkModel, b: NetworkModel) -> dict:
    """Structured per-registry delta between two model objects. Snapshot-agnostic
    (a free function, not a store method) so reconcile can diff live-vs-intended
    model objects without first registering both as snapshots."""
    return {
        "fiber_types": _delta(a._fiber_types, b._fiber_types),
        "fibers": _delta(a._fibers, b._fibers),
        "amplifiers": _delta(a._amplifiers, b._amplifiers),
        "roadms": _delta(a._roadms, b._roadms),
        "transceivers": _delta(a._transceivers, b._transceivers),
        "oms": _delta(a._oms, b._oms),
        "lightpaths": _delta(a._lightpaths, b._lightpaths),
        "ip_links": _delta(a._ip_links, b._ip_links),
        "routers": _delta(a._routers, b._routers),
        "services": _delta(a._services, b._services),
        "srlgs": _delta(a._srlgs, b._srlgs),
        "risk_groups": _delta(a._risk_groups, b._risk_groups),
        "qot_state": _delta(a._qot_state, b._qot_state),
        "failed_assets": _delta_set(a._failed_assets, b._failed_assets),
    }


def _delta(a: dict, b: dict) -> dict:
    a_keys, b_keys = set(a), set(b)
    return {
        "added": tuple(sorted(b_keys - a_keys)),
        "removed": tuple(sorted(a_keys - b_keys)),
        "modified": tuple(sorted(k for k in a_keys & b_keys if a[k] != b[k])),
    }


def _delta_set(a: set, b: set) -> dict:
    return {
        "added": tuple(sorted(b - a)),
        "removed": tuple(sorted(a - b)),
        "modified": (),
    }
