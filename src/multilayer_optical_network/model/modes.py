from __future__ import annotations
import functools
import importlib.resources
from pathlib import Path
from typing import Iterable, Tuple
import yaml
from .assets import TransceiverMode


class ModeRegistry:
    def __init__(self, modes: Iterable[TransceiverMode]) -> None:
        self._by_id = {m.id: m for m in modes}

    def get(self, mode_id: str) -> TransceiverMode:
        return self._by_id[mode_id]

    def list(self) -> Tuple[TransceiverMode, ...]:
        return tuple(self._by_id.values())

    # GSNR depends on a mode only through its signal (``TransceiverMode.signal``), so one
    # mode per signal is enough to measure with.

    def signals(self) -> Tuple[TransceiverMode, ...]:
        """The first mode of each signal, in the order of the registry."""
        first: dict = {}
        for mode in self._by_id.values():
            first.setdefault(mode.signal, mode)
        return tuple(first.values())

    def same_signal(self, mode_id: str) -> TransceiverMode:
        """The mode that stands for *mode_id* in ``signals()``."""
        signal = self._by_id[mode_id].signal
        return next(m for m in self._by_id.values() if m.signal == signal)

    def noisiest(self) -> TransceiverMode:
        """The mode that disturbs its neighbours most: the one with the lowest symbol rate,
        since every channel has the same power and a slow one concentrates it."""
        return min(self.signals(), key=lambda m: m.symbol_rate_baud)

    def feasible(self, gsnr_db: float, *, measured_with: str) -> Tuple[TransceiverMode, ...]:
        """The modes that work at a GSNR (less any margin) measured with the signal of
        *measured_with*. Faster modes are left out: their GSNR would be lower. A slower one
        has a higher GSNR on the same path, so it works at least as well."""
        rate = self._by_id[measured_with].symbol_rate_baud
        return tuple(m for m in self._by_id.values()
                     if m.symbol_rate_baud <= rate and m.required_gsnr_db <= gsnr_db)


def load_modulation_formats(yaml_path: Path) -> ModeRegistry:
    raw = yaml.safe_load(Path(yaml_path).read_text(encoding="utf-8"))
    spacing_hz = float(raw["channel_spacing_ghz"]) * 1e9
    # S2-4: symbol rate is read per-format so future multi-baud formats (1.2T at
    # 140 Gbaud alongside 400G at 87.5) each carry their own spectral shape. The
    # file-level symbol_rate_gbaud remains the default for formats that omit it.
    default_baud_gbaud = raw.get("symbol_rate_gbaud")
    # Mirrors the same per-format-override / file-level-default pattern for
    # roll_off. 0.15 remains the ultimate fallback so files that declare neither
    # a file-level nor a per-format roll_off behave exactly as before.
    default_roll_off = float(raw.get("roll_off", 0.15))
    modes = []
    for f in raw["formats"]:
        bitrate = float(f["bitrate_gbps"])
        threshold = float(f["snr_threshold_db"])
        baud_gbaud = f.get("symbol_rate_gbaud", default_baud_gbaud)
        if baud_gbaud is None:
            raise ValueError(
                f"format {bitrate:g}G has no symbol_rate_gbaud and the file "
                f"declares no default symbol_rate_gbaud"
            )
        roll_off = float(f.get("roll_off", default_roll_off))
        modes.append(TransceiverMode(
            id=f"{int(bitrate)}G@{threshold}dB",
            bitrate_gbps=bitrate,
            required_gsnr_db=threshold,
            symbol_rate_baud=float(baud_gbaud) * 1e9,
            channel_spacing_hz=spacing_hz,
            roll_off=roll_off,
        ))
    return ModeRegistry(modes)


@functools.cache
def default_modes() -> ModeRegistry:
    """The packaged modulation formats, parsed once and shared."""
    yaml_path = (
        importlib.resources.files("multilayer_optical_network")
        / "data"
        / "modulation_formats.yaml"
    )
    with importlib.resources.as_file(yaml_path) as p:
        return load_modulation_formats(p)
