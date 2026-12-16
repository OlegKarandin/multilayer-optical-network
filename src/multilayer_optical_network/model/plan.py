"""A plan is an ordered sequence of typed operations. Each op mutates a branch
model in place via apply_op; replay applies a whole plan to a fresh clone so the
input model is never touched. validate_plan/commit_plan drive these.

Decision 1 (plan doc): modelling a plan as a *sequence replayed op-by-op* — not a
before/after pair — is what makes "check every intermediate state" concrete. The
make-before-break overlap is not a special construction: it is simply the state
between a provision and its matching teardown, where both channels exist and
loading_from_model already returns both.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional, Tuple, Union

from .assets import Lightpath
from .ip_assets import IPLink
from .network import NetworkModel


@dataclass(frozen=True)
class ProvisionLightpath:
    """Light a new lightpath; optionally bind and bring up an IP link on it."""
    lightpath: Lightpath
    ip_link: Optional[IPLink] = None


@dataclass(frozen=True)
class TeardownLightpath:
    lightpath_id: str


@dataclass(frozen=True)
class RerouteService:
    service_id: str
    ip_path: Tuple[str, ...]
    which: str = "working"


@dataclass(frozen=True)
class SetModulationFormat:
    lightpath_id: str
    mode_id: str


PlanOp = Union[ProvisionLightpath, TeardownLightpath, RerouteService, SetModulationFormat]


@dataclass(frozen=True)
class Plan:
    ops: Tuple[PlanOp, ...]


class PlanError(ValueError):
    """A plan op references something the model does not contain, or is malformed.
    validate_plan / commit_plan catch this and surface it as a typed INVALID_PLAN
    result rather than propagating an exception (CLAUDE.md: results are structured,
    never prose)."""


def apply_op(model: NetworkModel, op: PlanOp) -> None:
    """Apply a single op to model in place. Raises PlanError on a bad reference or
    a duplicate provision, and then leaves the model as it was. The duplicate-id guard lives here (not in the validator)
    so the live single-op mutation tools reject a duplicate identically."""
    if isinstance(op, ProvisionLightpath):
        if op.lightpath.id in model._lightpaths:
            raise PlanError(
                f"provision: lightpath {op.lightpath.id!r} already exists")
        if op.ip_link is not None and op.ip_link.id in model._ip_links:
            raise PlanError(
                f"provision: ip_link {op.ip_link.id!r} already exists")
        quality = dict(model._qot_state)
        try:
            model.add_lightpath(op.lightpath)
        except (ValueError, KeyError) as exc:
            raise PlanError(f"provision: {exc}") from exc
        if op.ip_link is not None:
            # Bind the IP link to the just-provisioned lightpath, regardless of
            # whatever lightpath_id the caller put on it.
            try:
                model.add_ip_link(replace(op.ip_link, lightpath_id=op.lightpath.id))
            except ValueError as exc:
                # Undo the lightpath, and what lighting it did to its neighbours.
                model.remove_lightpath(op.lightpath.id)
                model._qot_state.update(quality)
                raise PlanError(f"provision: {exc}") from exc
    elif isinstance(op, TeardownLightpath):
        if op.lightpath_id not in model._lightpaths:
            raise PlanError(f"teardown: unknown lightpath {op.lightpath_id!r}")
        model.remove_lightpath(op.lightpath_id)
    elif isinstance(op, RerouteService):
        if op.service_id not in model._services:
            raise PlanError(f"reroute: unknown service {op.service_id!r}")
        if op.which == "working":
            setter = model.set_service_working_path
        elif op.which == "protection":
            setter = model.set_service_protection_path
        else:
            raise PlanError(f"reroute {op.service_id!r}: unrecognized which {op.which!r}")
        try:
            setter(op.service_id, tuple(op.ip_path))
        except ValueError as exc:
            raise PlanError(f"reroute {op.service_id!r}: {exc}") from exc
    elif isinstance(op, SetModulationFormat):
        if op.lightpath_id not in model._lightpaths:
            raise PlanError(f"set_modulation_format: unknown lightpath {op.lightpath_id!r}")
        try:
            model.set_lightpath_mode(op.lightpath_id, op.mode_id)
        except KeyError as exc:
            raise PlanError(f"set_modulation_format: unknown mode {op.mode_id!r}") from exc
    else:  # pragma: no cover - exhaustive
        raise PlanError(f"unknown op {op!r}")


def replay(model: NetworkModel, plan: Plan) -> NetworkModel:
    """Apply a whole plan to a fresh clone and return it. Input model untouched."""
    work = model.clone()
    for op in plan.ops:
        apply_op(work, op)
    return work


def service_oms_sequence(model: NetworkModel, ip_path: Tuple[str, ...]) -> Tuple[str, ...]:
    """Concatenate the OMS sequences of the lightpaths under an IP path. Used by
    the disjointness-collapse check to map IP working/protection paths to the
    OMS-sequence form check_disjointness audits. A dangling ip-link id (left
    by remove_lightpath/remove_ip_link, a documented valid state) contributes
    no OMS rather than raising."""
    seq: list[str] = []
    for ip_id in ip_path:
        lp_id = model.get_ip_link_lightpath_id(ip_id)
        if lp_id is None:
            continue
        seq.extend(model.get_lightpath(lp_id).oms_sequence)
    return tuple(seq)


def _fields(what: str, raw: object, *known: str) -> dict:
    if not isinstance(raw, dict):
        raise PlanError(f"{what} must be a dict, got {raw!r}")
    unknown = [key for key in raw if key not in known]
    if unknown:
        raise PlanError(f"{what}: unknown keys {unknown}; known are {known}")
    return raw


def _names(what: str, raw: object) -> Tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        raise PlanError(f"{what} must be a list of names, got {raw!r}")
    return tuple(raw)


def _op_from_dict(raw: object) -> PlanOp:
    kind = raw["op"] if isinstance(raw, dict) else None
    if kind == "provision_lightpath":
        _fields(kind, raw, "op", "lightpath", "ip_link")
        lp = _fields("lightpath", raw["lightpath"],
                     "id", "oms_sequence", "mode_id", "center_freq_hz")
        lightpath = Lightpath(
            id=lp["id"], oms_sequence=_names("oms_sequence", lp["oms_sequence"]),
            mode_id=lp["mode_id"], center_freq_hz=lp["center_freq_hz"])
        if raw.get("ip_link") is None:
            return ProvisionLightpath(lightpath=lightpath)
        link = _fields("ip_link", raw["ip_link"], "id", "a_router", "z_router", "lightpath_id")
        return ProvisionLightpath(lightpath=lightpath, ip_link=IPLink(
            id=link["id"], a_router=link["a_router"], z_router=link["z_router"],
            lightpath_id=lightpath.id))
    if kind == "teardown_lightpath":
        _fields(kind, raw, "op", "lightpath_id")
        return TeardownLightpath(lightpath_id=raw["lightpath_id"])
    if kind == "reroute_service":
        _fields(kind, raw, "op", "service_id", "ip_path", "which")
        return RerouteService(service_id=raw["service_id"],
                              ip_path=_names("ip_path", raw["ip_path"]),
                              which=raw.get("which", "working"))
    if kind == "set_modulation_format":
        _fields(kind, raw, "op", "lightpath_id", "mode_id")
        return SetModulationFormat(lightpath_id=raw["lightpath_id"], mode_id=raw["mode_id"])
    raise PlanError(f"unknown op kind {kind!r} in {raw!r}")


def plan_from_dict(data: dict) -> Plan:
    """Parse the MCP-facing plan JSON into typed ops.

    {"ops": [
      {"op": "provision_lightpath",
       "lightpath": {id, oms_sequence, mode_id, center_freq_hz},
       "ip_link": {id, a_router, z_router} | null},
      {"op": "teardown_lightpath", "lightpath_id": ...},
      {"op": "reroute_service", "service_id": ..., "ip_path": [...],
       "which": "working"|"protection"  # optional, defaults "working"},
      {"op": "set_modulation_format", "lightpath_id": ..., "mode_id": ...}]}

    Raises PlanError, never a raw KeyError or TypeError, on anything it cannot read: a
    missing key, and also an unknown one, since a misspelt optional key would silently mean
    something else. An empty list of ops is a valid plan: it checks the network as it is.
    """
    if not isinstance(data, dict) or not isinstance(data.get("ops"), (list, tuple)):
        raise PlanError(f"a plan is a dict with a list under 'ops', got {data!r}")
    ops: list[PlanOp] = []
    for i, raw in enumerate(data["ops"]):
        try:
            ops.append(_op_from_dict(raw))
        except PlanError as exc:
            raise PlanError(f"op {i}: {exc}") from exc
        except KeyError as exc:
            raise PlanError(f"op {i}: malformed plan: missing key {exc}") from exc
    return Plan(ops=tuple(ops))
