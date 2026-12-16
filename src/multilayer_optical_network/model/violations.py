"""Agent-visible JSON schema for validate_plan/commit_plan's violation output.

A discriminated union of flat Pydantic models -- one per ViolationType in
validate.py, with validate.py's `detail` dict keys promoted to top-level
fields matching each finding-builder's dict literal 1:1 (see validate.py's
_mode_infeasible_findings, _spectrum_clash_findings, _ip_findings,
_disjointness_findings, _protection_viability_findings,
_protection_oversubscription_findings, and the INVALID_PLAN construction site
in validate_plan itself).

The tool server (a separate repository) annotates its tools to return
`ValidationReportModel` / `CommitResultModel`, so that FastMCP publishes a real
outputSchema. The tools themselves return the plain dicts views.py builds, and
FastMCP validates those only when it serves a real client. A mismatch would
therefore show up late; tests/model/test_views.py checks that the dicts match
these models field-for-field.
"""
from __future__ import annotations

from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, Field, PlainSerializer, WithJsonSchema

from .json_safety import safe_float

# A float that serializes to the RFC-8259-safe "-Infinity"/"Infinity"/"NaN"
# string sentinel ONLY when dumped in JSON mode (model_dump(mode="json") or
# model_dump_json()); model_dump() in python mode (and all internal access)
# keeps the real float, including a non-finite one -- mirrors json_safety's
# "only the outgoing dict is sanitized" contract.
#
# PlainSerializer's `return_type` only affects the model's *serialization*-mode
# JSON schema (model_json_schema(mode="serialization")); FastMCP publishes the
# tool's *validation*-mode schema (Tool.output_schema), which otherwise still
# claims a bare `{"type": "number"}` even though the real wire value for a
# non-finite margin is the JSON string "-Infinity"/"Infinity"/"NaN". The
# WithJsonSchema override below makes the *published* schema honest about
# both shapes it can actually emit.
SafeFloat = Annotated[
    float,
    PlainSerializer(safe_float, return_type=Union[float, str], when_used="json"),
    WithJsonSchema({
        "anyOf": [
            {"type": "number"},
            {"type": "string", "enum": ["Infinity", "-Infinity", "NaN"]},
        ]
    }),
]


class _ViolationBase(BaseModel):
    state_index: int
    asset_id: Optional[str] = None
    transient: bool


class ModeInfeasibleViolation(_ViolationBase):
    """Fields match validate.py's _mode_infeasible_findings detail dict."""
    type: Literal["mode_infeasible"] = "mode_infeasible"
    margin_db: SafeFloat
    gsnr_db: SafeFloat
    required_gsnr_db: SafeFloat
    # Required (no default): _mode_infeasible_detail, which builds every
    # MODE_INFEASIBLE finding, always sets it from model.design_margin_db.
    design_margin_db: SafeFloat
    deficit_db: SafeFloat
    feasible_downshift_modes: list[str]


class SpectrumClashViolation(_ViolationBase):
    """Fields match validate.py's _spectrum_clash_findings detail dict."""
    type: Literal["spectrum_clash"] = "spectrum_clash"
    slot: int
    lightpaths: list[str]
    retune_candidates: dict[str, list[int]]


class IpLinkOverloadViolation(_ViolationBase):
    """Fields match validate.py's _ip_findings IP_LINK_OVERLOAD detail dict.
    `from_router`: the router the overloaded direction leaves from."""
    type: Literal["ip_link_overload"] = "ip_link_overload"
    from_router: str
    utilization: SafeFloat
    offered_gbps: SafeFloat
    capacity_gbps: SafeFloat
    offload_gbps: SafeFloat


class DroppedTrafficViolation(_ViolationBase):
    """Fields match validate.py's _ip_findings DROPPED_TRAFFIC detail dict."""
    type: Literal["dropped_traffic"] = "dropped_traffic"
    reason: str
    on_link: str
    demand_gbps: SafeFloat


class DisjointnessCollapseViolation(_ViolationBase):
    """Fields match validate.py's _disjointness_findings detail dict."""
    type: Literal["disjointness_collapse"] = "disjointness_collapse"
    basis: str
    level: str
    level_applied: bool
    shared_assets: list[str]
    shared_groups: list[str]


class ProtectionNotViableViolation(_ViolationBase):
    """Fields match validate.py's _protection_viability_findings detail dict."""
    type: Literal["protection_not_viable"] = "protection_not_viable"
    demand_gbps: SafeFloat
    protection_capacity_gbps: SafeFloat
    dead_links: list[str]
    bottleneck_link: Optional[str] = None


class ProtectionOversubscribedViolation(_ViolationBase):
    """Fields match validate.py's _protection_oversubscription_findings detail dict.
    `from_router`: the router the oversubscribed direction leaves from."""
    type: Literal["protection_oversubscribed"] = "protection_oversubscribed"
    from_router: str
    working_gbps: SafeFloat
    reserved_gbps: SafeFloat
    capacity_gbps: SafeFloat
    overflow_gbps: SafeFloat
    reserving_services: list[str]


class CompositionErrorViolation(_ViolationBase):
    """Fields match objective.verify_and_reseed's detail dict: the exact check of an
    accepted placement's estimated lightpaths, not a validate_plan finding.
    `error_db` is composed - exact, positive when the estimate was optimistic.
    `bound_db` is `gnpy_adapter.composition.COMPOSITION_ERROR_BOUND_DB` at the time of
    the check."""
    type: Literal["composition_error"] = "composition_error"
    composed_gsnr_db: SafeFloat
    exact_gsnr_db: SafeFloat
    error_db: SafeFloat
    bound_db: SafeFloat


class InvalidPlanViolation(_ViolationBase):
    """Fields match validate.py's INVALID_PLAN construction in validate_plan
    (message/op_index) and server.py's own exception-path dict (message
    only, no op_index -- that path isn't tied to a specific op)."""
    type: Literal["invalid_plan"] = "invalid_plan"
    message: str
    op_index: Optional[int] = None


ViolationModel = Annotated[
    Union[
        ModeInfeasibleViolation, SpectrumClashViolation, IpLinkOverloadViolation,
        DroppedTrafficViolation, DisjointnessCollapseViolation,
        ProtectionNotViableViolation, ProtectionOversubscribedViolation,
        CompositionErrorViolation, InvalidPlanViolation,
    ],
    Field(discriminator="type"),
]


class ValidationReportModel(BaseModel):
    ok: bool
    num_states: int
    violations: list[ViolationModel]
    # Non-transient findings already present before the plan was applied
    # (baseline="standing" only; empty under the default baseline="absolute").
    # Same per-violation shape as `violations` -- never counted against `ok`.
    pre_existing: list[ViolationModel] = []


class OpFailureModel(BaseModel):
    op_index: int
    op: str
    error: str


class CommitResultModel(BaseModel):
    status: str
    dry_run: bool
    applied_ops: int
    failed_ops: int
    intended_snapshot_id: Optional[str] = None
    validation: Optional[ValidationReportModel] = None
    diff: Optional[dict] = None
    failures: list[OpFailureModel] = []
