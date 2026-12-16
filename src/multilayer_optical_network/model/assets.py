from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Tuple


class Direction(str, Enum):
    FORWARD = "forward"
    BACKWARD = "backward"


@dataclass(frozen=True)
class FiberType:
    type_variety: str
    loss_coef_db_per_km: float
    dispersion: float = 1.67e-05    # s/m/m
    effective_area: float = 83e-12  # m^2 (SSMF reference; GNPy derives gamma from it)
    pmd_coef: float = 1.265e-15     # s/sqrt(m)


@dataclass(frozen=True)
class Fiber:
    id: str
    a_end: str
    z_end: str
    length_km: float
    type_variety: str
    extra_loss_db: float = 0.0


@dataclass(frozen=True)
class Amplifier:
    id: str
    type_variety: str
    gain_db: float
    nf_db: float
    tilt_db: float = 0.0


@dataclass(frozen=True)
class ROADM:
    id: str
    target_pch_out_db: float = -20.0
    # S3-2 follow-up: per-instance add/drop OSNR penalty. Default matches the
    # historical ROADM_ADD_DROP_OSNR module constant in synthesize.py.
    add_drop_osnr_db: float = 33.0


@dataclass(frozen=True)
class Transceiver:
    id: str
    site: str


@dataclass(frozen=True)
class TransceiverMode:
    id: str
    bitrate_gbps: float
    required_gsnr_db: float
    symbol_rate_baud: float
    channel_spacing_hz: float
    # S2-4 follow-up: probe spectral shape (Nyquist roll-off), sourced per mode
    # instead of the adapter's historical hardcoded 0.15 scalar. Default matches
    # that historical constant so every existing construction is unaffected.
    roll_off: float = 0.15

    @property
    def signal(self) -> Tuple[float, float]:
        """What the line sees of a mode: modes that agree here have the same GSNR and
        disturb their neighbours alike."""
        return self.symbol_rate_baud, self.roll_off


@dataclass(frozen=True)
class OMS:
    id: str
    src_node_id: str
    dst_node_id: str
    elements: Tuple[str, ...]


@dataclass(frozen=True)
class Lightpath:
    id: str
    oms_sequence: Tuple[str, ...]
    mode_id: str
    center_freq_hz: float


@dataclass(frozen=True)
class SRLG:
    id: str
    asset_ids: Tuple[str, ...]


@dataclass(frozen=True)
class RiskGroup:
    id: str
    asset_ids: Tuple[str, ...]
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # S1-1: frozen=True only blocks rebinding the attribute, not mutating a
        # dict stored in it. Wrap a *copy* of the incoming mapping in a read-only
        # MappingProxyType so the frozen risk group is genuinely immutable and the
        # caller's original dict is not a live backdoor.
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata))
        )
